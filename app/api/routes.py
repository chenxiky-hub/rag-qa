"""全部 API 路由。

- /health          健康检查（含当前四档模式）
- /auth/dev/login  dev 假用户登录（默认）
- /auth/dingtalk/* 钉钉登录（端内免登 code 换身份）
- /upload          文档入库（PDF → 切片 → 双写 → 版本软切换）
- /chat            问答（embed → 召回 → 带引用生成 → trace 落库）
- /search          给中台 Agent 的知识工具（P3 封 MCP；P0 先给 HTTP 契约）
- /trace/{id}      单问归因回放（五层漏斗证据）
- /docs            文档列表
"""
from __future__ import annotations
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from app.auth import decode_jwt, dev_user, get_user_by_code, get_user_departments, sign_jwt
from app.config import get_settings
from app.embedding import get_embedder
from app.generate import generate_answer
from app.governance import Tracer
from app.ingest import ingest_document
from app.production import (degraded_answer, get_breaker, get_limiter,
                            get_search_limiter, guarded_generate, log)
from app.schemas import (
    ChatRequest, ChatResponse, DevLoginRequest, DingTalkLoginRequest,
    DocInfo, SearchRequest, SearchResponse, TokenResponse, TraceRecord, UserContext,
)
from app.store import get_store

router = APIRouter()


def current_user(request: Request = None, token: str = "") -> UserContext:
    """鉴权：优先 Authorization: Bearer <jwt> 头，兼容 query token。

    P0 修复：原实现只看函数参数 token（query string），Authorization 头被
    静默忽略——dev 模式下所有带错 token 的请求都降级为默认用户（权限穿透）。
    """
    s = get_settings()
    if request is not None:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = token or auth[7:]
    if not token:
        if s.auth_mode == "dev":
            return dev_user()
        raise HTTPException(401, "缺少 token")
    try:
        return decode_jwt(token)
    except Exception as e:
        raise HTTPException(401, f"token 无效: {e}")


# ---------------- 健康检查 ----------------
@router.get("/health")
def health():
    """存活+就绪+配置合规：供 K8s/Docker healthcheck 与上线检查使用。"""
    s = get_settings()
    issues = s.validate_production()
    return {
        "status": "ok" if not issues else "degraded",
        "version": "1.0.0",
        "backends": {"storage": s.storage_backend, "embed": s.embed_backend,
                     "llm": s.llm_backend, "auth": s.auth_mode},
        "embed_dim": get_embedder().dim,
        "config_issues": issues,
        "limiter": {"chat": get_limiter().stats(), "search": get_search_limiter().stats()},
        "breaker": get_breaker().snapshot(),
    }


@router.get("/metrics")
def metrics(request: Request = None, token: str = ""):
    """归因看板数据源：bad case 数、平均耗时、各阶段 P50/P99、成本汇总。

    P0 从 qa_trace 直接聚合（千人规模量级足够），P2 可接 Prometheus。
    """
    current_user(request, token)
    store = get_store()
    import json

    # 兼容两种后端：memory(SQLite _conn) / mysql_milvus(self.mysql)
    if hasattr(store, "_conn"):
        rows = store._conn.execute(
            "SELECT trace_id,stages,latency_breakdown,cost,feedback FROM qa_trace"
        ).fetchall()
        records = [dict(r) for r in rows]
    else:
        with store._mysql_cursor_ctx() as cur:
            cur.execute("SELECT trace_id,stages,latency_breakdown,cost,feedback FROM qa_trace")
            cols = [d[0] for d in cur.description]
            records = [dict(zip(cols, r)) for r in cur.fetchall()]
    if not records:
        return {"total": 0, "bad_cases": 0, "stages_ms": {}, "total_tokens": 0}
    stages_ms: dict[str, list] = {}
    bad, tokens = 0, 0
    for r in records:
        lat = json.loads(r["latency_breakdown"] or "{}")
        for k, v in lat.items():
            stages_ms.setdefault(k, []).append(v)
        cost = json.loads(r["cost"] or "{}")
        tokens += cost.get("total_tokens", 0)
        if r["feedback"] in ("bad", "wrong", "irrelevant"):
            bad += 1
    def pct(vals, p):
        if not vals:
            return 0
        s = sorted(vals)
        return s[min(len(s) - 1, int(len(s) * p / 100))]
    return {
        "total": len(records), "bad_cases": bad, "total_tokens": tokens,
        "stages_ms": {k: {"p50": pct(v, 50), "p99": pct(v, 99), "samples": len(v)}
                      for k, v in stages_ms.items()},
    }


