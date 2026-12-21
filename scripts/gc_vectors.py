# -*- coding: utf-8 -*-
"""向量 GC:清理 Milvus 中的旧版本与 orphan 向量(MySQL 真相源为准)。

背景:版本软切换/文档硬删后,Milvus 派生索引会残留两类偏差(旧向量 GC 属 P2,
检索按 version=current 过滤不可见、不污染,但占空间且一致性对账持续报警):
  stale_version: doc 仍在 MySQL 且 active,但向量 version != current_version
  ghost_doc:     doc 已不在 doc 表(硬删后 Milvus 删失败/最终一致窗口残留)
  ghost_chunk:   doc 在但 chunk_id 不在 chunk 表(行级漂移)

治理闭环:consistency_check.py(对账发现)→ gc_vectors.py(执行清理)。
全量重建 rebuild_milvus.py 是灾备手段,日常 GC 用本脚本(增量、不重灌、不切换)。

用法:
  python scripts/gc_vectors.py             # dry-run(默认):只报告;有偏差退出 1
  python scripts/gc_vectors.py --apply     # 执行清理(带护栏),成功退出 0
  python scripts/gc_vectors.py --json      # 机器可读输出(cron 归档)

护栏(--apply):
  1. orphan 占 Milvus 总行数比例超过 --max-ratio(默认 0.5)时拒绝执行并提示
     走 rebuild_milvus.py 全量重建——大比例偏差疑似 collection 错位/重建事故,
     逐条删既慢又危险
  2. 只按精确 chunk_id 删,expected(active+current)行绝不动
"""
from __future__ import annotations

import argparse
import json
import sys
import time

sys.path.insert(0, __file__.rsplit("\\scripts", 1)[0] if "\\scripts\\" in __file__
                else __file__.rsplit("/scripts", 1)[0])

from app.config import get_settings          # noqa: E402
from app.store import MySQLMilvusStore      # noqa: E402

SCAN_PAGE = 16384      # Milvus query offset 分页上限
DELETE_BATCH = 100     # 每批删除的 chunk_id 数


def load_expected(store: MySQLMilvusStore):
    """MySQL 期望集:active 文档的 current_version chunk_id 集合。"""
    with store._mysql_cursor_ctx() as cur:
        cur.execute("""SELECT c.chunk_id, c.doc_id, c.version
            FROM chunk c JOIN doc d ON c.doc_id=d.doc_id
            WHERE d.status='active' AND c.version=d.current_version""")
        rows = cur.fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def load_doc_version(store: MySQLMilvusStore):
    """全部 active 文档的 current_version 映射(判定 stale 用)。"""
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT doc_id, current_version FROM doc WHERE status='active'")
        return dict(cur.fetchall())


def scan_milvus(store: MySQLMilvusStore):
    """全量扫描 Milvus 的 (chunk_id -> (doc_id, version))。"""
    actual = {}
    offset = 0
    while True:
        res = store.milvus.query(
            collection_name=store.collection, filter='chunk_id != ""',
            output_fields=["chunk_id", "doc_id", "version"],
            limit=SCAN_PAGE, offset=offset)
        if not res:
            break
        for e in res:
            actual[e["chunk_id"]] = (e.get("doc_id"), e.get("version"))
        if len(res) < SCAN_PAGE:
            break
        offset += SCAN_PAGE
    return actual


def _strong_client(store: MySQLMilvusStore):
    """强一致客户端(删除/复核专用;测试可 patch)。"""
    from pymilvus import MilvusClient
    return MilvusClient(uri=get_settings().milvus_uri,
                        consistency_level="Strong")


def scan_milvus_strong(store: MySQLMilvusStore):
    """强一致全量扫描(删除/清理后的复核专用,绕开 bounded 可见性抖动)。"""
    strong = _strong_client(store)
    actual = {}
    offset = 0
    while True:
        res = strong.query(
            collection_name=store.collection, filter='chunk_id != ""',
            output_fields=["chunk_id", "doc_id", "version"],
            limit=SCAN_PAGE, offset=offset)
        if not res:
            break
        for e in res:
            actual[e["chunk_id"]] = (e.get("doc_id"), e.get("version"))
        if len(res) < SCAN_PAGE:
            break
        offset += SCAN_PAGE
    return actual


