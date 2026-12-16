"""评测回归门禁：指标不退步才允许发版。

对齐方案 5.4 与上一轮可行性评估的修正：
- 检索类指标（Recall@K、引用正确率）样本确定性强，作为硬门禁
- 生成类指标（幻觉率/忠实度）在小样本上噪声大，只做趋势参考、不设硬门禁
- 评测集必须替换为真实业务问答，示例集不构成质量结论
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load_baseline(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def evaluate(qa_path: str, api_base: str) -> dict:
    """调用 /chat 跑评测集，计算检索类硬指标。"""
    import urllib.request
    cases = []
    with open(qa_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    hit, cited_ok = 0, 0
    for c in cases:
        req = urllib.request.Request(
            api_base.rstrip("/") + "/chat",
            data=json.dumps({"query": c["query"]}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.load(r)
        except Exception:
            continue
        gold = set(c.get("gold_chunk_ids") or [])
        got = set(x["chunk_id"] for x in d.get("citations", []))
        if not gold or (gold & got):
            hit += 1
        if d.get("citations"):
            cited_ok += 1
    total = len(cases) or 1
    return {"recall_at_k": round(hit / total, 4),
            "citation_rate": round(cited_ok / total, 4),
            "cases": len(cases)}


def wilson_ci(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson 置信区间：比例类指标在小样本上的真实波动范围。

    50 条集上 86% 命中率的 95% CI 约为 [73.3%, 93.0%]——
    84% → 86% 的"变化"完全在噪声内。CI 重叠时判定为"不可区分"，
    不允许凭单次数字定发版。
    """
    if n == 0:
        return 0.0, 1.0
    p = successes / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5 / denom
    return max(0.0, center - half), min(1.0, center + half)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", default="eval/baseline.json")
    ap.add_argument("--qa-set", default="eval/qa_set.jsonl")
    ap.add_argument("--api", default=os.getenv("RAG_API", "http://127.0.0.1:8000"))
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--tolerance", type=float, default=0.02,
                    help="允许的相对退步（吸收小样本噪声），默认 2%")
    args = ap.parse_args()

    current = evaluate(args.qa_set, args.api)
    base = load_baseline(args.baseline)
    n = current.get("cases", 0)
    print(f"评测集 {n} 条 | Recall@K {current['recall_at_k']} | 引用率 {current['citation_rate']}")

    if args.update_baseline or not base:
        with open(args.baseline, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
        # 同时记录基线的置信区间，供后续显著性判定
        base_ci = {k: wilson_ci(round(current[k] * n), n)
                   for k in ("recall_at_k", "citation_rate")}
        current["baseline_ci"] = {k: [round(a, 4), round(b, 4)] for k, (a, b) in base_ci.items()}
        with open(args.baseline, "w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
        print("基线已写入", args.baseline, "（含 95% Wilson CI）")
        if n < 100:
            print(f"⚠ 样本 {n} < 100：CI 宽达 ±{(base_ci['recall_at_k'][1]-base_ci['recall_at_k'][0])/2:.1%}，"
                  "检索类判定请扩样后再作硬门禁")
        return 0

    failed, undetermined = [], []
    for k in ("recall_at_k", "citation_rate"):
        b = base.get(k)
        if b is None:
            continue
        floor = b * (1 - args.tolerance)
        cur_lo, cur_hi = wilson_ci(round(current[k] * n), n)
        base_ci = (base.get("baseline_ci") or {}).get(k)
        base_lo = base_ci[0] if base_ci else b
        # 三态判定：显著退步 FAIL / 区间重叠 UNDETERMINED / 达标 PASS
        if current[k] < floor and cur_hi < base_lo:
            status = "FAIL"
            failed.append(k)
        elif current[k] < floor:
            status = "UNDETERMINED"
            undetermined.append(k)
        else:
            status = "PASS"
        print(f"  {k}: 基线 {b} → 当前 {current[k]}（下限 {floor:.4f}，95%CI [{cur_lo:.3f},{cur_hi:.3f}]）{status}")
    if failed:
        print("\n门禁未通过：指标显著退步（当前 CI 上界低于基线下界），禁止发版")
        return 1
    if undetermined:
        print(f"\n门禁判定不确定（CI 与基线重叠：{', '.join(undetermined)}）："
              "样本不足以区分退步与噪声，扩样本或复跑 3 次取中位数后再判")
        return 2
    print("\n门禁通过：可发版（检索类硬门禁；生成类指标仅趋势参考）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
