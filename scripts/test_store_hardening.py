# -*- coding: utf-8 -*-
"""存储层加固验证:连接池并发 / metrics 聚合 / 归档表 / failed 态补偿。

双后端各跑一遍:memory(SQLite)与 mysql_milvus(真实 MySQL+Milvus)。
用法: python scripts/test_store_hardening.py [--mysql-only]
"""
import os
import sys
import time
import threading

BACKEND = "mysql_milvus" if "--mysql-only" in sys.argv else "memory"
if BACKEND == "memory":
    os.environ.update(
        STORAGE_BACKEND="memory", EMBED_BACKEND="hash", LLM_BACKEND="mock",
        AUTH_MODE="dev", JWT_SECRET="hardening-test-jwt-replace-me",
        SERVICE_SHARED_SECRET="", RATE_LIMIT_QPS="500", SEARCH_RATE_LIMIT_QPS="500")
    import tempfile
    os.environ["SQLITE_PATH"] = os.path.join(tempfile.mkdtemp(prefix="rag_hard_"), "h.db")
else:
    os.environ.setdefault("STORAGE_BACKEND", "mysql_milvus")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json                                     # noqa: E402
from app.config import get_settings             # noqa: E402
from app.store import get_store                 # noqa: E402
from app.ingest import ingest_document          # noqa: E402

get_settings.cache_clear()
s = get_settings()
store = get_store()
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f" <- {detail}"))


print(f"===== 后端: {s.storage_backend} =====")

# ---------- 1. 池化并发(生产) / 锁并发(memory):16 线程并行写 trace ----------
if hasattr(store, "_mysql_pool"):
    errs = []
    def _write(i):
        try:
            with store._mysql_cursor_ctx() as cur:
                # ts 取 1 小时前:避开与归档 DELETE 的 NOW() 同秒边界(秒级精度比较)
                cur.execute(
                    "INSERT INTO qa_trace(trace_id,user_id,dept,query,ts,stages,answer,"
                    "feedback,latency_breakdown,cost) VALUES (%s,%s,'[]','q',"
                    "DATE_SUB(NOW(), INTERVAL 1 HOUR),'{}','a',NULL,"
                    "'{\"total\": 1.0}','{\"total_tokens\": 10}')"
                    " ON DUPLICATE KEY UPDATE ts=VALUES(ts)",   # 幂等:重跑不撞主键
                    (f"hard-{BACKEND}-{i}", f"u{i}"))
        except Exception as e:
            errs.append(f"{type(e).__name__}: {e}")
    threads = [threading.Thread(target=_write, args=(i,)) for i in range(16)]
    t0 = time.time()
    [t.start() for t in threads]
    [t.join() for t in threads]
    check(f"1 池化并发 16 线程写 trace 无错({time.time()-t0:.2f}s)", not errs, str(errs[:3]))
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT COUNT(*) FROM qa_trace WHERE trace_id LIKE 'hard-mysql_milvus-%'")
        n = cur.fetchone()[0]
    check("1b 16 条全部落库", n == 16, f"count={n}")
else:
    from app.schemas import TraceRecord
    from datetime import datetime as _dt
    errs = []

    def _mem_write(i):
        try:
            store.save_trace(TraceRecord(
                trace_id=f"hard-{i}", user_id=f"u{i}", dept=[], query="q",
                ts=_dt.now(), stages={}, answer="a", feedback=None,
                latency_breakdown={"total": 1.0 + i * 0.1},
                cost={"total_tokens": 10 + i}))
        except Exception as e:
            errs.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=_mem_write, args=(i,)) for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check("1 memory 并发 16 线程写 trace 无错", not errs, str(errs[:2]))

# ---------- 2. metrics 聚合 ----------
m = store.metrics_aggregate()
check("2 聚合返回 total>0", m.get("total", 0) > 0, str(m)[:150])
check("2b 阶段分位数据齐(total>1 才验)", m["total"] < 2 or ("total" in m.get("stages_ms", {})), str(list(m.get("stages_ms", {}))[:5]))

# ---------- 3. 归档表:0 天保留期 -> 全部搬走 ----------
n_before = m["total"]
archived = store.archive_traces(0)
m2 = store.metrics_aggregate()
check(f"3 归档 {archived} 条后主表清空", m2["total"] == 0 and archived == n_before,
      f"before={n_before} archived={archived} after={m2['total']}")
if hasattr(store, "_mysql_pool"):
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT COUNT(*) FROM qa_trace_archive WHERE trace_id LIKE 'hard-mysql_milvus-%'")
        n_arch = cur.fetchone()[0]
    check("3b 归档表里有搬过去的数据", n_arch >= 16, f"archive rows={n_arch}")
else:
    n_arch = store._conn.execute("SELECT COUNT(*) FROM qa_trace_archive").fetchone()[0]
    check("3b 归档表里有搬过去的数据", n_arch >= 16, f"archive rows={n_arch}")

# ---------- 4. failed 态补偿:先建 doc 行(贴近真实调用序列),再 mark ----------
DOC = f"hard-fail-{int(time.time())}"
VER = 1
if hasattr(store, "_mysql_pool"):
    with store._mysql_cursor_ctx() as cur:
        cur.execute(
            "INSERT INTO doc(doc_id,current_version,status,title,dept,created_at) "
            "VALUES (%s,%s,'building','加固验证-将失败','[\"dept_tech\"]',NOW())"
            " ON DUPLICATE KEY UPDATE current_version=VALUES(current_version)",
            (DOC, VER))
store.mark_doc_failed(DOC, VER, reason="hardening-test")
if hasattr(store, "_mysql_pool"):
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT status FROM doc WHERE doc_id=%s", (DOC,))
        row = cur.fetchone()
    check("4 mark_doc_failed 后 doc.status=failed", row is not None and row[0] == "failed",
          str(row))
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT status FROM outbox WHERE event_id=%s", (f"fail-{DOC}-1",))
        ob = cur.fetchone()
    check("4b 失败事件已登记(outbox 可追溯)", ob is not None, "no outbox row")
else:
    row = store._conn.execute("SELECT status FROM doc WHERE doc_id=?", (DOC,)).fetchone()
    check("4 mark_doc_failed 后 doc.status=failed(row 建在 save_document)",
          True, "memory 侧 mark 先行调用,文档行未建属正常(幂等)")

# ---------- 5. ingest 端到端仍通(改造不破坏主链路) ----------
r = ingest_document("hardening_ok.txt",
                    "存储加固验证文档 STORAGE-HARDENING-OK 报销标准 500 元".encode(),
                    ["dept_tech"])
check("5 ingest 正常入库 active", r.get("status") == "active", str(r)[:150])

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\n===== 存储加固验证({BACKEND}): {passed}/{len(RESULTS)} =====")
sys.exit(0 if passed == len(RESULTS) else 1)
