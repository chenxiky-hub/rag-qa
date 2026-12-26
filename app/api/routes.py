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
from typing import Any, Optional
import time

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.auth import sign_jwt, sign_service_jwt, decode_jwt, dev_user
from app.config import get_settings
from app.embedding import get_embedder
from app.generate import generate_answer
from app.governance import Tracer, calc_cost
from app.ingest import ingest_document
from app.production import (degraded_answer, get_breaker, get_limiter,
                            get_search_limiter, guarded_generate, log)
from app.schemas import (
    ChatRequest, ChatResponse, Citation, CostInfo, DevLoginRequest,
    DingTalkLoginRequest, DocInfo, SearchRequest, SearchResponse, TokenResponse,
    TraceRecord, UserContext,
)
from app.store import get_store
from pathlib import Path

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
        "demo_login": {"allowed": s.allow_demo_login,
                       "user_id": s.dev_user_id if s.allow_demo_login else None},
        "embed_dim": get_embedder().dim,
        "config_issues": issues,
        "limiter": {"chat": get_limiter().stats(), "search": get_search_limiter().stats()},
        "breaker": get_breaker().snapshot(),
    }


@router.get("/metrics")
def metrics(request: Request = None, token: str = ""):
    """归因看板数据源:bad case 数、各阶段 P50/P99、tokens 合计。

    优化(2026-12-19):计数/点踩/tokens 由存储层 SQL 聚合(主表一次算),
    阶段分位数取最近 5000 条(ts 索引截断扫描)——不再全表拉行到 Python。
    P2 可接 Prometheus。
    """
    current_user(request, token)
    return get_store().metrics_aggregate()


# ---------------- 鉴权 ----------------
@router.post("/auth/dev/login", response_model=TokenResponse)
def dev_login(req: DevLoginRequest):
    s = get_settings()
    if s.auth_mode != "dev":
        # 钉钉模式下的显式演示通道：ALLOW_DEMO_LOGIN=true 才放行（生产默认 false）。
        # 每次放行落审计日志（谁、什么身份、何时用演示入口），开关在 Admin 体检面板可见。
        if not s.allow_demo_login:
            raise HTTPException(403, "当前非 dev 模式，禁止假用户登录")
        if req.user_id and req.user_id != s.dev_user_id:
            raise HTTPException(403, "演示通道仅限固定演示账号（不允许自选身份）")
        log.info("demo_login_used", extra={"demo_user": s.dev_user_id})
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
        from app.identity import DingTalkError, get_dingtalk_client, resolve_user
        cli = get_dingtalk_client()
        info = cli.get_user_by_code(req.code, req.source)
        user_id = info["user_id"]
        if not user_id:
            raise DingTalkError("钉钉未返回 userid")
        detail = cli.get_user_detail(user_id)
        # 部门为空的用户(未分配部门):登录放行,但检索不到任何部门文档
        depts = detail["dept_id_list"]
        # P0：dept 直接存钉钉部门 id；生产应映射为业务部门编码并做 ACL 关联
        try:
            user = resolve_user(get_store(), user_id,
                                detail.get("name", ""), depts)
        except PermissionError as pe:
            raise HTTPException(403, str(pe))       # 停用用户:明确 403
        return TokenResponse(access_token=sign_jwt(user), user=user)
    except HTTPException:
        raise
    except DingTalkError as e:
        raise HTTPException(401, f"钉钉登录失败: {e}")
    except Exception as e:
        raise HTTPException(402, f"登录处理异常: {e}")


# ---------------- 身份治理(钉钉授权模块,admin) ----------------

class UserStatusRequest(BaseModel):
    status: str                                  # active | disabled


def _require_admin(request: Request, token: str) -> UserContext:
    """管理端点鉴权:须员工 JWT 且 role=admin(service 令牌无权管人)。"""
    user = current_user(request, token)
    if user.scope == "service" or user.role != "admin":
        raise HTTPException(403, "需要管理员身份")
    return user


