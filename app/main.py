"""FastAPI 入口（生产级）：中间件链 → 路由 → 优雅关闭。

中间件顺序（后加的先执行）：
  请求ID → 耗时/访问日志 → 限流 → CORS → 路由
启动：uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
"""
from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.production import get_limiter, get_search_limiter, log, new_request_id, setup_logging
from app.api.routes import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    setup_logging()
    issues = s.validate_production()
    if s.strict_production and issues:
        # 带病上线比停机更危险：生产模式直接拒绝启动
        raise RuntimeError("生产配置校验未通过：" + "；".join(issues))
    for i in issues:
        log.warning("config_warning", extra={"item": i})
    log.info("service_start", extra={"backend": s.storage_backend,
                                    "modes": f"storage={s.storage_backend} embed={s.embed_backend} "
                                             f"llm={s.llm_backend} auth={s.auth_mode}"})

    # Reranker 启动预热(后台线程):模型 2.1GB 加载 30s+,不能让第一个用户等。
    # 注意 _LocalReranker 是懒加载——必须显式 _ensure_model() 才真正载入权重。
    if s.rerank_backend == "local":
        def _warmup():
            try:
                from app.rerank import get_reranker
                rr = get_reranker()
                t0 = time.perf_counter()
                ensure = getattr(rr, "_ensure_model", None)
                if ensure:
                    ensure()
                log.info("reranker_warmup_done",
                         extra={"elapsed_s": round(time.perf_counter() - t0, 1),
                                "backend": getattr(rr, "backend", "?")})
            except Exception as e:
                log.warning("reranker_warmup_failed", extra={"reason": str(e)[:200]})
        threading.Thread(target=_warmup, name="rerank-warmup", daemon=True).start()

    yield
    log.info("service_stop", extra={"reason": "graceful shutdown"})


app = FastAPI(
    title="企业内部 RAG 知识问答",
    description="MySQL 8 + Milvus / 复用企业 AI 平台网关 / 钉钉登录 / 全链路 trace 与五层归因",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,        # 禁用内置 /docs（与业务路由 GET /docs 冲突）
    redoc_url=None,
    openapi_url="/openapi.json",
)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """请求 ID + 限流 + 访问日志 + 全局异常兜底。"""
    rid = request.headers.get("X-Request-ID") or new_request_id()
    request.state.request_id = rid
    t0 = time.perf_counter()

    # 限流：/search 单独窗口（中台 Agent 调用量更大）
    if request.url.path == "/search" and request.method == "POST":
        limiter = get_search_limiter()
        key = request.headers.get("X-Caller-ID", "search")
    else:
        limiter = get_limiter()
        key = request.headers.get("X-User-ID", request.client.host if request.client else "anon")
    ok, retry = limiter.allow(key)
    if not ok:
        return JSONResponse(
            status_code=429,
            content={"detail": "请求过于频繁，请稍后重试", "request_id": rid},
            headers={"Retry-After": str(max(1, int(retry) + 1)), "X-Request-ID": rid},
        )

    try:
        response = await call_next(request)
    except Exception as e:
        # 错误转结构化 observation，不泄漏堆栈给客户端。
        # 注意：异常处理器自身绝不能再抛异常（logging extra 的 msg 键会 KeyError）
        try:
            log.error("unhandled_exception", extra={
                "request_id": rid, "path": request.url.path, "reason": f"{type(e).__name__}: {e}",
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            })
        except Exception:
            pass  # 日志失败不影响错误响应返回
        response = JSONResponse(
            status_code=500,
            content={"detail": "服务内部错误", "request_id": rid},
        )
    elapsed = int((time.perf_counter() - t0) * 1000)
    log.info("access", extra={"request_id": rid, "path": request.url.path,
                             "elapsed_ms": elapsed, "status": response.status_code})
    response.headers["X-Request-ID"] = rid
    response.headers["X-Response-Time-ms"] = str(elapsed)
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-Caller-ID", "X-User-ID"],
)

app.include_router(router)
