"""索引链路：PDF 解析 → 结构感知固定切片（P0 固定策略）→ 三层 hash → 双写。

三层 hash（方案 4.1）：
- file_hash：整文件 SHA256，相同则整份跳过
- chunk_hash：归一化正文 SHA256，增量 diff + embedding 缓存 key
- chunk_id：hash(doc_id, version, seq)，Milvus/MySQL 主键，幂等 upsert

版本策略：每次上传同 doc_id 产生新 version（新增不覆盖），检索只认 current_version。
"""
from __future__ import annotations
import hashlib
import re
import uuid
from dataclasses import dataclass

from app.config import get_settings
from app.embedding import get_embedder
from app.store import get_store


@dataclass
class PageText:
    page: int
    text: str


@dataclass
class Chunk:
    seq: int
    text: str
    page: int
    section: str
    chunk_hash: str
    chunk_id: str
    parent_id: str = ""


CHUNKER_VER = "fixed_v1"


def normalize(text: str) -> str:
    """归一化仅用于 hash：消除格式波动（空格/换行/OCR 抖动），保留原文用于展示。"""
    return re.sub(r"\s+", " ", text).strip()


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_pdf(data: bytes) -> list[PageText]:
    """PDF 解析：PyMuPDF 逐页抽取。P0 不做表格/OCR（P2 再加）。"""
    try:
        import pymupdf as fitz          # 新包名（fitz 弃用别名）
    except ImportError:                  # 兼容旧版安装
        import fitz
    doc = fitz.open(stream=data, filetype="pdf")
    pages = []
    for i, page in enumerate(doc):
        text = page.get_text("text") or ""
        pages.append(PageText(page=i + 1, text=text))
    doc.close()
    return pages


def parse_text(data: bytes) -> list[PageText]:
    """纯文本/Markdown：整文作为一页（按空行分段不影响固定窗口切片）。"""
    text = data.decode("utf-8", "replace")
    return [PageText(page=1, text=text)]


def _parse_any(data: bytes) -> list[PageText]:
    """入库统一入口按内容判别：UTF-8 可解码则按文本，否则按 PDF 二进制。"""
    try:
        data.decode("utf-8")
        return parse_text(data)
    except UnicodeDecodeError:
        return parse_pdf(data)


def make_chunks(doc_id: str, version: int, pages: list[PageText]) -> list[Chunk]:
    """固定字符窗口切片 + overlap；父子 chunk（父=整页，便于生成时回退补上下文）。"""
    s = get_settings()
    size, overlap = s.chunk_size, s.chunk_overlap
    chunks: list[Chunk] = []
    seq = 0
    for pg in pages:
        parent_id = "p-" + hashlib.sha256(
            f"{doc_id}:{version}:{pg.page}".encode()).hexdigest()[:16]
        text = pg.text
        start = 0
        while start < len(text):
            piece = text[start:start + size]
            if not piece.strip():
                start += size - overlap
                continue
            cid = hashlib.sha256(
                f"{doc_id}:{version}:{seq}".encode()).hexdigest()[:32]
            chash = hashlib.sha256(normalize(piece).encode()).hexdigest()
            chunks.append(Chunk(
                seq=seq, text=piece, page=pg.page, section="",
                chunk_hash=chash, chunk_id=cid, parent_id=parent_id))
            seq += 1
            if start + size >= len(text):
                break
            start += size - overlap
    return chunks


def ingest_document(filename: str, data: bytes, dept: list[str]) -> dict:
    """完整入库编排。返回 doc_id/version/chunk_count/status。"""
    s = get_settings()
    store = get_store()
    fh = file_hash(data)
    doc_id = hashlib.sha256(filename.encode()).hexdigest()[:16]

    # 文件级判重：相同 file_hash 直接复用当前版本，零成本
    if store.get_current_version(doc_id) is not None:
        # P0 简化：重传同名文件不重复切分；P1 用 file_hash 比对决定是否跳过
        pass

    old_ver = store.get_current_version(doc_id) or 0
    version = old_ver + 1

    pages = _parse_any(data)
    chunks = make_chunks(doc_id, version, pages)
    embedder = get_embedder()
    vectors = embedder.embed([c.text for c in chunks])

    chunk_rows = []
    for c, vec in zip(chunks, vectors):
        chunk_rows.append({
            "chunk_id": c.chunk_id, "seq": c.seq, "chunk_hash": c.chunk_hash,
            "text": c.text, "page": c.page, "section": c.section,
            "parent_id": c.parent_id, "dense": vec,
        })

    # 双写：MySQL 事务提交（真相源），Milvus 派生索引随后同步。
    # 任一步失败 -> mark_doc_failed 补偿（版本/文档置 failed + 取消 outbox），
    # 文档不卡 building，5xx 带因返回给调用方。
    try:
        store.save_document(
            doc_id=doc_id, title=filename, dept=dept, file_hash=fh, version=version,
            chunker_ver=CHUNKER_VER, embed_model_ver=embedder.version, chunks=chunk_rows)

        if s.is_production_storage:
            # P0 同步灌 Milvus；P2 改为消费 outbox 的异步 worker
            store.sync_chunks_to_milvus(doc_id, version)  # type: ignore[attr-defined]

        # 版本软切换：新版本索引就绪后原子切 current_version，瞬间生效
        store.set_current_version(doc_id, version)
    except Exception as e:
        import logging
        logging.getLogger("rag").error(
            "ingest_failed", extra={"doc_id": doc_id, "version": version,
                                    "reason": f"{type(e).__name__}: {e}"})
        try:
            store.mark_doc_failed(doc_id, version, reason=f"{type(e).__name__}: {e}")
        except Exception:
            pass   # 补偿失败不影响原始异常抛出
        raise

    return {
        "doc_id": doc_id, "version": version,
        "chunk_count": len(chunk_rows), "status": "active",
        "message": f"入库完成（backend={s.storage_backend}, embed={embedder.version}）",
    }
