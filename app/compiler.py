"""知识编译（最小实现）：单文档 → 结构化 Wiki 摘要，作为检索增强产物。

对齐方案 P3 与 RAGFlow 1.0 的 Knowledge Compilation 思路，但做诚实裁剪：
- 本版不调 LLM（无 Key 依赖、确定性、零成本）：规则抽取标题/数值/列表结构
- 产物是「可检索的导览 chunk」：命中时提供整篇结构地图，减少逐 chunk 试探
- 与引用快照同源：编译产物记 compile_ver + 源 chunk 血缘，可随版本失效

使用方式（两条路）：
1. 显式触发：python scripts/compile_wiki.py --doc <doc_id>（当前唯一入口）
2. 尚未接通「入库时自动编译」：compiler.py 无 COMPILE_WIKI 开关、ingest.py 不调用本模块——
   配置该环境变量不会有任何效果（勿按旧文档配置）
"""
from __future__ import annotations

import re
from datetime import datetime

from app.config import get_settings
from app.store import get_store

COMPILE_VER = "wiki_rule_v1"


def extract_structure(text: str) -> dict:
    """规则抽取文档结构：标题层级 / 数值断言 / 列表项 / 关键句。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    headings, numerics, bullets, key_sents = [], [], [], []
    for ln in lines:
        # 标题：markdown # / 行末无标点的短行 / 编号行（1. / 一、）
        if re.match(r"^#{1,6}\s+", ln):
            headings.append(ln.lstrip("# "))
        elif re.match(r"^([一二三四五六七八九十]+、|\d+[.、])\s*", ln) and len(ln) < 40:
            headings.append(re.sub(r"^([一二三四五六七八九十]+、|\d+[.、])\s*", "", ln))
        elif len(ln) < 30 and not re.search(r"[。？！.,;：:]", ln) and len(ln) > 6:
            headings.append(ln)
        # 数值断言：含数量词的句子（企业制度类文档的硬信息）
        m = re.search(r"[^。；\n]*?[0-9]+(?:\.[0-9]+)?\s*(?:元|天|次|人|年|月|日|个|条|%|倍|万)[^。；\n]*", ln)
        if m:
            numerics.append(m.group().strip())
        # 列表项
        if re.match(r"^[-*·•]\s+", ln):
            bullets.append(ln.lstrip("-*·• "))
        # 关键句：句号切分后含"应当/必须/不得/可/需/流程"等制度词
        for sent in re.split(r"[。]", ln):
            if re.search(r"应当|必须|不得|禁止|需|流程|申请|审批|标准|上限|期限", sent) and 10 < len(sent) < 120:
                key_sents.append(sent.strip())
    return {"headings": headings[:20], "numerics": numerics[:30],
            "bullets": bullets[:20], "key_sentences": key_sents[:40]}


def compile_wiki(doc_id: str) -> dict:
    """把单文档编译为 Wiki 导览 chunk 并入库（幂等，compile_ver 参与主键）。"""
    s = get_settings()
    store = get_store()
    ver = store.get_current_version(doc_id)
    if ver is None:
        raise ValueError(f"doc {doc_id} 不存在")

    # 从 store 读取该文档当前版本的全部 chunk（走元信息表，不走向量）
    texts = _doc_chunk_texts(store, doc_id, ver)
    full_text = "\n".join(texts)
    st = extract_structure(full_text)

    # 生成 Wiki 产物：结构地图 + 数值摘要（确定性规则，非 LLM）
    parts = [f"# 文档导览（{doc_id} v{ver}，{COMPILE_VER}，编译于 {datetime.now():%F}）"]
    if st["headings"]:
        parts.append("## 章节结构\n" + "\n".join(f"- {h}" for h in st["headings"]))
    if st["numerics"]:
        parts.append("## 关键数值\n" + "\n".join(f"- {n}" for n in st["numerics"]))
    if st["bullets"]:
        parts.append("## 条目\n" + "\n".join(f"- {b}" for b in st["bullets"]))
    if st["key_sentences"]:
        parts.append("## 制度要点\n" + "\n".join(f"- {k}" for k in st["key_sentences"]))
    wiki_text = "\n\n".join(parts) if len(parts) > 1 else "（文档未抽取到结构化内容）"

    # 编译产物作为特殊 chunk 入库：lineage 指向源 chunk，检索可命中
    from app.embedding import get_embedder
    import hashlib
    emb = get_embedder()
    cid = hashlib.sha256(f"{doc_id}:v{ver}:{COMPILE_VER}".encode()).hexdigest()[:32]
    vector = emb.embed([wiki_text])[0]
    row = {"chunk_id": cid, "seq": 9999, "chunk_hash": hashlib.sha256(
        wiki_text.encode()).hexdigest(), "text": wiki_text, "page": 0,
        "section": f"wiki@{COMPILE_VER}", "parent_id": "", "dense": vector}
    store.save_document(
        doc_id=doc_id, title=f"[wiki] {doc_id}", dept=_doc_dept(store, doc_id),
        file_hash=f"compiled-{COMPILE_VER}", version=ver,
        chunker_ver=COMPILE_VER, embed_model_ver=emb.version, chunks=[row])
    # 双写一致性修复：wiki chunk 必须同步 Milvus 派生索引。
    # 原实现只落 MySQL——检索（Milvus）侧查不到编译产物，且对账出 missing。
    if hasattr(store, "sync_chunks_to_milvus"):
        store.sync_chunks_to_milvus(doc_id, ver)
    return {"doc_id": doc_id, "version": ver, "compile_ver": COMPILE_VER,
            "wiki_chunk_id": cid, "wiki_len": len(wiki_text),
            "stats": {k: len(v) for k, v in st.items()}}


def _doc_chunk_texts(store, doc_id: str, version: int) -> list[str]:
    """兼容两个 store 实现读取 chunk 文本。"""
    if hasattr(store, "_conn"):  # memory 后端
        rows = store._conn.execute(
            "SELECT text FROM chunk WHERE doc_id=? AND version=? ORDER BY seq",
            (doc_id, version)).fetchall()
        return [r["text"] for r in rows]
    conn = store._mysql_pool.acquire()
    try:
        cur = conn.cursor()
        cur.execute("SELECT text FROM chunk WHERE doc_id=%s AND version=%s ORDER BY seq",
                    (doc_id, version))
        rows = cur.fetchall()
        cur.close()
    finally:
        store._mysql_pool.release(conn)
    return [r[0] for r in rows]


def _doc_dept(store, doc_id: str) -> list[str]:
    import json
    if hasattr(store, "_conn"):
        row = store._conn.execute(
            "SELECT dept FROM doc WHERE doc_id=?", (doc_id,)).fetchone()
        return json.loads(row["dept"] or "[]") if row else []
    conn = store._mysql_pool.acquire()
    try:
        cur = conn.cursor()
        cur.execute("SELECT dept FROM doc WHERE doc_id=%s", (doc_id,))
        row = cur.fetchone()
        cur.close()
    finally:
        store._mysql_pool.release(conn)
    return json.loads(row[0] or "[]") if row else []
