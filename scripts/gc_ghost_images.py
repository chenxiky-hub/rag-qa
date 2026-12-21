# -*- coding: utf-8 -*-
"""按文本模式清理指定文档的"幽灵"向量——gc_vectors.py 的补充手段。

gc_vectors.py 按 chunk_id 对账,能收走"MySQL 无对应行"的 orphan;但有一类
它看不见:同一批文本的另一组向量(chunk_id 不同、MySQL 里"有"行——比如
扫描件文档保留的占位 chunk),内容却是图片描述污染。这类残留只能在 Milvus
侧按文本模式匹配找出(2026-12-20 清理 787 文档时实测存在 20 条)。

本脚本直查 Milvus:在指定 doc 的向量里按正文模式匹配,精确删除匹配行并
强一致复核(绕开 bounded 一致性的删除抖动)。MySQL 不动。

用法:
  python scripts/gc_ghost_images.py --doc <doc_id>            # dry-run:只报告
  python scripts/gc_ghost_images.py --doc <doc_id> --apply    # 执行删除
选项:
  --pattern 图片内容描述      待清理的正文模式(默认图片描述前缀)
  --keep-prefix "[第"         保留前缀(如扫描件占位 chunk "[第N页无文本层...")

退出码: 0=无需清理或清理成功复核干净 / 1=仍有残留(抖动或失败)。
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
os.environ.setdefault("STORAGE_BACKEND", "mysql_milvus")

from pymilvus import MilvusClient          # noqa: E402
from app.config import get_settings        # noqa: E402
from app.store import get_store            # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True, help="目标文档 doc_id")
    ap.add_argument("--apply", action="store_true", help="执行删除(默认 dry-run)")
    ap.add_argument("--pattern", default="图片内容描述")
    ap.add_argument("--keep-prefix", default="[第",
                    help="正文以此开头的向量保留(扫描件占位 chunk)")
    args = ap.parse_args()

    s = get_settings()
    store = get_store()
    strong = MilvusClient(uri=s.milvus_uri, consistency_level="Strong")

    def probe():
        return store.milvus.query(
            collection_name=store.collection,
            filter=f'doc_id == "{args.doc}"',
            output_fields=["chunk_id", "image_id", "text"],
            limit=1000)

    def ghosts_in(rows):
        return [r for r in rows
                if args.pattern in (r.get("text") or "")
                and not (r.get("text") or "").startswith(args.keep_prefix)]

    before = probe()
    ghosts = ghosts_in(before)
    print(f"doc={args.doc} 向量 {len(before)} 行, 幽灵模式匹配 {len(ghosts)} 行"
          f"{' (dry-run)' if not args.apply else ''}")
    for r in ghosts[:10]:
        print(f"  {r['chunk_id']}  {(r.get('text') or '')[:48]}")
    if not ghosts:
        print("无需清理")
        return 0
    if not args.apply:
        print("dry-run 结束;确认后加 --apply 执行")
        return 0

    expr = ("chunk_id in ["
            + ",".join(json.dumps(r["chunk_id"]) for r in ghosts) + "]")
    n = strong.delete(collection_name=store.collection, filter=expr)
    strong.flush(collection_name=store.collection)
    time.sleep(3)
    print(f"delete 返回: {n};强一致复核...")

    after = ghosts_in(probe())
    print(f"删除后残留幽灵: {len(after)} → {'清理完成' if not after else '仍有残留'}")
    return 0 if not after else 1


if __name__ == "__main__":
    raise SystemExit(main())
