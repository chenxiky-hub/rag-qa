"""Rerank 精排层：融合候选 → 相关性重排 → Top-N(方案 3.5 / P1 缺口补齐)。

双后端:
- off   : 直接放行(与旧行为一致);trace 记 skipped=True
- local : BAAI/bge-reranker-v2-m3 交叉编码器,懒加载常驻(CPU 可跑,GPU 更快)
          sentence_transformers CrossEncoder(query, docs) → 分数降序

设计约束:
- 模型加载失败自动降级 off(绝不因精排层阻塞问答主链路)
- rerank_top_n 之后由调用方按 context_token_budget 截断(L3)
- 输入输出都是 ChunkHit,替换成本为零
"""
from __future__ import annotations

import logging
import threading
from functools import lru_cache

from app.config import get_settings
from app.schemas import ChunkHit

log = logging.getLogger("rag")


@lru_cache
def get_reranker():
    """按 RERANK_BACKEND 返回精排器(off / local),进程内单例。"""
    s = get_settings()
    if s.rerank_backend != "local":
        return _OffReranker()
    try:
        return _LocalReranker(s.rerank_model_path, s.rerank_device)
    except Exception as e:   # 模型缺失/torch 异常:降级放行,不阻塞主链路
        log.warning("reranker_load_failed_degrade_off", extra={"reason": str(e)[:200]})
        return _OffReranker()


class _OffReranker:
    """off 后端:保持 RRF 融合顺序,trace 标记 skipped。"""

    backend = "off"

    def rerank(self, query: str, hits: list[ChunkHit], top_n: int) -> tuple[list[ChunkHit], dict]:
        info = {"backend": "off", "skipped": True, "candidates": len(hits)}
        return hits[:top_n], info


class _LocalReranker:
    """bge-reranker-v2-m3 交叉编码器精排。"""

    backend = "local"

    def __init__(self, model_path: str, device: str = "cpu"):
        self._model = None
        self._path = model_path
        self._device = device
        self._lock = threading.Lock()

    def _ensure_model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from sentence_transformers import CrossEncoder
                    self._model = CrossEncoder(
                        self._path, device=self._device,
                        trust_remote_code=False, max_length=512)

    def rerank(self, query: str, hits: list[ChunkHit], top_n: int) -> tuple[list[ChunkHit], dict]:
        if not hits:
            return hits, {"backend": "local", "candidates": 0}
        self._ensure_model()
        pairs = [(query, h.text) for h in hits]
        scores = self._model.predict(pairs, show_progress_bar=False,
                                     convert_to_numpy=True)
        scored = sorted(zip(hits, scores), key=lambda t: float(t[1]), reverse=True)
        ordered = [h for h, _ in scored]
        info = {
            "backend": "local",
            "model": self._path,
            "candidates": len(hits),
            "kept": min(top_n, len(ordered)),
            # 前后分数对比:L2 归因证据(重排是否翻动序一目了然)
            "scores_top": [round(float(x), 4) for x in scores[:min(5, len(scores))]],
            "rrf_first_vs_rerank_first": hits[0].chunk_id != ordered[0].chunk_id,
        }
        return ordered[:top_n], info
