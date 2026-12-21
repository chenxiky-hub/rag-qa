# -*- coding: utf-8 -*-
"""删除可见性窗口 + 向量 GC 验证(P1 治理闭环)。

A. delete_doc 软删先行:注入 Milvus 删除故障后文档仍立即不可见——
   软删提交 → 新请求版本映射失去该 doc → 检索/BM25/列表三处一致不可见;
   残留向量由 GC 收走(自愈,不阻断删除语义)。
B. gc_vectors 单测:classify 三类归类 / 护栏(orphan 占比>50% 拒绝并零删除) /
   正常路径(精确删 orphan、expected 不动、复核退出 0)。
C. (--mysql-only) 真实链路:故障注入删除 → Milvus 向量确实残留 →
   gc_vectors --apply 清零 → dry-run 复查干净。

默认 memory(SQLite+hash 向量,零外部依赖);--mysql-only 走真实 MySQL+Milvus。
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

MYSQL_ONLY = "--mysql-only" in sys.argv
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
if MYSQL_ONLY:
    os.environ["STORAGE_BACKEND"] = "mysql_milvus"
else:
    os.environ.setdefault("STORAGE_BACKEND", "memory")
    os.environ.setdefault(
        "SQLITE_PATH", os.path.join(ROOT, "data", "_test_delete_gc.db"))
os.environ.setdefault("RERANK_BACKEND", "off")
if not MYSQL_ONLY:
    os.environ.setdefault("EMBED_BACKEND", "hash")   # memory 降级模式零依赖
    # mysql 模式必须用 .env 的真实后端(local BGE-M3,1024 维与 collection 对齐)

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name,
          ("" if ok else "| " + str(detail)[:140]), flush=True)


from app.schemas import UserContext  # noqa: E402
from app.embedding import get_embedder  # noqa: E402
import gc_vectors  # noqa: E402
from app.store import get_store  # noqa: E402
from app.ingest import ingest_document  # noqa: E402

store = get_store()
USER = UserContext(user_id="gc_user", dept=["dept_tech"], role="admin")


def _search(q: str):
    vec = get_embedder().embed([q])[0]
    res = store.search_hybrid(q, vec, 10, USER, "gc-test-trace") or {}
    hits = res.get("hits") if isinstance(res, dict) else res
    return hits or []


def _hit(qs):
    for q in qs:
        for h in _search(q):
            if doc_id == (h.get("doc_id") if isinstance(h, dict) else getattr(h, "doc_id", None)):
                return True
    return False


MARK = f"GC-DEL-TEST-{int(time.time())}"

# ================= B. gc_vectors 单测(stub,无副作用) =================
_EXPECTED = {f"c{i}": ("d1", 2) for i in range(1, 6)}
_DOCVER = {"d1": 2, "d2": 2}
_ACTUAL = dict(_EXPECTED)
_ACTUAL.update({"c9": ("d1", 1), "c10": ("d9", 1)})   # 2 条 orphan


class _FakeMilvus:
    def __init__(self):
        self.deleted_filters = []
        self._clean = False

    def query(self, collection_name=None, filter=None, output_fields=None,
              limit=None, offset=None):
        if self._clean:
            return [{"chunk_id": c, "doc_id": d, "version": v}
                    for c, (d, v) in _EXPECTED.items()]
        return [{"chunk_id": c, "doc_id": d, "version": v}
                for c, (d, v) in _ACTUAL.items()]

    def delete(self, collection_name=None, filter=None):
        self.deleted_filters.append(filter)
        self._clean = True
        return len(filter.split(","))

    def flush(self, collection_name=None):
        pass


class _FakeStore:
    def __init__(self, milvus):
        self.milvus = milvus
        self.collection = "fake_col"


_FAKE = _FakeMilvus()
_orig = {k: getattr(gc_vectors, k) for k in
         ("load_expected", "load_doc_version", "scan_milvus",
          "scan_milvus_strong", "_strong_client",
          "MySQLMilvusStore", "get_settings")}
try:
    gc_vectors.load_expected = lambda store: dict(_EXPECTED)
    gc_vectors.load_doc_version = lambda store: dict(_DOCVER)
    gc_vectors.scan_milvus = lambda store: (
        dict(_EXPECTED) if _FAKE._clean else dict(_ACTUAL))   # 删除后复核反映清理
    gc_vectors.MySQLMilvusStore = lambda s: _FakeStore(_FAKE)
    gc_vectors.get_settings = lambda: None

    b = gc_vectors.classify(_EXPECTED, _ACTUAL, _DOCVER)
    check("B1 classify 三类归类(stale/ghost_doc/ghost_chunk)",
          (len(b["stale_version"]), len(b["ghost_doc"]),
           len(b["ghost_chunk"])) == (1, 1, 0)
          and "c9" in b["stale_version"] and "c10" in b["ghost_doc"],
          str({k: v for k, v in b.items()}))

    # ---- B2:正常路径(占比 2/7≈29%<50% 放行,精确删 orphan) ----
    gc_vectors.scan_milvus = lambda store: (
        dict(_EXPECTED) if _FAKE._clean else dict(_ACTUAL))
    gc_vectors.scan_milvus_strong = gc_vectors.scan_milvus   # 复核同源(fake 无抖动)
    gc_vectors.MySQLMilvusStore = lambda s: _FakeStore(_FAKE)
    gc_vectors.get_settings = lambda: None
    gc_vectors._strong_client = lambda store: _FAKE   # 强一致客户端也用 fake
    sys.argv = ["gc_vectors.py", "--apply"]
    rc_ok = gc_vectors.main()
    check("B2 正常路径:精确删 2 条 orphan、expected 不动、复核退出 0",
          rc_ok == 0 and len(_FAKE.deleted_filters) == 1
          and "c9" in _FAKE.deleted_filters[0]
          and "c10" in _FAKE.deleted_filters[0]
          and '"c1"' not in _FAKE.deleted_filters[0].replace('"c10"', '"#"'),
          f"rc={rc_ok} deleted={_FAKE.deleted_filters}")

    # ---- B3:护栏(orphan 占比 12/17≈71%>50% 拒绝) ----
    _ACTUAL.update({f"o{i}": ("dx", 1) for i in range(3, 15)})
    _FAKE2 = _FakeMilvus()
    gc_vectors.scan_milvus = lambda store: dict(_ACTUAL)   # 护栏拒绝场景无复核
    gc_vectors.MySQLMilvusStore = lambda s: _FakeStore(_FAKE2)
    rc_refuse = gc_vectors.main()
    check("B3 护栏:orphan 占比 12/17≈71%>50% 拒绝(退出 2,零删除)",
          rc_refuse == 2 and not _FAKE2.deleted_filters,
          f"rc={rc_refuse} deleted={_FAKE2.deleted_filters}")
finally:
    for k, v in _orig.items():
        setattr(gc_vectors, k, v)
sys.argv = [a for a in sys.argv]   # 还原(测试脚本自身参数不动)

# ================= A. delete_doc 软删先行(注入故障) =================
r = ingest_document(
    "gc_del.txt",
    f"{MARK} 报销标准 500 元,删除可见性窗口验证文档".encode(),
    ["dept_tech"])
doc_id = r.get("doc_id") or ""
check("A0 前置:测试文档入库 active", bool(doc_id) and r.get("status") == "active",
      str(r)[:140])

hits0 = _hit([MARK + " 报销标准", MARK])
check("A0b 前置:删除前检索可命中", hits0,
      "检索未能命中刚入库的测试文档")

orig_del = getattr(store, "milvus", None) and store.milvus.delete


def _boom(**kw):
    raise RuntimeError("injected milvus delete failure")


if orig_del is not None:
    store.milvus.delete = _boom
try:
    res = store.delete_doc(doc_id)
finally:
    if orig_del is not None:
        store.milvus.delete = orig_del

check("A1 delete_doc 正常返回(删故障不阻断)", isinstance(res, dict)
      and res.get("chunks_removed", 0) >= 1, str(res)[:140])

docs = store.list_docs()
check("A2 MySQL/doc 列表已无该文档",
      all(d.get("doc_id") != doc_id for d in docs), f"docs={len(docs)}")

hits1 = _hit([MARK + " 报销标准", MARK])
check("A3 检索不再命中——删除可见性窗口归零(核心)", not hits1,
      "软删+硬删后检索仍命中已删文档")

check("A4 delete_doc 幂等:不存在文档返回 None",
      store.delete_doc("no-such-doc-xyz") is None)

# ================= C. 真实链路:残留 → GC 清零(--mysql-only) =================
if MYSQL_ONLY:
    res = store.milvus.query(
        collection_name=store.collection, filter=f'doc_id == "{doc_id}"',
        output_fields=["chunk_id"], limit=100)
    check("C1 故障注入生效:Milvus 向量确实残留",
          len(res) >= 1, f"rows={len(res)}")

    sys.argv = ["gc_vectors.py", "--apply"]
    rc_apply = gc_vectors.main()
    check("C2 gc_vectors --apply 清理成功(退出 0)", rc_apply == 0, f"rc={rc_apply}")

    sys.argv = ["gc_vectors.py"]
    rc_dry = gc_vectors.main()
    check("C3 复查:GC 后 dry-run 干净(退出 0)", rc_dry == 0, f"rc={rc_dry}")

    res2 = store.milvus.query(
        collection_name=store.collection, filter=f'doc_id == "{doc_id}"',
        output_fields=["chunk_id"], limit=100)
    check("C4 残留向量已被 GC 收走", len(res2) == 0, f"rows={len(res2)}")

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\n===== 删除窗口与GC验证({'mysql_milvus' if MYSQL_ONLY else 'memory'}): "
      f"{passed}/{len(RESULTS)} =====")
sys.exit(0 if passed == len(RESULTS) else 1)