# ---------------- 鉴权 ----------------
@router.post("/auth/dev/login", response_model=TokenResponse)
def dev_login(req: DevLoginRequest):
    s = get_settings()
    if s.auth_mode != "dev":
        raise HTTPException(403, "当前非 dev 模式，禁止假用户登录")
    user = dev_user(req.user_id, req.dept)
    return TokenResponse(access_token=sign_jwt(user), user=user)


@router.get("/auth/dingtalk/url")
def dingtalk_login_url():
    """端外扫码登录地址。端内免登走 /auth/dingtalk/login（前端拿 code 后调）。"""
    s = get_settings()
    if s.auth_mode != "dingtalk":
        raise HTTPException(403, "当前非钉钉模式")
    from urllib.parse import urlencode
    params = urlencode({
        "client_id": s.dingtalk_client_id,
        "redirect_uri": s.dingtalk_redirect_uri,
        "response_type": "code", "scope": "openid", "state": "rag-qa",
    })
    return {"url": f"https://login.dingtalk.com/oauth2/auth?{params}"}


@router.post("/auth/dingtalk/login", response_model=TokenResponse)
def dingtalk_login(req: DingTalkLoginRequest):
    s = get_settings()
    if s.auth_mode != "dingtalk":
        raise HTTPException(403, "当前非钉钉模式")
    try:
        info = get_user_by_code(req.code, req.source)
        user_id = info["user_id"]
        depts = get_user_departments(user_id)
        # P0：dept 直接存钉钉部门 id；生产应映射为业务部门编码并做 ACL 关联
        user = UserContext(user_id=user_id, dept=depts, acl=[])
        return TokenResponse(access_token=sign_jwt(user), user=user)
    except Exception as e:
        raise HTTPException(401, f"钉钉登录失败: {e}")


# ---------------- 文档 ----------------
@router.post("/upload")
async def upload(
    file: UploadFile = File(...),
    dept: str = Form("[]"),
    token: str = "",
    request: Request = None,
):
    import json
    user = current_user(request, token)
    # 管理员才能上传；dev 模式默认 admin
    if user.role not in ("admin", "knowledge_admin"):
        raise HTTPException(403, "仅知识管理员可上传文档")
    lower = (file.filename or "").lower()
    if not any(lower.endswith(ext) for ext in (".pdf", ".txt", ".md", ".text")):
        raise HTTPException(400, "仅支持 PDF / TXT / MD（P2 扩展 docx/xlsx）")
    data = await file.read()
    s = get_settings()
    if len(data) > s.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {s.max_upload_mb}MB 上限")
    # dept 兼容三条通道：Form 字段 / URL query / 都没有时用当前用户部门。
    # 修复：原实现只读 Form，前端走 query 的传参被静默丢弃 → 文档无部门 →
    # 有部门身份的用户检索不可见（安全规则：无部门文档不对受限用户泄露）
    dept_raw = dept
    if dept_raw in ("", "[]"):
        q = request.query_params.get("dept", "") if request else ""
        if q:
            dept_raw = q
    try:
        dept_list = json.loads(dept_raw)
        if not isinstance(dept_list, list):
            dept_list = [dept_list]
    except Exception:
        dept_list = [dept_raw] if dept_raw else user.dept
    if not dept_list:
        dept_list = user.dept   # 兜底：文档至少归属上传者的部门，避免孤儿文档
    result = ingest_document(file.filename, data, dept_list)
    return JSONResponse(result)


@router.get("/docs", response_model=list[DocInfo])
def docs(request: Request = None, token: str = ""):
    current_user(request, token)
    return get_store().list_docs()