def classify(expected, actual, doc_ver):
    """把 orphan 按 stub 类型归类,便于人工核对与统计。"""
    buckets = {"stale_version": [], "ghost_doc": [], "ghost_chunk": []}
    for cid in set(actual) - set(expected):
        doc_id, ver = actual[cid]
        if doc_id not in doc_ver:
            buckets["ghost_doc"].append(cid)        # 文档已硬删,向量残留
        elif ver != doc_ver[doc_id]:
            buckets["stale_version"].append(cid)    # 旧版本向量未 GC
        else:
            buckets["ghost_chunk"].append(cid)      # 版本对但 chunk 行没了
    return buckets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="执行清理(默认 dry-run)")
    ap.add_argument("--json", action="store_true", help="JSON 输出(cron 归档)")
    ap.add_argument("--max-ratio", type=float, default=0.5,
                    help="orphan 占比护栏,超过则拒绝 apply(默认 0.5)")
    args = ap.parse_args()

    s = get_settings()
    store = MySQLMilvusStore(s)

    expected = load_expected(store)
    doc_ver = load_doc_version(store)
    actual = scan_milvus(store)

    missing = sorted(set(expected) - set(actual))
    buckets = classify(expected, actual, doc_ver)
    orphans = sorted(sum(buckets.values(), []))
    report = {
        "mysql_active_chunks": len(expected),
        "milvus_chunks": len(actual),
        "missing_in_milvus": len(missing),
        "orphan_in_milvus": len(orphans),
        "orphan_stale_version": len(buckets["stale_version"]),
        "orphan_ghost_doc": len(buckets["ghost_doc"]),
        "orphan_ghost_chunk": len(buckets["ghost_chunk"]),
        "missing_sample": missing[:5],
        "orphan_sample": {k: v[:5] for k, v in buckets.items()},
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print("=== 向量 GC", ("(dry-run)" if not args.apply else "(apply)"), "===")
        print(f"  mysql_active_chunks: {len(expected)}")
        print(f"  milvus_chunks: {len(actual)}")
        print(f"  missing_in_milvus: {len(missing)}"
              + (f"  (缺失不归 GC 管,漏投递走 outbox 重投/rebuild: {missing[:3]})"
                 if missing else ""))
        print(f"  orphan_in_milvus: {len(orphans)}")
        for k, v in buckets.items():
            if v:
                print(f"    - {k}: {len(v)}  例如 {v[:3]}")

    if not orphans:
        if not args.json:
            print("  无 orphan,无需清理")
        return 0 if not missing else 1

    if not args.apply:
        return 1   # dry-run:有偏差,供 cron/人工感知

    # ---- 护栏 ----
    ratio = len(orphans) / max(len(actual), 1)
    if ratio > args.max_ratio:
        print(f"  ⚠ 拒绝执行:orphan 占比 {ratio:.0%} 超过护栏 {args.max_ratio:.0%};"
              f"疑似 collection 错位或重建事故,请走 rebuild_milvus.py 全量重建")
        return 2
    if missing:
        print(f"  ⚠ 存在 {len(missing)} 条缺失(漏投递),GC 不处理缺失;"
              f"请重投 outbox 或 rebuild_milvus.py")

    # ---- 按 chunk_id 分批精确删除(强一致客户端:删除可见性对复核负责) ----
    strong = _strong_client(store)
    total_del = 0
    for i in range(0, len(orphans), DELETE_BATCH):
        batch = orphans[i:i + DELETE_BATCH]
        expr = "chunk_id in [" + ",".join(json.dumps(c) for c in batch) + "]"
        strong.delete(collection_name=store.collection, filter=expr)
        total_del += len(batch)
        if not args.json:
            print(f"  已删除 {total_del}/{len(orphans)}")
    strong.flush(collection_name=store.collection)
    time.sleep(3)   # flush 落盘后给查询节点一个应用 delta log 的间隔

    # ---- 复核(强一致):orphan 清零且 expected 一条不少 ----
    # 注:默认 bounded 客户端在 delete 后存在"报成功→复查不可见→稍后又可见"
    # 的抖动窗口(实测 2cab35a0 复活),复核必须绕开它
    after = scan_milvus_strong(store)
    left_orphan = sorted(set(after) - set(expected))
    left_missing = sorted(set(expected) - set(after))
    if not args.json:
        print(f"  复核: milvus={len(after)}, 残留 orphan={len(left_orphan)}, "
              f"缺失={len(left_missing)} → "
              f"{'GC 完成' if not left_orphan else '仍有残留(最终一致,稍后复查)'}")
    return 0 if not left_orphan else 1


if __name__ == "__main__":
    raise SystemExit(main())