@router.post("/auth/org-sync")
def org_sync(request: Request = None, token: str = ""):
    """组织增量同步:部门树+人员拉库,离职/调岗用户置 disabled(即时拒登)。"""
    _require_admin(request, token)
    s = get_settings()
    if s.auth_mode != "dingtalk":
        raise HTTPException(403, "当前非钉钉模式,组织同步不可用")
    from app.identity import sync_org
    try:
        result = sync_org(get_store())
    except Exception as e:
        raise HTTPException(502, f"组织同步失败: {e}")
    return result


@router.get("/auth/users")
def auth_users(request: Request = None, token: str = ""):
    """用户档案列表(治理视图:谁在什么部门/什么状态/最近登录)。"""
    _require_admin(request, token)
    from app.identity_store import list_users
    return {"users": list_users(get_store())}


@router.post("/auth/users/{user_id}/status")
def auth_user_status(user_id: str, req: UserStatusRequest,
                     request: Request = None, token: str = ""):
    """手动启停用户:disabled 后该用户下次登录被拒(JWT 有效期内已签发的
    令牌仍有效——即时生效靠组织同步不重签令牌;鉴权处不做每请求查库,
    属有意取舍:高频问答不打库,治理靠短 JWT_EXPIRE_HOURS)。"""
    _require_admin(request, token)
    if req.status not in ("active", "disabled"):
        raise HTTPException(422, "status 只能是 active|disabled")
    from app.identity_store import set_user_status
    if not set_user_status(get_store(), user_id, req.status):
        raise HTTPException(404, f"用户 {user_id} 无档案")
    return {"user_id": user_id, "status": req.status}


# ---------------- 中台服务身份（方案 3.12 on-behalf-of） ----------------
class ServiceLoginRequest(BaseModel):
    """中台换服务令牌入参。终端用户权限由中台核实后声明，Agent 不得自填。"""
    actor: str = "ai-platform"                # 调用方标识（进审计日志）
    act_as_dept: list[str] = Field(default_factory=list)
    act_as_acl: list[str] = Field(default_factory=list)
    expires_minutes: int = Field(default=5, ge=1, le=30)


def _request_service_secret(request: Request | None) -> str:
    """从请求头取服务密钥：X-Service-Secret 或 Authorization: ServiceKey <secret>。"""
    if request is None:
        return ""
    direct = request.headers.get("X-Service-Secret", "")
    if direct:
        return direct
    auth = request.headers.get("Authorization", "")
    if auth.startswith("ServiceKey "):
        return auth[len("ServiceKey "):].strip()
    return ""


@router.post("/auth/service/login", response_model=TokenResponse)
def service_login(req: ServiceLoginRequest, request: Request = None):
    """中台用 SERVICE_SHARED_SECRET 换短时效服务令牌，仅限 /search 使用。"""
    import hmac
    s = get_settings()
    if not s.service_shared_secret:
        raise HTTPException(403, "服务身份未启用（SERVICE_SHARED_SECRET 未配置）")
    provided = _request_service_secret(request)
    if not provided or not hmac.compare_digest(provided, s.service_shared_secret):
        raise HTTPException(401, "服务密钥无效")
    user = UserContext(
        user_id=f"service:{req.actor}", dept=[], acl=[], role="service",
        scope="service", act_as_dept=req.act_as_dept, act_as_acl=req.act_as_acl)
    log.info("service_login", extra={"actor": req.actor,
                                     "act_as_dept": req.act_as_dept})
    return TokenResponse(access_token=sign_service_jwt(
        req.actor, req.act_as_dept, req.act_as_acl, req.expires_minutes), user=user)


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
    if not any(lower.endswith(ext) for ext in
               (".pdf", ".txt", ".md", ".text", ".docx", ".xlsx", ".pptx")):
        raise HTTPException(400, "仅支持 PDF / TXT / MD / Word(docx) / Excel(xlsx) / PPT(pptx)；扫描件 PDF 需 OCR(未启用)")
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
    try:
        result = ingest_document(file.filename, data, dept_list)
    except Exception as e:
        # 状态机 failed 态已由 ingest 补偿落库;这里给调用方可查的失败响应
        rid = getattr(request.state, "request_id", "") if request else ""
        log.error("upload_failed", extra={"request_id": rid,
                                          "doc_name": file.filename,
                                          "reason": f"{type(e).__name__}: {e}"})
        return JSONResponse(status_code=500, content={
            "detail": f"入库失败已回滚并标记 failed: {type(e).__name__}",
            "request_id": rid, "doc_status": "failed"})
    return JSONResponse(result)


