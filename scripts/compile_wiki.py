"""知识编译触发器：对单文档 / 全部文档执行 Wiki 编译。

用法：
    python scripts/compile_wiki.py --doc <doc_id>     # 编译指定文档
    python scripts/compile_wiki.py --all              # 编译全部当前版本
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.compiler import compile_wiki   # noqa: E402
from app.store import get_store         # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", default="", help="指定 doc_id")
    ap.add_argument("--all", action="store_true", help="编译全部当前版本文档")
    args = ap.parse_args()
    store = get_store()

    docs = store.list_docs()
    if not docs:
        print("库中无文档"); return 0
    if args.doc:
        docs = [d for d in docs if d["doc_id"] == args.doc]
        if not docs:
            print(f"doc {args.doc} 不存在"); return 1
    elif not args.all:
        print("文档列表（用 --doc <id> 或 --all）：")
        for d in docs:
            print(f"  {d['doc_id']}  v{d['current_version']}  {d['title']}")
        return 0

    for d in docs:
        r = compile_wiki(d["doc_id"])
        print(f"[wiki] {r['doc_id']} v{r['version']} → {r['wiki_len']} 字符，"
              f"结构统计 {r['stats']}，chunk {r['wiki_chunk_id'][:12]}")
    print("编译产物已入库；检索『章节结构/关键数值』类问题可命中导览 chunk")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
