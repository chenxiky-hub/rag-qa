"""Pydantic 数据模型：API 契约 + 领域对象。"""
from __future__ import annotations
from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, Field


# ---------- 鉴权 ----------
class UserContext(BaseModel):
    """从 JWT 解析出的用户身份，dept 支持多部门（P1 修正后的数组模型）。

    scope 区分两类令牌（P0 安全修复，方案 3.12 on-behalf-of）：
    - user：员工身份，dept/acl 是登录时钉钉核实过的，检索按它过滤
    - service：中台服务身份，仅限 /search；终端用户权限在 act_as_dept/act_as_acl，
      由企业中台用服务密钥签发，Agent 不得自填
    """
    user_id: str
    dept: list[str] = Field(default_factory=list)
    acl: list[str] = Field(default_factory=list)
    role: str = "user"
    scope: str = "user"                              # user | service
    act_as_dept: list[str] = Field(default_factory=list)   # 仅 service 令牌携带
    act_as_acl: list[str] = Field(default_factory=list)    # 仅 service 令牌携带

    @property
    def is_service(self) -> bool:
        return self.scope == "service"


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserContext


class DevLoginRequest(BaseModel):
    user_id: Optional[str] = None
    dept: Optional[list[str]] = None


class DingTalkLoginRequest(BaseModel):
    code: str                       # 端内免登 code 或端外 OAuth2 code
    source: str = "in_app"          # in_app | browser


# ---------- 入库 ----------
class IngestResponse(BaseModel):
    doc_id: str
    version: int
    chunk_count: int
    status: str
    message: str = ""


class DocInfo(BaseModel):
    doc_id: str
    current_version: int
    status: str
    title: str
    dept: list[str] = Field(default_factory=list)


# ---------- 检索 ----------
class ChunkHit(BaseModel):
    chunk_id: str
    doc_id: str
    text: str
    score: float
    page: int = 0
    section: str = ""
    source_doc: str = ""
    image_id: str = ""               # 非空=图片描述 chunk,可回看原图


class SearchRequest(BaseModel):
    """给中台 Agent 调用的知识工具入参（P3 封装 MCP 用）。

    P0 安全修复：dept/acl 不再从请求体采信——权限一律以调用方令牌为准
    （员工 JWT 用其登录身份；中台用 service JWT 的 act_as_* on-behalf-of 声明）。
    请求体里的 dept/acl 仅在 ALLOW_SEARCH_DEPT_PASSTHROUGH=true 时兼容采信，
    默认拒绝，防止越权声明部门。
    """
    query: str
    top_k: int = 10
    dept: Optional[list[str]] = None                 # 已废弃入参，默认忽略并 403
    acl: Optional[list[str]] = None                  # 同上
    trace_id: Optional[str] = None


class SearchResponse(BaseModel):
    chunks: list[ChunkHit]
    trace_id: str


# ---------- 问答 ----------
class ChatRequest(BaseModel):
    query: str
    session_id: Optional[str] = None
    trace_id: Optional[str] = None   # 与平台/Agent 共用，保证归因链不断


class Citation(BaseModel):
    marker: str                      # [1] [2]
    chunk_id: str
    doc_id: str
    source_doc: str
    page: int
    section: str
    text: str                        # 引用快照：存命中时的原文
    image_id: str = ""               # 非空=图片描述引用,前端可展开原图


class CostInfo(BaseModel):
    """单次问答成本，可与平台网关账本对账。"""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_cny: float = 0.0
    model: str = ""


class ChatResponse(BaseModel):
    answer: str
    citations: list[Citation] = Field(default_factory=list)
    trace_id: str
    cost: CostInfo = Field(default_factory=CostInfo)
    latency_ms: dict[str, float] = Field(default_factory=dict)


# ---------- trace 回放 ----------
class TraceRecord(BaseModel):
    trace_id: str
    user_id: str
    dept: list[str]
    query: str
    ts: datetime
    stages: dict[str, Any] = Field(default_factory=dict)
    answer: str = ""
    feedback: Optional[str] = None
    comment: str = ""   # 点踩/点赞附言（纠错文本），反馈闭环回读用
    latency_breakdown: dict[str, float] = Field(default_factory=dict)
    cost: dict[str, Any] = Field(default_factory=dict)
