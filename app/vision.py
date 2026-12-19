"""图片理解：文档内嵌图 → VLM 结构化描述(方案 3.7 P2 补齐,架构图不丢信息)。

设计(生产级双通道,对齐 RAGFlow/Dify 做法):
- 入库时一次性:图片 base64 → 网关视觉模型(glm 等)→ 结构化中文描述
- 描述作为普通 chunk 入库(可检索),原图落盘 data/images/(引用可回看)
- 模型看描述,人看原图;成本在入库侧,问答链路零变化

降级策略:网关不可用/超时 → 返回占位描述(原图仍保存),绝不阻塞入库;
backend=off → 完全跳过(与旧行为一致)。
"""
from __future__ import annotations

import base64
import json
import logging
import urllib.request

from app.config import get_settings

log = logging.getLogger("rag")

DESCRIBE_PROMPT = (
    "这是企业内部文档里的一张图。请用中文输出结构化描述,供知识库检索使用:\n"
    "1. 若是架构图/流程图/拓扑图:列出组成模块、模块间连接关系、数据流向(用箭头表示);\n"
    "2. 若是表格截图/数据图:概述维度与关键数字;\n"
    "3. 若是照片/其他:一句话概述。\n"
    "直接输出描述正文,不要客套话,300 字以内。"
)


def describe_image(image_bytes: bytes, fmt: str = "png") -> str:
    """调网关视觉模型生成描述;失败返回占位文本(不抛异常,不阻塞入库)。"""
    s = get_settings()
    if s.image_backend != "vlm-api" or not s.platform_base_url:
        return "[图片:描述功能未启用]"
    b64 = base64.b64encode(image_bytes).decode()
    body = {
        "model": s.image_vlm_model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url",
             "image_url": {"url": f"data:image/{fmt};base64,{b64}"}},
            {"type": "text", "text": DESCRIBE_PROMPT},
        ]}],
        "max_tokens": 500,
        "temperature": 0.2,
    }
    url = s.platform_base_url.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(url, method="POST")
    req.add_header("Authorization", "Bearer " + s.platform_api_key)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, json.dumps(body).encode(), timeout=90) as r:
            d = json.loads(r.read())
        text = (d["choices"][0]["message"]["content"] or "").strip()
        if not text:
            raise ValueError("空描述")
        log.info("image_described", extra={"model": s.image_vlm_model,
                                           "desc_len": len(text)})
        return text
    except Exception as e:
        log.warning("image_describe_failed_placeholder", extra={"reason": str(e)[:160]})
        return "[图片:描述生成失败(网关/模型暂不可用),原图已保存,可重新入库补描述]"
