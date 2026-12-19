"""生产级横切能力：限流 / 降级熔断 / 结构化日志 / 全局异常 / 请求 ID。

设计原则（对齐方案 6 节与上线评审缺口）：
- 限流按 provider 共享窗口：同一上游被限流时一起退避，不让一个坏请求拖垮整批
- 生成不可用时降级到"纯检索 + 明确标注"，而不是整站 500
- 所有错误转成结构化 observation，不中断整轮（RAGFlow auditability 原则）
- 不引入 Redis 等新组件：单机 4C/16G 规模用进程内滑动窗口足够
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Callable

from app.config import get_settings


# ---------------- 结构化日志 ----------------
class JsonFormatter(logging.Formatter):
    _BUILTIN = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__)

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self._BUILTIN and key not in ("msg", "message"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging() -> logging.Logger:
    s = get_settings()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("rag")
    root.setLevel(getattr(logging, s.log_level.upper(), logging.INFO))
    root.handlers.clear()
    root.addHandler(handler)
    root.propagate = False
    return root


log = logging.getLogger("rag")


# ---------------- 限流：滑动窗口，按 key 分组 ----------------
class SlidingWindowLimiter:
    """进程内滑动窗口。key 可以是 user / provider / 接口名。"""

    def __init__(self, max_calls: int, window_seconds: float = 1.0):
        self.max_calls = max_calls
        self.window = window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, float]:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            cutoff = now - self.window
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_calls:
                return False, max(0.0, self.window - (now - q[0]))
            q.append(now)
            return True, 0.0

    def stats(self) -> dict:
        with self._lock:
            return {"keys": len(self._hits),
                    "active": sum(len(q) for q in self._hits.values())}


# ---------------- 熔断：按 provider 共享退避 ----------------
class CircuitBreaker:
    """连续失败达阈值后打开，冷却期内快速失败；半开探测恢复。"""

    def __init__(self, threshold: int = 5, cooldown: float = 30.0):
        self.threshold = threshold
        self.cooldown = cooldown
        self._failures: dict[str, int] = defaultdict(int)
        self._opened_at: dict[str, float] = {}
        self._lock = threading.Lock()

    def state(self, provider: str) -> str:
        with self._lock:
            opened = self._opened_at.get(provider)
            if opened is None:
                return "closed"
            if time.monotonic() - opened < self.cooldown:
                return "open"
            return "half-open"

    def allow(self, provider: str) -> bool:
        return self.state(provider) != "open"

    def on_success(self, provider: str) -> None:
        with self._lock:
            self._failures[provider] = 0
            self._opened_at.pop(provider, None)

    def on_failure(self, provider: str) -> None:
        with self._lock:
            self._failures[provider] += 1
            if self._failures[provider] >= self.threshold:
                self._opened_at[provider] = time.monotonic()

    def snapshot(self) -> dict:
        with self._lock:
            return {"failures": dict(self._failures), "open": dict(self._opened_at)}


# ---------------- 全局单例 ----------------
_limiter: SlidingWindowLimiter | None = None
_search_limiter: SlidingWindowLimiter | None = None
_breaker: CircuitBreaker | None = None


def reset_limiters() -> None:
    """运行时配置直改后重建限流器(下次 get_*_limiter 按新 QPS 实例化)。"""
    global _limiter, _search_limiter
    _limiter = None
    _search_limiter = None


def get_limiter() -> SlidingWindowLimiter:
    global _limiter
    if _limiter is None:
        s = get_settings()
        _limiter = SlidingWindowLimiter(s.rate_limit_qps, 1.0)
    return _limiter


def get_search_limiter() -> SlidingWindowLimiter:
    """中台 Agent 每步检索都调 /search，必须单独限流（方案 3.12）。"""
    global _search_limiter
    if _search_limiter is None:
        s = get_settings()
        _search_limiter = SlidingWindowLimiter(s.search_rate_limit_qps, 1.0)
    return _search_limiter


def get_breaker() -> CircuitBreaker:
    global _breaker
    if _breaker is None:
        s = get_settings()
        _breaker = CircuitBreaker(s.breaker_threshold, s.breaker_cooldown)
    return _breaker


# ---------------- 降级生成 ----------------
def degraded_answer(hits: list) -> tuple[str, str]:
    """模型不可用时返回纯检索结果并明确标注降级，不伪装成正常回答。"""
    if not hits:
        return "资料中未找到相关内容（模型服务暂不可用，已降级为检索模式）。", "no_hits"
    lines = [f"[{i}] {h.source_doc} p{h.page}：{h.text[:300]}"
             for i, h in enumerate(hits, 1)]
    text = ("⚠️ 模型服务暂不可用，已降级为**纯检索模式**，以下为命中的原文片段，未做生成：\n\n"
            + "\n\n".join(lines))
    return text, "retrieval_only"


def guarded_generate(fn: Callable, provider: str = "platform_llm", **kwargs):
    """统一的生成调用封装：熔断 + 失败计数 + 异常转 observation。"""
    breaker = get_breaker()
    if not breaker.allow(provider):
        log.warning("circuit_open", extra={"backend": provider})
        raise RuntimeError(f"provider {provider} 熔断中，进入降级")
    try:
        result = fn(**kwargs)
        breaker.on_success(provider)
        return result
    except Exception as e:
        breaker.on_failure(provider)
        log.error("provider_call_failed", extra={"backend": provider, "reason": str(e)})
        raise


def new_request_id() -> str:
    return "req-" + uuid.uuid4().hex[:16]
