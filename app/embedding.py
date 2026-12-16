"""Embedding 抽象：hash（零依赖、确定性、仅链路测试）| local（BGE-M3）。

生产切 local 后必须同步改 collection 名（embed_model_ver 参与命名），
因为向量空间变了，旧向量不可混用 —— 方案 4.5 第 7 条。
"""
from __future__ import annotations
import hashlib
import math
import re
import numpy as np
from app.config import get_settings


class BaseEmbedder:
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError

    @property
    def dim(self) -> int:
        raise NotImplementedError

    @property
    def version(self) -> str:
        """参与 embedding_cache key 与 collection 命名。"""
        raise NotImplementedError


class HashEmbedder(BaseEmbedder):
    """确定性伪向量：同一文本必得同一向量，语义不保证。

    仅用于 P0 骨架在无模型环境跑通全链路 + 评测脚本自测。
    绝不可用于生产语义检索 —— 已在日志与文档反复标注。
    """
    def __init__(self, dim: int = 256):
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def version(self) -> str:
        return f"hash_v1_d{self._dim}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vec = np.zeros(self._dim, dtype=np.float32)
            tokens = re.findall(r"[\w\u4e00-\u9fff]+", text.lower())
            for tok in tokens:
                h = hashlib.md5(tok.encode("utf-8")).digest()
                idx = int.from_bytes(h[:4], "little") % self._dim
                sign = 1.0 if h[4] % 2 == 0 else -1.0
                vec[idx] += sign
            norm = np.linalg.norm(vec)
            if norm > 0:
                vec /= norm
            out.append(vec.tolist())
        return out


class LocalEmbedder(BaseEmbedder):
    """BGE-M3 本地模型。首次加载会下载模型，生产建议预置 MODEL_PATH。"""
    def __init__(self, model_path: str, device: str = "cpu"):
        from sentence_transformers import SentenceTransformer
        self._model = SentenceTransformer(model_path, device=device)

    @property
    def dim(self) -> int:
        return self._model.get_sentence_embedding_dimension()

    @property
    def version(self) -> str:
        return "bge-m3-v1"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vecs = self._model.encode(
            texts, normalize_embeddings=True, batch_size=32, show_progress_bar=False
        )
        return np.asarray(vecs, dtype=np.float32).tolist()


_embedder: BaseEmbedder | None = None


def get_embedder() -> BaseEmbedder:
    global _embedder
    if _embedder is None:
        s = get_settings()
        if s.embed_backend == "local":
            _embedder = LocalEmbedder(s.model_path, s.model_device)
        else:
            _embedder = HashEmbedder(s.embed_dim)
    return _embedder
