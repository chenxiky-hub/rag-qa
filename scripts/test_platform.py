"""中台网关联调自测：Key 配好后一键验证整条链路。

依次检查：
1. Key 有效（/v1/models 认证通过）
2. 列出可用模型（帮你确认 PLATFORM_MODEL 该填什么）
3. 真实 chat 调用（含 trace_id metadata 透传）
4. RAG 侧 PlatformGateway 端到端（引用快照 + 成本计量）

用法：
    python scripts/test_platform.py            # 检查 + 列模型 + 试调用
    python scripts/test_platform.py --model deepseek-chat
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.config import get_settings   # noqa: E402


def _req(url: str, payload: dict | None = None, key: str = "", timeout: float = 30):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="", help="指定测试模型（默认用 .env 的 PLATFORM_MODEL）")
    args = ap.parse_args()
    s = get_settings()
    base = s.platform_base_url.rstrip("/")
    key = s.platform_api_key
    model = args.model or s.platform_model

    print(f"网关地址：{base}")
    if not key or "REPLACE" in key:
        print("❌ PLATFORM_API_KEY 未配置。到 http://127.0.0.1:9000/ 登录 → 密钥页创建 Key，"
              "填入 .env 的 PLATFORM_API_KEY 后重跑本脚本。")
        return 1

    # 1. Key 有效性
    try:
        models = _req(f"{base}/models", key=key)
        items = models.get("data", models) if isinstance(models, dict) else models
        ids = [m.get("id", m) if isinstance(m, dict) else m for m in items][:20]
        print(f"✅ Key 有效，可用模型 {len(ids)} 个：")
        for i in ids:
            print(f"   - {i}")
    except Exception as e:
        print(f"❌ Key 校验失败：{e}")
        return 1

    # 2. 真实 chat 调用（带 trace_id metadata）
    print(f"\n试调用模型 {model}（含 trace_id metadata 透传）……")
    try:
        resp = _req(f"{base}/chat/completions", {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是联调探针，只回复：PONG"},
                {"role": "user", "content": "ping"},
            ],
            "temperature": 0,
            "metadata": {"trace_id": "tr-probe-001", "source": "rag_qa"},
        }, key=key, timeout=60)
        content = resp["choices"][0]["message"]["content"]
        usage = resp.get("usage", {})
        print(f"✅ 调用成功：{content[:60]}")
        print(f"   tokens：prompt={usage.get('prompt_tokens')} "
              f"completion={usage.get('completion_tokens')}")
        if model not in ids:
            print(f"⚠ 模型 {model} 不在列表中，请从上面选一个改 .env 的 PLATFORM_MODEL")
    except Exception as e:
        print(f"❌ 调用失败：{e}")
        print("   可能原因：模型名不对（从上面列表选）/ 该模型未订阅 / 额度不足")
        return 1

    # 3. RAG 侧端到端（真实 PlatformGateway）
    print("\nRAG 侧 PlatformGateway 端到端……")
    try:
        from app.schemas import ChunkHit
        from app.generate import generate_answer
        hits = [ChunkHit(chunk_id="probe", doc_id="probe", text="住宿标准每天上限 500 元。",
                         score=0.9, page=1, section="一、住宿标准", source_doc="员工手册")]
        answer, citations, cost = generate_answer("住宿标准上限", hits, "tr-probe-002")
        print(f"✅ 端到端成功，回答前 80 字：\n   {answer[:80]}")
        print(f"   引用 {len(citations)} 条 | 成本 {cost.total_tokens} tokens "
              f"≈ ¥{cost.estimated_cost_cny}（model={cost.model}）")
        print("\n=== 全部通过：.env 无需再改，重启后端即为中台生成模式 ===")
        return 0
    except Exception as e:
        print(f"❌ RAG 端到端失败：{type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
