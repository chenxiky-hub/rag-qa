"""端到端自测：用真实核心模块跑通一条完整 RAG 链路（零外部服务）。

覆盖：固定切片 → 三层 hash → embedding → 存储双写 → 版本软切换 →
     多部门/ACL 权限过滤 → dense 召回 → 带引用生成 → 五层 trace → 成本计量 → trace 回放。

设计：绕开只依赖 PyMuPDF 的 PDF 解析（改用直接注入 PageText）和 HTTP 层，
因此只需 pydantic / pydantic-settings / numpy，无需 fastapi / fitz / Milvus / 平台 Key。

运行（在任意装了上述依赖的 Python 环境）：
    python scripts/selftest_e2e.py
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 四档降级 + 隔离数据库，绝不污染真实数据
_TMP = tempfile.mkdtemp(prefix="rag_e2e_")
os.environ["STORAGE_BACKEND"] = "memory"
os.environ["EMBED_BACKEND"] = "hash"
os.environ["LLM_BACKEND"] = "mock"
os.environ["AUTH_MODE"] = "dev"
os.environ["SQLITE_PATH"] = os.path.join(_TMP, "e2e.db")
os.environ["CHUNK_SIZE"] = "120"
os.environ["CHUNK_OVERLAP"] = "20"
os.environ["TOP_K"] = "10"

from app.config import get_settings           # noqa: E402
from app.embedding import get_embedder        # noqa: E402
from app.generate import generate_answer      # noqa: E402
from app.governance import Tracer             # noqa: E402
from app.ingest import CHUNKER_VER, PageText, make_chunks  # noqa: E402
from app.schemas import UserContext           # noqa: E402
from app.store import get_store               # noqa: E402


def _save_version(store, embedder, doc_id, title, dept, version, pages):
    """复用真实的 make_chunks + embedding + store 双写入库路径。"""
    chunks = make_chunks(doc_id, version, pages)
    vectors = embedder.embed([c.text for c in chunks])
    rows = [{
        "chunk_id": c.chunk_id, "seq": c.seq, "chunk_hash": c.chunk_hash,
        "text": c.text, "page": c.page, "section": c.section,
        "parent_id": c.parent_id, "dense": vec,
    } for c, vec in zip(chunks, vectors)]
    store.save_document(
        doc_id=doc_id, title=title, dept=dept,
        file_hash=hashlib.sha256(title.encode()).hexdigest(),
        version=version, chunker_ver=CHUNKER_VER,
        embed_model_ver=embedder.version, chunks=rows)
    store.set_current_version(doc_id, version)
    return {c["chunk_id"] for c in rows}


def main():
    s = get_settings()
    store = get_store()
    emb = get_embedder()
    assert s.storage_backend == "memory" and s.embed_backend == "hash"

    doc_id = "doc_policy"
    dept = ["dept_tech"]
    v1_pages = [
        PageText(page=1, text="差旅报销制度\n一线城市出差住宿费每天上限 500 元，交通费实报实销。"
                              "报销需在出差结束后 30 天内提交，逾期不予受理。"),
        PageText(page=2, text="年假制度\n工作满一年享有 15 天带薪年假，未休年假最多结转 5 天至次年。"),
    ]

    # ---- 1. 入库 v1 ----
    v1_ids = _save_version(store, emb, doc_id, "员工手册.md", dept, 1, v1_pages)
    assert len(v1_ids) >= 2, "应切出至少 2 个 chunk"
    assert store.get_current_version(doc_id) == 1
    print(f"[OK] 1. v1 入库：{len(v1_ids)} chunks，current_version=1")

    # ---- 2. 五层 trace 化的完整问答链路 ----
    query = "差旅报销标准是多少"
    user = UserContext(user_id="u_tech", dept=dept, role="user")
    tracer = Tracer(query, user, trace_id="tr-e2e-001")
    qv = emb.embed([query])[0]

    tracer.mark("L1_retrieve", candidate_count=0, backend=s.storage_backend)
    hits = store.search(qv, s.top_k, user, tracer.trace_id)
    assert hits, "同部门用户应召回文档"
    tracer.stages["L1_retrieve"]["candidate_count"] = len(hits)
    tracer.stages["L1_retrieve"]["top_chunk_ids"] = [h.chunk_id for h in hits]

    tracer.mark("L2_rerank", skipped="P0 无 rerank，P1 补齐")   # 字段先埋，结构不返工
    tracer.mark("L3_truncate", selected=len(hits), budget=s.context_token_budget)
    tracer.mark("L4_context_position", order=[h.chunk_id for h in hits])

    answer, citations, cost = generate_answer(query, hits, tracer.trace_id)
    tracer.mark("L5_generate", model="mock", has_citation=bool(citations))
    tracer.answer = answer
    tracer.cost = cost
    tracer.finish(store)

    assert citations and citations[0].text == hits[0].text, "引用快照必须存命中时原文"
    assert citations[0].marker == "[1]"
    assert all(h.chunk_id in v1_ids for h in hits), "召回应只命中当前版本 chunk"
    print(f"[OK] 2. 问答链路：召回 {len(hits)} 条，引用快照 {len(citations)} 条，"
          f"cost.total_tokens={cost.total_tokens}")

    # ---- 3. trace 回放（五层归因证据可查） ----
    rec = store.get_trace("tr-e2e-001")
    assert rec is not None
    need = {"L1_retrieve", "L2_rerank", "L3_truncate", "L4_context_position", "L5_generate"}
    assert need.issubset(rec.stages.keys()), f"五层 trace 缺层：{need - set(rec.stages)}"
    assert "total" in rec.latency_breakdown
    assert rec.cost["total_tokens"] > 0
    print(f"[OK] 3. trace 回放：五层齐全，耗时 breakdown={list(rec.latency_breakdown)}")

    # ---- 4. 权限过滤：不同部门 / ACL 两个维度独立 ----
    other = UserContext(user_id="u_fin", dept=["dept_finance"], role="user")
    assert store.search(qv, s.top_k, other, "tr-e2e-002") == [], "无交集部门不得召回"

    acl_user = UserContext(user_id="u_acl", dept=["dept_finance"], acl=[doc_id], role="user")
    assert store.search(qv, s.top_k, acl_user, "tr-e2e-003"), "文档级 ACL 应能单独授权可见"
    print("[OK] 4. 权限过滤：部门无交集拦截，文档 ACL 单独授权生效")

    # ---- 5. 版本软切换：更新后旧版 chunk 不再可见 ----
    v2_pages = [
        PageText(page=1, text="差旅报销制度\n一线城市出差住宿费每天上限 800 元，交通费实报实销。"
                              "报销需在出差结束后 15 天内提交。"),
        PageText(page=2, text="年假制度\n工作满一年享有 15 天带薪年假，未休年假最多结转 5 天至次年。"),
    ]
    v2_ids = _save_version(store, emb, doc_id, "员工手册.md", dept, 2, v2_pages)
    assert store.get_current_version(doc_id) == 2
    hits2 = store.search(qv, s.top_k, user, "tr-e2e-004")
    assert hits2 and all(h.chunk_id in v2_ids for h in hits2), "切换后不得召回 v1 旧 chunk"
    assert not (set(h.chunk_id for h in hits2) & v1_ids)
    print(f"[OK] 5. 版本软切换：v2 生效，旧版 {len(v1_ids)} chunks 全部不可见")

    # ---- 6. 幂等 upsert：重复同步同版本不产生重复 chunk ----
    before = len(store._meta)
    _save_version(store, emb, doc_id, "员工手册.md", dept, 2, v2_pages)
    after = len(store._meta)
    assert before == after, f"幂等失败：{before} -> {after}"
    print(f"[OK] 6. 幂等 upsert：重复入库 chunk 数保持 {after}")

    # ---- 7. outbox 事件已落库（双写一致性基础） ----
    rows = store._conn.execute("SELECT event_id,status FROM outbox").fetchall()
    assert len(rows) >= 2 and all(r[1] == "pending" for r in rows)
    print(f"[OK] 7. outbox：{len(rows)} 条待投递索引事件")

    print("\n=== 端到端自测 7/7 通过（真实核心模块，无外部服务）===")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