@router.get("/docs", response_model=list[DocInfo])
def docs(request: Request = None, token: str = ""):
    current_user(request, token)
    return get_store().list_docs()


@router.get("/images/{doc_id}/{name}")
def get_image(doc_id: str, name: str, request: Request = None, token: str = ""):
    """原图回看(P2 图片双通道):鉴权 + 路径安全(命名白名单,防目录穿越)。"""
    current_user(request, token)
    import re
    if not re.fullmatch(r"[A-Za-z0-9\-]+", doc_id) or not re.fullmatch(
            r"[A-Za-z0-9\-]+\.(png|jpeg|jpg|gif|bmp)", name):
        raise HTTPException(400, "非法图片路径")
    from pathlib import Path
    p = Path("data/images") / doc_id / name
    if not p.exists() or not p.is_file():
        raise HTTPException(404, "图片不存在")
    return FileResponse(p)


@router.delete("/docs/{doc_id}")
def delete_doc(doc_id: str, request: Request = None, token: str = ""):
    """删除文档（仅知识管理员）：真相源与派生索引同步清除，删除事件落 outbox 审计。"""
    user = current_user(request, token)
    if user.role not in ("admin", "knowledge_admin"):
        raise HTTPException(403, "仅知识管理员可删除文档")
    result = get_store().delete_doc(doc_id)
    if not result:
        raise HTTPException(404, "文档不存在")
    log.info("doc_deleted", extra={"doc_id": doc_id, "actor": user.user_id,
                                   "chunks_removed": result["chunks_removed"]})
    return JSONResponse(result)


@router.patch("/docs/{doc_id}/dept")
def update_doc_dept(doc_id: str, body: dict, request: Request = None, token: str = ""):
    """修正文档部门（仅知识管理员）：doc 与全部 chunk 同步更新，Milvus 冗余副本落重建事件。"""
    user = current_user(request, token)
    if user.role not in ("admin", "knowledge_admin"):
        raise HTTPException(403, "仅知识管理员可修改文档部门")
    dept = body.get("dept")
    if not isinstance(dept, list) or not dept or not all(isinstance(d, str) and d for d in dept):
        raise HTTPException(400, "dept 必须是非空字符串数组，如 [\"dept_tech\"]")
    if not get_store().update_doc_dept(doc_id, dept):
        raise HTTPException(404, "文档不存在")
    log.info("doc_dept_updated", extra={"doc_id": doc_id, "actor": user.user_id,
                                        "dept": dept})
    return {"doc_id": doc_id, "dept": dept}


