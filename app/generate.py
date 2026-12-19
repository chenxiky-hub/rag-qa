"""生成层：平台网关 client（OpenAI 兼容）+ prompt 组装 + 引用快照。

复用企业 AI 平台网关（不自建 LiteLLM）：
- base_url 指向平台端点，model 用平台注册 ID
- trace_id/session_id 作 metadata 透传 → 平台账本与 RAG trace 可对齐（成本归因 + L5 归因）
Embedding/Rerank 不走网关，本地常驻。
"""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import get_settings
from app.governance import calc_cost
from app.schemas import Citation, ChunkHit, CostInfo


@dataclass
class GenResult:
    text: str
    prompt_tokens: int
    completion_tokens: int


class BaseGateway(ABC):
    @abstractmethod
    def generate(self, messages: list[dict], trace_id: str, model: str) -> GenResult:
        ...


class MockGateway(BaseGateway):
    """假生成：仅用于无平台 Key 时跑通链路，明确标注来源。"""
    def generate(self, messages, trace_id, model="mock"):
        context = messages[-1]["content"] if messages else ""
        answer = (
            "【Mock 回答·仅验证链路，无语义】根据检索到的资料，问题相关内容如下：\n"
            + context[:400]
            + "\n（接入企业 AI 平台网关后将生成真实答案）"
        )
        return GenResult(answer, len(context) // 2, 80)


class PlatformGateway(BaseGateway):
    """企业 AI 平台网关，OpenAI 兼容协议（用标准 SDK，不自建网关）。"""
    def generate(self, messages, trace_id, model):
        from openai import OpenAI
        s = get_settings()
        client = OpenAI(
            base_url=s.platform_base_url, api_key=s.platform_api_key,
            timeout=s.platform_timeout,
        )
        extra = {}
        if s.platform_pass_metadata:
            extra["extra_body"] = {
                "metadata": {"trace_id": trace_id, "source": "rag_qa"}
            }
        resp = client.chat.completions.create(
            model=model, messages=messages, temperature=0.2, **extra)
        return GenResult(
            resp.choices[0].message.content or "",
            resp.usage.prompt_tokens if resp.usage else 0,
            resp.usage.completion_tokens if resp.usage else 0,
        )


_gateway: BaseGateway | None = None


def get_gateway() -> BaseGateway:
    global _gateway
    if _gateway is None:
        s = get_settings()
        _gateway = PlatformGateway() if s.llm_backend == "platform" else MockGateway()
    return _gateway


SYSTEM_PROMPT = """你是企业内部知识助手。回答规则：
1. 资料中有相关内容：只用资料中的信息回答，句末标注 [1] [2] 等引用编号，不要编造。
2. 资料为空或与问题无关时：
   - 问候、寒暄、身份类问题（如"你好""你是谁""你能做什么"）：友好简短地回应——
     自我介绍为企业内部知识助手，负责回答公司制度、文档资料相关的问题，引导用户提问知识库内容。
   - 知识类问题：如实回答"资料中未找到相关内容"，不要编造。
3. 回答简洁、结构化。"""


def estimate_tokens(text: str) -> int:
    """粗估 token 数:中文按 1 字/1.5 tok、ASCII 按 4 字符/1 tok(预算用,不需精确)。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 1.5 + other / 4) + 2


def estimate_tokens(text: str) -> int:
    """粗估 token 数:中文按 1 字/1.5 tok、ASCII 按 4 字符/1 tok(预算用,不需精确)。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 1.5 + other / 4) + 2


def build_prompt(query: str, hits: list[ChunkHit]) -> list[dict]:
    lines = []
    for i, h in enumerate(hits, 1):
        src = f"{h.source_doc} p{h.page}" if h.page else h.source_doc
        lines.append(f"[{i}] 来源：{src}\n{h.text}")
    context = "\n\n".join(lines)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content":
            f"资料：\n{context}\n\n问题：{query}\n\n请依据资料回答并标注引用编号。"},
    ]


def generate_answer(query: str, hits: list[ChunkHit], trace_id: str) -> tuple[str, list[Citation], CostInfo]:
    s = get_settings()
    messages = build_prompt(query, hits)
    result = get_gateway().generate(messages, trace_id, s.platform_model)
    # 引用快照：存命中时的原文，原文后续变更也不影响历史回答复现（方案 4.5 第 7 条）
    citations = [
        Citation(
            marker=f"[{i}]", chunk_id=h.chunk_id, doc_id=h.doc_id,
            source_doc=h.source_doc, page=h.page, section=h.section, text=h.text,
            image_id=getattr(h, "image_id", "") or "",
        )
        for i, h in enumerate(hits, 1)
    ]
    model = s.platform_model if s.llm_backend == "platform" else "mock"
    cost = calc_cost(model, result.prompt_tokens, result.completion_tokens)
    return result.text, citations, cost