# ---------------- 问答（核心） ----------------
@router.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, request: Request = None, token: str = ""):
    user = current_user(request, token)
    store = get_store()
    tracer = Tracer(req.query, user, req.trace_id)

    # L0 embed query
    vec = get_embedder().embed([req.query])[0]
    tracer.mark("embed", dim=len(vec), model=get_embedder().version)

    # L1 双路召回（dense + sparse/BM25 → RRF 融合；权限与版本过滤在候选池阶段）
    s = get_settings()
    hybrid = store.search_hybrid(req.query, vec, s.top_k, user, tracer.trace_id)
    hits = hybrid["hits"]
    tracer.mark(
        "recall_dense",
        top_k=s.top_k,
        chunk_ids=[h.chunk_id for h in hits],
        scores=[h.score for h in hits],
        dense_only=[h.chunk_id for h in hybrid["dense"]],
    )
    # 稀疏路证据单独记：哪路命中 gold 一眼可查（五层归因 L1 的核心证据）
    tracer.mark(
        "recall_sparse",
        chunk_ids=[h.chunk_id for h in hybrid["sparse"]],
        scores=[h.score for h in hybrid["sparse"]],
        backend="bm25",
    )
    tracer.mark("fuse_rrf", top_k=s.top_k, fused=len(hits),
                dense=len(hybrid["dense"]), sparse=len(hybrid["sparse"]))
    # P1 将补齐：rerank（bge-reranker-v2-m3）阶段
    tracer.mark("rerank", skipped=True, reason="rerank 模型本地常驻，P1 接入")
    tracer.mark("truncate", chunk_ids=[h.chunk_id for h in hits],
                token_budget=s.context_token_budget)

    # L5 生成（经平台网关或 mock）：熔断守卫 + 失败降级为纯检索，绝不整站 500
    degraded = False
    try:
        answer, citations, cost = guarded_generate(
            generate_answer, provider="platform_llm",
            query=req.query, hits=hits, trace_id=tracer.trace_id)
    except Exception as e:
        degraded = True
        answer, reason = degraded_answer(hits)
        from app.schemas import Citation, CostInfo
        citations = [
            Citation(marker=f"[{i}]", chunk_id=h.chunk_id, doc_id=h.doc_id,
                     source_doc=h.source_doc, page=h.page, section=h.section, text=h.text)
            for i, h in enumerate(hits, 1)
        ]
        cost = CostInfo(model="degraded")
        log.warning("llm_degraded", extra={"trace_id": tracer.trace_id, "reason": str(e)})
    tracer.mark("generate", citations=[c.chunk_id for c in citations],
                model=cost.model, degraded=degraded)
    tracer.answer = answer
    tracer.cost = cost

    # 全量 trace 落库（不采样）—— 单问可回放归因
    tracer.finish(store)

    return ChatResponse(
        answer=answer, citations=citations, trace_id=tracer.trace_id,
        cost=cost, latency_ms=tracer.latency,
    )


# ---------------- 给中台的知识工具 ----------------
@router.post("/search", response_model=SearchResponse)
def search(req: SearchRequest, request: Request = None, token: str = ""):
    """只返回候选 chunk + 引用，不生成答案——中台 Agent 自己组织语言。"""
    user = current_user(request, token)
    # 权限以中台 on-behalf-of 透传为准（P0 dev 用请求体；P3 封 MCP 时强制 JWT 签发）
    if req.dept:
        user = UserContext(user_id=user.user_id, dept=req.dept,
                           acl=req.acl, role=user.role)
    store = get_store()
    vec = get_embedder().embed([req.query])[0]
    trace_id = req.trace_id or "search-" + user.user_id
    hybrid = store.search_hybrid(req.query, vec, req.top_k, user, trace_id)
    return SearchResponse(chunks=hybrid["hits"], trace_id=trace_id)


# ---------------- 归因回放 ----------------
@router.get("/trace/{trace_id}", response_model=TraceRecord)
def get_trace(trace_id: str, request: Request = None, token: str = ""):
    current_user(request, token)
    rec = get_store().get_trace(trace_id)
    if not rec:
        raise HTTPException(404, "trace 不存在")
    return rec


# ---------------- 反馈闭环（上线运营层缺口） ----------------
@router.post("/feedback")
def feedback(body: dict, request: Request = None, token: str = ""):
    """用户点踩 → 写回 trace → 自动进 bad case 池 → 人工确认后进评测集。"""
    user = current_user(request, token)
    trace_id = body.get("trace_id", "")
    label = body.get("feedback", "bad")
    if label not in ("bad", "wrong", "irrelevant", "good"):
        raise HTTPException(400, "feedback 取值不合法")
    ok = get_store().set_feedback(trace_id, label, body.get("comment", ""))
    if not ok:
        raise HTTPException(404, "trace 不存在")
    log.info("feedback", extra={"trace_id": trace_id, "user_id": user.user_id,
                                "label": label})
    return {"status": "ok", "trace_id": trace_id, "feedback": label}


@router.get("/eval/badcases")
def bad_cases(limit: int = 100, request: Request = None, token: str = ""):
    current_user(request, token)
    return get_store().list_bad_cases(limit)


@router.post("/admin/archive-traces")
def archive_traces(request: Request = None, token: str = ""):
    """trace 保留期治理：定时调用（如每日 cron），避免表无限膨胀。"""
    user = current_user(request, token)
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可执行归档")
    s = get_settings()
    n = get_store().archive_traces(s.trace_retention_days)
    return {"archived": n, "retention_days": s.trace_retention_days}