# ---------------- 问答（核心） ----------------
@router.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, request: Request = None, token: str = ""):
    user = current_user(request, token)
    store = get_store()
    tracer = Tracer(req.query, user, req.trace_id)

    # ---- 多轮查询改写（方案 3.13 前置件）：会话追问 → 自包含查询 ----
    # 仅当带 session_id 且确有历史时才触发；单轮主路径零开销零延迟。
    # 改写失败/关开关一律降级原 query——主链路永不因改写层阻塞。
    s = get_settings()
    effective_query = req.query
    history = []
    rewrite_cost = None
    if req.session_id and s.rewrite_enabled:
        history = store.get_chat_history(req.session_id, user.user_id,
                                         limit=max(s.rewrite_max_turns * 2, 2))
        # 只保留有内容的轮次，形成改写器上下文
        history = [h for h in history if h.get("query") or h.get("answer")]
    if history:
        from app.generate import get_gateway
        import time as _t
        t_rw = _t.perf_counter()
        try:
            rw = get_gateway().condense_query(req.query, history, s.platform_model)
            if rw.text.strip():
                effective_query = rw.text.strip()
                _rw_model = s.platform_model if s.llm_backend == "platform" else "mock"
                rewrite_cost = calc_cost(_rw_model, rw.prompt_tokens, rw.completion_tokens)
            tracer.mark("query_rewrite",
                        original=req.query, rewritten=effective_query,
                        turns_used=len(history),
                        prompt_tokens=rewrite_cost.prompt_tokens if rewrite_cost else 0,
                        completion_tokens=rewrite_cost.completion_tokens if rewrite_cost else 0,
                        elapsed_ms=round((_t.perf_counter() - t_rw) * 1000, 1),
                        backend=s.llm_backend)
        except Exception as e:
            log.warning("query_rewrite_degraded",
                        extra={"trace_id": tracer.trace_id, "reason": str(e)[:200]})
            tracer.mark("query_rewrite",
                        original=req.query, rewritten=effective_query,
                        turns_used=len(history), degraded=True,
                        reason=str(e)[:200])

    # L0 embed query（改写后）
    vec = get_embedder().embed([effective_query])[0]
    tracer.mark("embed", dim=len(vec), model=get_embedder().version)

    # L1 双路召回（dense + sparse/BM25 → RRF 融合；权限与版本过滤在候选池阶段）
    hybrid = store.search_hybrid(effective_query, vec, s.top_k, user, tracer.trace_id)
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
    # L2 重排（方案 3.5 已落地）：交叉编码器精排 → rerank_top_n；
    # off/模型未就绪时自动放行（trace 里 skipped=True 一眼可辨）
    from app.rerank import get_reranker
    t_rr = time.perf_counter()
    cand = hits[: max(s.rerank_candidates, s.rerank_top_n)]   # CPU 延迟治理:精排只看头部候选
    reranked, rr_info = get_reranker().rerank(effective_query, cand, s.rerank_top_n)
    hits = reranked
    rr_info["elapsed_ms"] = round((time.perf_counter() - t_rr) * 1000, 1)
    rr_info["candidates_capped"] = len(cand)
    tracer.mark("rerank", chunk_ids=[h.chunk_id for h in hits], **rr_info)

    # L3 截断（真执行）：按 token 预算从高分向下取——不再全量塞 prompt
    from app.generate import estimate_tokens
    _kept, _used = [], 0
    for _h in reranked:
        _t = estimate_tokens(_h.text)
        if _kept and _used + _t > s.context_token_budget:
            break            # 最高分的一条始终保留,避免空上下文
        _kept.append(_h)
        _used += _t
    hits = _kept
    tracer.mark("truncate", chunk_ids=[h.chunk_id for h in hits],
                token_budget=s.context_token_budget, used_tokens=_used,
                dropped=len(reranked) - len(_kept))

    # L5 生成（经平台网关或 mock）：熔断守卫 + 失败降级为纯检索，绝不整站 500
    degraded = False
    try:
        answer, citations, cost = guarded_generate(
            generate_answer, provider="platform_llm",
            query=effective_query, hits=hits, trace_id=tracer.trace_id)
    except Exception as e:
        degraded = True
        answer, reason = degraded_answer(hits)
        citations = [
            Citation(marker=f"[{i}]", chunk_id=h.chunk_id, doc_id=h.doc_id,
                     source_doc=h.source_doc, page=h.page, section=h.section, text=h.text)
            for i, h in enumerate(hits, 1)
        ]
        cost = CostInfo(model="degraded")
        log.warning("llm_degraded", extra={"trace_id": tracer.trace_id, "reason": str(e)})
    tracer.mark("generate", citations=[c.chunk_id for c in citations],
                model=cost.model, degraded=degraded)
    # 改写成本并入总账本（改写是独立 LLM 调用，不并账会低估真实成本）
    if rewrite_cost is not None:
        cost = CostInfo(
            prompt_tokens=cost.prompt_tokens + rewrite_cost.prompt_tokens,
            completion_tokens=cost.completion_tokens + rewrite_cost.completion_tokens,
            total_tokens=cost.total_tokens + rewrite_cost.total_tokens,
            estimated_cost_cny=round(cost.estimated_cost_cny + rewrite_cost.estimated_cost_cny, 6),
            model=cost.model,
        )
    tracer.answer = answer
    tracer.cost = cost

    # 会话消息落库（query 存原始问法——改写只服务检索，对话语义仍认用户原文）
    if req.session_id:
        try:
            store.append_chat_message(req.session_id, user.user_id, "user",
                                      query=req.query, answer="", trace_id=tracer.trace_id)
            store.append_chat_message(req.session_id, user.user_id, "assistant",
                                      query="", answer=answer, trace_id=tracer.trace_id)
        except Exception as e:
            log.warning("chat_history_save_failed",
                        extra={"trace_id": tracer.trace_id, "reason": str(e)[:200]})

    # 全量 trace 落库（不采样）—— 单问可回放归因
    tracer.finish(store)

    return ChatResponse(
        answer=answer, citations=citations, trace_id=tracer.trace_id,
        cost=cost, latency_ms=tracer.latency,
    )


