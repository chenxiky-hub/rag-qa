# -*- coding: utf-8 -*-
"""检索干净度验证:确认指定污染源已从检索结果中消失,且正常命中不受影响。

用法(需后端已启动,默认 http://127.0.0.1:8000):
  python scripts/verify_search_clean.py                 # 默认口径(787 扫描件文档)
  python scripts/verify_search_clean.py --base http://127.0.0.1:8001
  python scripts/verify_search_clean.py --doc <doc_id> --pattern "[图片内容描述|<doc_id>-"

背景:2026-12-20 清理扫描件 PDF(78720497b65ef97d)后用它做检索层复验。
判定口径:命中里不得出现 --doc 来源的任何 chunk(image_id/chunk_id/正文前缀
三种形态都算);且每组查询必须有真实命中(零命中=空过,防假阳性)。
其他文档的合法图片描述 chunk 不在此列(P2 图片双通道设计内行为)。

退出码: 0=PASS(有命中且无污染) / 1=FAIL。
"""
import argparse
import json
import os
import sys
import urllib.request

DEFAULT_QUERIES = ["存储选型 Milvus 对比", "可观测性方案选型", "实施路线", "RAG 架构"]


def api(base, path, body=None, token=None):
    req = urllib.request.Request(base + path,
                                 method="POST" if body is not None else "GET")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data, timeout=120) as r:
        return json.loads(r.read())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--doc", default="78720497b65ef97d",
                    help="污染源文档 id(判定该 doc 来源的命中为垃圾)")
    ap.add_argument("--pattern", default=None,
                    help="正文污染前缀(默认按 doc id 自动构造)")
    ap.add_argument("--user", default="verify_clean")
    args = ap.parse_args()
    pattern = args.pattern or f"[图片内容描述|{args.doc}-"

    os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
    tok = api(args.base, "/auth/dev/login",
              {"user_id": args.user, "dept": ["dept_tech"]})["access_token"]

    bad = empty = total = 0
    for q in DEFAULT_QUERIES:
        r = api(args.base, "/search", {"query": q, "top_k": 5}, tok)
        hits = r.get("chunks", [])
        total += len(hits)
        img_hits = [h for h in hits if h.get("image_id")]

        def polluted(h):
            return (args.doc in (h.get("image_id") or "")
                    or args.doc in (h.get("chunk_id") or "")
                    or pattern in (h.get("text") or ""))

        gone = all(not polluted(h) for h in hits)
        print(f"[{q}] 命中 {len(hits)} 条, 图片chunk {len(img_hits)} 条, "
              f"{'PASS 已无污染' if gone else 'FAIL 仍有污染源chunk'}")
        for h in hits[:3]:
            tag = " [IMG]" if h.get("image_id") else ""
            print(f"    score={h.get('score')} p{h.get('page')} "
                  f"{h.get('text', '')[:40]}{tag}")
        if not gone:
            bad += 1
        if not hits:
            empty += 1

    print(f"\n总命中: {total}")
    verdict = "PASS" if bad == 0 and empty == 0 else (
        f"FAIL ({bad} 组仍命中污染源, {empty} 组零命中)")
    print("结论:", verdict)
    return 0 if (bad == 0 and empty == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
