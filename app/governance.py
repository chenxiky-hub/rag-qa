"""治理与观测：全链路 trace 埋点（五层归因）+ 成本计量。

五层归因（方案 5.3）：L1 召回 → L2 重排 → L3 截断 → L4 上下文位置 → L5 生成。
早期仅 dense 单路，bm25/fuse/rerank 阶段留空占位；P1 双路召回落地后均已埋点
（recall_sparse/fuse 恒有值，rerank 仅在 RERANK_BACKEND=off 时留空）。
字段结构先定死，保证升级不改表结构、历史 trace 可解释。
"""
from __future__ import annotations
import time
import uuid
from datetime import datetime

from app.schemas import CostInfo, UserContext


class Tracer:
    """一次问答一个 trace_id，贯穿所有阶段；每阶段独立计时。"""

    def __init__(self, query: str, user: UserContext, trace_id: str | None = None):
        self.trace_id = trace_id or "tr-" + uuid.uuid4().hex[:16]
        self.query = query
        self.user = user
        self.ts = datetime.now()
        self.stages: dict[str, dict] = {}
        self.latency: dict[str, int] = {}
        self.answer = ""
        self.cost: CostInfo = CostInfo()
        self._t0 = time.perf_counter()
        self._last = self._t0

    def mark(self, stage: str, **evidence):
        """记录阶段证据与耗时（ms，保留 3 位小数——降级模式检索 <1ms，int 截断会显示 0）。"""
        now = time.perf_counter()
        self.latency[stage] = round((now - self._last) * 1000, 3)
        self._last = now
        self.stages[stage] = evidence

    def finish(self, store) -> None:
        from app.schemas import TraceRecord
        self.latency["total"] = round((time.perf_counter() - self._t0) * 1000, 3)
        rec = TraceRecord(
            trace_id=self.trace_id, user_id=self.user.user_id, dept=self.user.dept,
            query=self.query, ts=self.ts, stages=self.stages, answer=self.answer,
            latency_breakdown=self.latency, cost=self.cost.model_dump(),
        )
        store.save_trace(rec)


# 成本单价表（示例值，生产应对齐平台网关实际计费）
PRICING_CNY_PER_1K = {
    "deepseek-chat": {"prompt": 0.001, "completion": 0.002},
    "qwen-plus": {"prompt": 0.0008, "completion": 0.002},
    "mock": {"prompt": 0.0, "completion": 0.0},
}


def calc_cost(model: str, prompt_tokens: int, completion_tokens: int) -> CostInfo:
    price = PRICING_CNY_PER_1K.get(model, {"prompt": 0.0, "completion": 0.0})
    cost = (prompt_tokens / 1000 * price["prompt"] +
            completion_tokens / 1000 * price["completion"])
    return CostInfo(
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        estimated_cost_cny=round(cost, 6), model=model)