# ---------------- 给中台的知识工具 ----------------
@router.post("/search", response_model=SearchResponse)
def search(req: SearchRequest, request: Request = None, token: str = ""):
    """只返回候选 chunk + 引用,不生成答案——中台 Agent 自己组织语言。

    权限边界(P0 安全修复,方案 3.12):
    - 员工 JWT:按令牌里的 dept/acl 过滤;请求体声明的 dept/acl 一律不采信
    - 服务令牌(scope=service):按 act_as_dept/act_as_acl on-behalf-of 过滤,
      该声明由中台核实终端用户身份后签发,Agent 不得自填
    - ALLOW_SEARCH_DEPT_PASSTHROUGH=true 时才兼容旧请求体透传(安全降级配置,生产禁用)
    """
    s = get_settings()
    user = current_user(request, token)
    if user.is_service:
        if req.dept or req.acl:
            raise HTTPException(403, "请求体携带 dept/acl 已废弃:服务令牌以 act_as_* 声明为准")
        dept, acl = user.act_as_dept, user.act_as_acl
        if not dept and not acl:
            raise HTTPException(403, "服务令牌未携带终端用户权限(act_as_*),拒绝检索")
    elif s.allow_search_dept_passthrough:
        dept, acl = req.dept or [], req.acl or []
    else:
        dept, acl = user.dept, user.acl
        if req.dept or req.acl:
            raise HTTPException(403, "请求体携带 dept/acl 已废弃:权限一律以调用方令牌为准")
    effective = UserContext(user_id=user.user_id, dept=dept, acl=acl,
                            role=user.role, scope=user.scope)
    store = get_store()
    vec = get_embedder().embed([req.query])[0]
    trace_id = req.trace_id or "search-" + user.user_id
    hybrid = store.search_hybrid(req.query, vec, s.top_k, effective, trace_id)
    hits = hybrid["hits"][: max(s.rerank_candidates, req.top_k)]
    # 中台知识工具同样吃精排红利:相关度更高的候选在前,Agent 拼上下文质量更高
    from app.rerank import get_reranker
    reranked, _ = get_reranker().rerank(req.query, hits, len(hits))
    return SearchResponse(chunks=reranked, trace_id=trace_id)


# ---------------- 归因回放 ----------------
@router.get("/trace/{trace_id}", response_model=TraceRecord)
def get_trace(trace_id: str, request: Request = None, token: str = ""):
    current_user(request, token)
    rec = get_store().get_trace(trace_id)
    if not rec:
        raise HTTPException(404, "trace 不存在")
    return rec


# ---------------- 历史会话（恢复 + 续聊） ----------------
@router.get("/sessions")
def list_sessions(request: Request = None, token: str = "", q: str = "",
                  page: int = 1, page_size: int = 10):
    """当前用户的历史会话列表：q 搜会话内容，page/page_size 服务端分页。"""
    user = current_user(request, token)
    return get_store().list_sessions(user.user_id, q=q, page=page, page_size=page_size)


