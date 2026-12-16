"""双路召回融合：dense（向量语义）+ sparse（BM25 关键词）→ RRF 融合。

为什么双路（方案 3.4 / P1 核心）：
- dense 擅长语义改写（"住宿标准"≈"酒店报销额度"），但专有名词/编号/型号易漏
- sparse（BM25）精确定形词命中，但不懂同义改写
- 两路互补：任一单路的漏召都会被另一路兜住——检索召回是 RAG 质量的第一道闸

设计约束：
- memory 后端用纯 Python BM25（中文 bigram + IDF），零依赖
- Milvus 生产路径对应 dense+sparse 混合搜索（pymilvus hybrid search），
  接口契约在 BaseStore.search_hybrid 中对齐，两后端行为一致
- RRF（Reciprocal Rank Fusion）：无需调分数量纲，两路各自排名取倒数加权，
  k=60 是经典平滑常数，比加权归一更稳
"""
from __future__ import annotations

import math
import re
from collections import Counter

from app.schemas import ChunkHit

RRF_K = 60


# ---------------- 中文分词（bigram + 字词混合，零依赖） ----------------
def tokenize(text: str) -> list[str]:
    """中文按 bigram 切（单字信息量低），英文/数字按词。用于 BM25 与查询解析。"""
    tokens: list[str] = []
    # 英文与数字词
    for m in re.finditer(r"[a-zA-Z0-9]+(?:\.[0-9]+)?", text):
        tokens.append(m.group().lower())
    # 中文 bigram（相邻两字成词）
    han = re.findall(r"[\u4e00-\u9fff]+", text)
    for seg in han:
        if len(seg) == 1:
            tokens.append(seg)
        for i in range(len(seg) - 1):
            tokens.append(seg[i:i + 2])
    return tokens


# ---------------- BM25（纯 Python，中文友好） ----------------
class BM25Index:
    """内存 BM25：入库时建索引，查询时给稀疏分。

    参数 k1=1.5 / b=0.75 是 Lucene/ES 默认值，文档长度归一用 b 控制。
    千 chunk 量级毫秒级响应；百万级走 Milvus sparse，此实现不需要。
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self._docs: dict[str, Counter] = {}      # chunk_id -> token 计数
        self._len: dict[str, int] = {}           # chunk_id -> token 数
        self._df: Counter = Counter()            # token -> 出现文档数
        self._n = 0

    def add(self, chunk_id: str, text: str) -> None:
        toks = tokenize(text)
        self._docs[chunk_id] = Counter(toks)
        self._len[chunk_id] = len(toks)
        for t in set(toks):
            self._df[t] += 1
        self._n += 1

    def remove(self, chunk_id: str) -> None:
        if chunk_id in self._docs:
            for t in self._docs[chunk_id]:
                self._df[t] -= 1
            del self._docs[chunk_id], self._len[chunk_id]
            self._n -= 1

    def search(self, query: str, top_k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]:
        """返回 [(chunk_id, bm25_score)]，按分排序，只算 allowed_ids（权限+版本过滤后的候选集）。"""
        if not self._n:
            return []
        q_toks = tokenize(query)
        avgdl = sum(self._len.values()) / self._n
        scores: dict[str, float] = {}
        for cid, counter in self._docs.items():
            if allowed_ids is not None and cid not in allowed_ids:
                continue
            s = 0.0
            dl = self._len[cid]
            for t in q_toks:
                tf = counter.get(t, 0)
                if not tf:
                    continue
                idf = math.log(1 + (self._n - self._df[t] + 0.5) / (self._df[t] + 0.5))
                s += idf * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * dl / avgdl))
            if s > 0:
                scores[cid] = s
        ranked = sorted(scores.items(), key=lambda x: -x[1])[:top_k]
        return ranked


# ---------------- RRF 融合 ----------------
def rrf_fuse(dense_hits: list[ChunkHit], sparse_hits: list[ChunkHit],
             top_k: int, dense_weight: float = 1.0, sparse_weight: float = 1.0) -> list[ChunkHit]:
    """Reciprocal Rank Fusion：rank 倒数加权，天然免调参。

    score(d) = Σ w / (k + rank_i(d))，k=60 平滑；
    两路各自 top_k 取倒数，双路都命中的 chunk 分数叠加（互补证据）。
    """
    acc: dict[str, tuple[float, ChunkHit]] = {}
    for hits, w in ((dense_hits, dense_weight), (sparse_hits, sparse_weight)):
        for rank, h in enumerate(hits, 1):
            add = w / (RRF_K + rank)
            if h.chunk_id in acc:
                total, keep = acc[h.chunk_id]
                acc[h.chunk_id] = (total + add, keep)
            else:
                acc[h.chunk_id] = (add, h)
    fused = sorted(acc.values(), key=lambda x: -x[0])
    out = []
    for total, h in fused[:top_k]:
        merged = h.model_copy(update={"score": round(total, 6)})
        out.append(merged)
    return out
