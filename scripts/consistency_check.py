"""MySQL ↔ Milvus 一致性对账（双写一致性的日常体检）。

检查三类偏差：
1. MySQL 中 active 版本的 chunk 是否都在 Milvus（漏投递）
2. Milvus 中是否存在非 current_version 的 chunk（旧版未清理 / 幽灵证据）
3. outbox 是否有长pending 事件（worker 卡住）

只读，不修复；修复动作由 operator 明确执行。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

sys.path.insert(0, __file__.rsplit("\\", 2)[0] if "\\" in __file__ else __file__.rsplit("/", 2)[0])

from app.config import get_settings       # noqa: E402
from app.store import MySQLMilvusStore    # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="输出 JSON 供监控采集")
    args = ap.parse_args()
    s = get_settings()
    store = MySQLMilvusStore(s)

    conn = store._mysql_pool.acquire()
    try:
        cur = conn.cursor()
        cur.execute("SELECT doc_id,current_version FROM doc WHERE status='active'")
        version_map = dict(cur.fetchall())
        cur.execute("SELECT chunk_id,doc_id,version FROM chunk")
        rows = cur.fetchall()
        cur.execute("SELECT event_id,status,retry_count FROM outbox WHERE status='pending'")
        pending = cur.fetchall()
        cur.close()
    finally:
        store._mysql_pool.release(conn)

    expected = {r[0] for r in rows
                if version_map.get(r[1]) == r[2]}   # 只认 current_version
    # Milvus query 有 16384 上限：分页取全量
    actual: dict = {}
    expr = 'chunk_id != ""'
    offset = 0
    while True:
        res = store.milvus.query(collection_name=store.collection, filter=expr,
                                 output_fields=["chunk_id", "doc_id", "version"],
                                 limit=16384, offset=offset)
        if not res:
            break
        for e in res:
            actual[e["chunk_id"]] = e
        if len(res) < 16384:
            break
        offset += 16384

    missing = sorted(expected - set(actual))       # MySQL 有、Milvus 没有
    orphan = sorted(set(actual) - expected)        # Milvus 有、不该可见
    stale_outbox = [p for p in pending if p[2] >= 3]

    report = {
        "mysql_active_chunks": len(expected),
        "milvus_chunks": len(actual),
        "missing_in_milvus": len(missing),
        "orphan_in_milvus": len(orphan),
        "pending_outbox": len(pending),
        "stale_outbox": len(stale_outbox),
        "sample_missing": missing[:10],
        "sample_orphan": orphan[:10],
        "outbox_by_status": dict(Counter(p[1] for p in pending)),
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("=== MySQL ↔ Milvus 一致性对账 ===")
        for k in ("mysql_active_chunks", "milvus_chunks", "missing_in_milvus",
                  "orphan_in_milvus", "pending_outbox", "stale_outbox"):
            flag = " ⚠" if k in ("missing_in_milvus", "orphan_in_milvus", "stale_outbox") and report[k] else ""
            print(f"  {k}: {report[k]}{flag}")
        if missing:
            print("  漏投递样例:", missing[:5], "→ 重投 outbox 或执行 rebuild_milvus.py")
        if orphan:
            print("  幽灵证据样例:", orphan[:5], "→ 检查版本切换与 GC 周期")
    # 有偏差时退出码非 0，便于 cron/监控告警
    return 1 if (missing or orphan or stale_outbox) else 0


if __name__ == "__main__":
    raise SystemExit(main())
