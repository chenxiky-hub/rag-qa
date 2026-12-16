"""P0 基线评测：跑 QA 集，算命中率 / 引用正确率 / 拒答率。

这是"可评测性"的最小可执行版（方案第 5 章）。P0 用关键词命中近似，
P2 接 ragas 做语义级忠实度/相关度。指标只有基线，不设门禁——
门禁要等 QA 集扩到 50–100 条、指标稳定后再开，避免小样本噪声卡发版。

用法：
    python eval/baseline.py --url http://localhost:8000
"""
from __future__ import annotations
import argparse
import json
from pathlib import Path

import httpx


def evaluate(url: str, qa_path: str) -> dict:
    qa = [json.loads(l) for l in Path(qa_path).read_text(encoding="utf-8").splitlines() if l.strip()]
    results = []
    with httpx.Client(base_url=url, timeout=60) as cli:
        token = cli.post("/auth/dev/login", json={}).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        for case in qa:
            resp = cli.post("/chat", json={"query": case["question"]}, headers=headers)
            data = resp.json()
            answer = data.get("answer", "")
            citations = data.get("citations", [])
            # 命中：任一 gold 关键词出现在回答或引用原文里
            haystack = answer + " ".join(c.get("text", "") for c in citations)
            hit = all(k in haystack for k in case.get("gold_keywords", [])) if case.get("gold_keywords") else None
            refused = "未找到" in answer or "没有相关" in answer or not citations
            if case.get("should_refuse"):
                score = 1 if refused else 0
            else:
                score = 1 if (hit is not False and not refused) else 0
            results.append({"id": case["id"], "type": case["type"], "score": score,
                            "trace_id": data.get("trace_id"), "hit": hit, "refused": refused})

    total = len(results)
    by_type: dict[str, dict] = {}
    for r in results:
        d = by_type.setdefault(r["type"], {"n": 0, "ok": 0})
        d["n"] += 1; d["ok"] += r["score"]
    return {
        "total": total,
        "overall_accuracy": round(sum(r["score"] for r in results) / total, 3) if total else 0,
        "by_type": {k: {"n": v["n"], "accuracy": round(v["ok"] / v["n"], 3)}
                    for k, v in by_type.items()},
        "note": "P0 关键词近似基线；hash 向量+mock 生成仅供链路验证，数值不代表真实质量。",
        "results": results,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--qa", default=str(Path(__file__).with_name("qa_set.jsonl")))
    ap.add_argument("--out", default=str(Path(__file__).with_name("baseline_result.json")))
    args = ap.parse_args()
    report = evaluate(args.url, args.qa)
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, ensure_ascii=False, indent=2))
    print(f"\n详细结果: {args.out}")
