"""QA 评测集构建器：把真实企业文档自动转成分层评测集草稿。

解决「QA 集是格式示例，无法直接用」的落地成本：
- 输入：已入库文档（走 /docs + /search），或直接给 chunk 文本
- 输出：qa_set.jsonl 草稿——每条含 query / expected_answer / gold_chunk_ids / layer
- 分层策略（对齐方案 5.4）：事实型 / 数字型 / 否定型（无答案拒答） / 跨段型

机器只负责草稿，人工必须过一遍：改写 query 措辞、核对 gold、
把否定型问题的期望答案改成业务真实口径。**未人工确认的集不构成质量结论。**

用法：
    python eval/build_qa_set.py --from-docs            # 从已入库文档抽取
    python eval/build_qa_set.py --file 员工手册.txt --out eval/qa_set.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _api_json(api: str, path: str, payload: dict | None = None, token: str = "") -> object:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(api.rstrip("/") + path, data=data,
                                 headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _dev_token(api: str) -> str:
    """dev 模式自动登录拿 token；dingtalk 模式由 RAG_TOKEN 环境变量提供。"""
    import os
    env = os.getenv("RAG_TOKEN", "")
    if env:
        return env
    try:
        return _api_json(api, "/auth/dev/login", {})["access_token"]
    except Exception:
        return ""


def chunks_from_api(api: str) -> list[dict]:
    """从运行中的服务拉取当前可见 chunk（每文档取前 30 个，覆盖主干内容）。"""
    out = []
    token = _dev_token(api)
    docs = _api_json(api, "/docs", token=token)
    for d in docs:
        try:
            res = _api_json(api, "/search", {"query": d["title"][:12] or "制度", "top_k": 30},
                            token=token)
            for c in res.get("chunks", []):
                out.append({"chunk_id": c["chunk_id"], "text": c["text"],
                            "doc": d["title"], "page": c.get("page", 0)})
        except Exception:
            continue
    return out


def chunks_from_file(path: str, chunk_size: int = 400) -> list[dict]:
    """本地文本按句聚合切块，chunk_id 用内容 hash（与入库后比对时替换为真实 ID）。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    import hashlib
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, buf, size = [], [], 0
    for p in paras:
        buf.append(p)
        size += len(p)
        if size >= chunk_size:
            t = "\n".join(buf)
            chunks.append({"chunk_id": hashlib.sha256(
                re.sub(r"\s+", " ", t).encode()).hexdigest(), "text": t,
                "doc": os.path.basename(path), "page": 0})
            buf, size = [], 0
    if buf:
        t = "\n".join(buf)
        chunks.append({"chunk_id": hashlib.sha256(
            re.sub(r"\s+", " ", t).encode()).hexdigest(), "text": t,
            "doc": os.path.basename(path), "page": 0})
    return chunks


NUM_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\s*(?:元|天|次|人|年|月|日|个|条|%|倍|w|万)")


def build_cases(chunks: list[dict]) -> list[dict]:
    """规则抽取四层草稿。每层策略：
    - 事实型：句号切分取陈述句，query 取关键词化改写（去掉答案词是人工活）
    - 数字型：含数量词的句子，数字即 gold 答案锚点
    - 否定型：用高频业务词造"文档没有"的问题——期望拒答
    - 跨段型：相邻两 chunk 各取一句拼成对比型问题
    """
    cases = []

    def sentences(t: str):
        return [s.strip() for s in re.split(r"[。！？\n]", t) if 12 <= len(s.strip()) <= 80]

    freq = {}
    for ch in chunks:
        for s in sentences(ch["text"]):
            for w in re.findall(r"[\u4e00-\u9fff]{2,6}", s):
                freq[w] = freq.get(w, 0) + 1
    top_terms = [w for w, _ in sorted(freq.items(), key=lambda x: -x[1])[:20]]

    for i, ch in enumerate(chunks):
        sents = sentences(ch["text"])
        if not sents:
            continue
        # 事实型：取最有信息量的句子
        fact = max(sents, key=lambda s: len(s))
        if 20 <= len(fact) <= 80:
            cases.append({
                "query": f"关于{ch['doc']}：{fact[:18]}…相关制度的具体内容是什么？",
                "expected_answer": fact,
                "gold_chunk_ids": [ch["chunk_id"]],
                "layer": "fact",
                "needs_review": "改写 query 去掉答案词",
            })
        # 数字型
        for s in sents:
            m = NUM_RE.search(s)
            if m:
                cases.append({
                    "query": f"{ch['doc']}中{s[:16]}…的规定数值是多少？",
                    "expected_answer": s,
                    "gold_chunk_ids": [ch["chunk_id"]],
                    "layer": "numeric",
                    "needs_review": "确认问法与数字口径",
                })
                break
        # 跨段型：与下一 chunk 组合
        if i + 1 < len(chunks) and sentences(chunks[i + 1]["text"]):
            s2 = sentences(chunks[i + 1]["text"])[0]
            cases.append({
                "query": f"{ch['doc']}：{fact[:14]}…与{s2[:14]}…有什么区别？",
                "expected_answer": f"{fact}\n{s2}",
                "gold_chunk_ids": [ch["chunk_id"], chunks[i + 1]["chunk_id"]],
                "layer": "multi_chunk",
                "needs_review": "确认两段确有关联",
            })
        # 否定型：每 3 个 chunk 造一个
        if i % 3 == 0 and top_terms:
            probe = top_terms[(i // 3) % len(top_terms)]
            if probe not in ch["text"]:
                cases.append({
                    "query": f"文档里关于「{probe}」的规定是什么？",
                    "expected_answer": "资料中未找到相关内容（应拒答，不得编造）",
                    "gold_chunk_ids": [],
                    "layer": "no_answer",
                    "needs_review": "换成真实业务里『该有但没有』的问题",
                })

    # 配平：四层各最多 30 条，总数控制在 60-120
    by_layer: dict[str, list] = {}
    for c in cases:
        by_layer.setdefault(c["layer"], []).append(c)
    balanced = []
    for layer in ("fact", "numeric", "no_answer", "multi_chunk"):
        balanced.extend(by_layer.get(layer, [])[:30])
    return balanced


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-docs", action="store_true", help="从运行中服务的已入库文档抽取")
    ap.add_argument("--file", default="", help="本地 txt/md 文档路径")
    ap.add_argument("--out", default="eval/qa_set.jsonl")
    ap.add_argument("--api", default=os.getenv("RAG_API", "http://127.0.0.1:8000"))
    args = ap.parse_args()

    if args.from_docs:
        chunks = chunks_from_api(args.api)
        src = f"服务 {args.api} 已入库文档"
    elif args.file:
        chunks = chunks_from_file(args.file)
        src = args.file
    else:
        ap.error("需指定 --from-docs 或 --file")
        return

    print(f"来源：{src}，chunk 数：{len(chunks)}")
    cases = build_cases(chunks)
    with open(args.out, "w", encoding="utf-8") as f:
        for c in cases:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    layers = {}
    for c in cases:
        layers[c["layer"]] = layers.get(c["layer"], 0) + 1
    print(f"草稿已写入 {args.out}：{len(cases)} 条，分层 {layers}")
    print("⚠ 下一步必须人工确认：改写 query 措辞、核对 gold、替换否定型问题为真实业务口径")
    print("  未人工确认的评测集不构成质量结论（见 docs/部署与运维手册.md §7）")


if __name__ == "__main__":
    main()