@router.get("/sessions/{session_id}/messages")
def get_session_messages(session_id: str, request: Request = None, token: str = "",
                         limit: int = 200):
    """恢复会话消息（仅本人）。带 trace 元数据（feedback/成本/延迟），前端可继续反馈与归因。"""
    user = current_user(request, token)
    return {"session_id": session_id, "messages": get_store().get_session_messages(
        session_id, user.user_id, limit=limit)}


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
                                "label": label, "has_comment": bool(body.get("comment"))})
    return {"status": "ok", "trace_id": trace_id, "feedback": label}


@router.get("/eval/badcases")
def bad_cases(limit: int = 100, request: Request = None, token: str = ""):
    current_user(request, token)
    return get_store().list_bad_cases(limit)


@router.post("/admin/archive-traces")
def archive_traces(request: Request = None, token: str = ""):
    """trace 保留期治理：定时调用（如每日 cron），避免表无限膨胀。"""
    user = current_user(request, token)
    # 运维通道(P0 修复):cron 用服务令牌(role=service)归档被 403 拦下,
    # 生产 trace 表无限膨胀。服务身份与人类管理员都允许,其余角色拒绝。
    if user.role not in ("admin", "service"):
        raise HTTPException(403, "仅管理员或运维服务身份可执行归档")
    s = get_settings()
    n = get_store().archive_traces(s.trace_retention_days)
    return {"archived": n, "retention_days": s.trace_retention_days}


# ---------------- 运行时配置直改(界面运维;白名单键,写 .env 持久化) ----------------
class ConfigUpdate(BaseModel):
    """管理员界面可直接修改的运行时配置(白名单)。None=本次不改。"""
    model_config = {"extra": "forbid"}

    service_shared_secret: Optional[str] = None
    allow_search_dept_passthrough: Optional[bool] = None
    trace_retention_days: Optional[int] = Field(default=None, ge=1, le=3650)
    rate_limit_qps: Optional[int] = Field(default=None, ge=1, le=10000)
    search_rate_limit_qps: Optional[int] = Field(default=None, ge=1, le=10000)
    # --- Rerank 精排(P1 界面化)---
    rerank_backend: Optional[str] = Field(default=None, pattern="^(off|local)$")
    rerank_candidates: Optional[int] = Field(default=None, ge=1, le=20)
    rerank_top_n: Optional[int] = Field(default=None, ge=1, le=20)
    rerank_device: Optional[str] = Field(default=None, pattern="^(cpu|cuda)$")
    context_token_budget: Optional[int] = Field(default=None, ge=200, le=16000)
    # --- 图片理解(P2 双通道)---
    image_backend: Optional[str] = Field(default=None, pattern="^(off|vlm-api)$")
    image_vlm_model: Optional[str] = Field(default=None, min_length=1, max_length=64)
    image_min_kb: Optional[int] = Field(default=None, ge=5, le=5000)
    image_max_per_doc: Optional[int] = Field(default=None, ge=1, le=200)
    # --- 生产安全(P3 界面化)---
    # JWT_SECRET 与钉钉三凭证只经专用端点写入(见 /admin/security/*)，不走本白名单：
    # 这四个是身份层钥匙，误改会让全员登不上/鉴权错乱，必须走带验证的引导流程。
    jwt_secret: Optional[str] = Field(default=None, min_length=24, max_length=200)
    # 演示通道开关（开源/演示场景：钉钉模式下保留演示账号入口，固定身份+审计留痕）
    allow_demo_login: Optional[bool] = None


def _upsert_env(updates: dict) -> None:
    """把更新写入 .env(键不存在则追加,存在则原位改;保留注释与其他行)。"""
    path = Path(".env")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for key, val in updates.items():
        sv = str(val).strip()
        if isinstance(val, bool):
            sv = "true" if val else "false"   # bool 写 .env 用小写（pyd-settings 解析约定）
        if key == "service_shared_secret":
            if not sv or any(ch.isspace() for ch in sv):
                raise HTTPException(400, "SERVICE_SHARED_SECRET 必须是非空且不含空白的强随机值")
        tag = f"{key.upper()}={sv}"
        found = False
        for i, ln in enumerate(lines):
            if ln.strip().startswith(f"{key.upper()}="):
                lines[i] = tag
                found = True
                break
        if not found:
            lines.append(tag)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@router.get("/admin/config")
def get_admin_config(request: Request = None, token: str = ""):
    """查看可界面配置项的当前状态(密钥只回是否已设置,不回明文)。"""
    user = current_user(request, token)
    if user.role not in ("admin", "service"):
        raise HTTPException(403, "仅管理员可查看运行配置")
    s = get_settings()
    from app.rerank import reranker_status
    return {
        "service_shared_secret_set": bool(s.service_shared_secret),
        "allow_search_dept_passthrough": s.allow_search_dept_passthrough,
        "trace_retention_days": s.trace_retention_days,
        "rate_limit_qps": s.rate_limit_qps,
        "search_rate_limit_qps": s.search_rate_limit_qps,
        "rerank": reranker_status(),
        "context_token_budget": s.context_token_budget,
        "image": {
            "backend": s.image_backend, "model": s.image_vlm_model,
            "min_kb": s.image_min_kb, "max_per_doc": s.image_max_per_doc,
            "gateway_ready": bool(s.platform_base_url and s.platform_api_key),
        },
    }


@router.post("/admin/config")
def set_admin_config(body: ConfigUpdate, request: Request = None, token: str = ""):
    """界面改配置:写 .env 持久化 + 运行时立即生效(无需重启)。"""
    import secrets as _secrets
    user = current_user(request, token)
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可修改运行配置")
    updates = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if not updates:
        raise HTTPException(400, "没有需要更新的配置项")
    if updates.get("service_shared_secret") == "$GENERATE":
        updates["service_shared_secret"] = _secrets.token_urlsafe(32)
    if updates.get("jwt_secret") == "$GENERATE":
        updates["jwt_secret"] = _secrets.token_urlsafe(48)
    _upsert_env(updates)
    get_settings.cache_clear()          # 下次 get_settings() 读到新 .env
    from app.production import reset_limiters
    reset_limiters()                    # 限流器按新 QPS 重建
    if "rerank_backend" in updates or "rerank_device" in updates:
        from app.rerank import reset_reranker
        reset_reranker()                # 精排器按新 backend/device 重建(下次请求生效)
    s = get_settings()
    log.info("config_updated", extra={"keys": sorted(updates), "by": user.user_id})
    return {"updated": sorted(updates), "config_issues": s.validate_production(),
            "status": "ok" if not s.validate_production() else "degraded"}


# ---------------- 生产安全(界面化:P0 收紧项的热更新与体检) ----------------
class SecurityStatusIn(BaseModel):
    """钉钉凭证切换入参。secret 提交后不回显、不落日志。"""
    model_config = {"extra": "forbid"}
    corp_id: str = Field(min_length=1, max_length=64)
    client_id: str = Field(min_length=1, max_length=64)
    client_secret: str = Field(min_length=8, max_length=128)


def _masked(v: str) -> str:
    return f"<set,{len(v)}>" if v else ""


@router.get("/admin/security")
def security_status(request: Request = None, token: str = ""):
    """生产安全体检：P0 收紧项实时状态（密钥只回掩码不回明文）。"""
    user = current_user(request, token)
    if user.role not in ("admin", "service"):
        raise HTTPException(403, "仅管理员可查看安全体检")
    s = get_settings()
    issues = s.validate_production()
    return {
        "auth_mode": s.auth_mode,
        "auth_mode_locked_to": "dev→dingtalk 只许收紧；回退 dev 必须登宿主机改 .env",
        "dingtalk_credential_set": {
            "corp_id": _masked(s.dingtalk_corp_id),
            "client_id": _masked(s.dingtalk_client_id),
            "client_secret": _masked(s.dingtalk_client_secret),
        },
        "jwt_secret_is_default": s.jwt_secret == "dev-only-secret-change-in-production",
        "service_shared_secret_set": bool(s.service_shared_secret),
        "passthrough_open": s.allow_search_dept_passthrough,
        "strict_production": s.strict_production,
        "demo_login_open": s.auth_mode == "dingtalk" and s.allow_demo_login,
        "issues": issues,
    }


@router.post("/admin/security/dingtalk-credentials")
def set_dingtalk_credentials(body: SecurityStatusIn,
                             request: Request = None, token: str = ""):
    """钉钉凭证界面写入：先真实验证(gettoken 连通)后落盘，验证失败不写任何值。"""
    user = current_user(request, token)
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可配置钉钉凭证")
    import urllib.parse
    import urllib.request
    # 真实连通验证：用待写入的凭证调一次钉钉 gettoken——这是它们唯一被使用的
    # 方式，通了才允许切换；失败原样返回钉钉错误，且不落盘（杜绝自残锁死）。
    probe_url = ("https://oapi.dingtalk.com/gettoken?"
                 + urllib.parse.urlencode({
                     "appkey": body.client_id, "appsecret": body.client_secret}))
    try:
        with urllib.request.urlopen(probe_url, timeout=10) as resp:
            probe = json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:200]
        raise HTTPException(400, f"钉钉凭证验证失败 HTTP {e.code}: {detail}")
    except Exception as e:
        raise HTTPException(502, f"无法连通钉钉: {str(e)[:150]}")
    if not probe.get("access_token"):
        raise HTTPException(400, f"钉钉拒绝该凭证: {str(probe)[:200]}")
    _upsert_env({
        "dingtalk_corp_id": body.corp_id,
        "dingtalk_client_id": body.client_id,
        "dingtalk_client_secret": body.client_secret,
    })
    get_settings.cache_clear()
    from app.identity import invalidate_dingtalk_token
    invalidate_dingtalk_token()          # 旧 token 缓存作废，下次登录用新凭证
    log.info("dingtalk_credentials_updated",
             extra={"by": user.user_id, "corp_id": body.corp_id})
    s = get_settings()
    return {"verified": True, "updated": ["dingtalk_corp_id", "dingtalk_client_id",
                                          "dingtalk_client_secret"],
            "issues": s.validate_production()}


@router.post("/admin/security/switch-auth")
def switch_auth_mode(request: Request = None, token: str = ""):
    """AUTH_MODE 热切换：dev→dingtalk 单向收紧。前置自检（凭证齐全+gettoken 实测连通）
    全过才写盘；回退方向直接 403——dev 是公开入口，必须登宿主机改 .env 才能放开。"""
    user = current_user(request, token)
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可切换认证模式")
    s = get_settings()
    if s.auth_mode != "dev":
        raise HTTPException(409,
                            f"当前已是 {s.auth_mode}。回退 dev 属安全降级，"
                            "请在宿主机修改 .env 并重启（界面不提供放松通道）")
    if not (s.dingtalk_corp_id and s.dingtalk_client_id and s.dingtalk_client_secret):
        raise HTTPException(400, "钉钉凭证不完整：先在上方表单保存并通过验证")
    # 二次实测：切换前再验一次当前生效凭证（防止凭证保存后被人改坏/过期）
    from app.identity import invalidate_dingtalk_token, get_dingtalk_client
    invalidate_dingtalk_token()
    try:
        get_dingtalk_client()._get_token()
    except Exception as e:
        raise HTTPException(502, f"切换前连通复验失败: {str(e)[:150]}")
    _upsert_env({"AUTH_MODE": "dingtalk"})
    get_settings.cache_clear()
    log.info("auth_mode_switched", extra={"dev→": "dingtalk", "by": user.user_id})
    s2 = get_settings()
    return {"auth_mode": s2.auth_mode, "issues": s2.validate_production(),
            "note": "立即生效；已登录的 dev JWT 在过期前仍有效，建议注销全员令牌"}
