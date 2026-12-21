"""鉴权：JWT 签发/验签（user/service 双令牌）+ dev 假用户。

边界：本模块只管令牌，无任何外部 IO——钉钉接口（token 缓存/code 换身份/
组织同步）在 app/identity.py，档案持久化在 app/identity_store.py，
端点编排（钉钉登录/组织同步/用户管理）在 app/api/routes.py。

钉钉登录链路（已核对开放平台文档）：
- 端内免登：前端 dd.requestAuthCode() 拿 code → 后端 /auth/dingtalk/login
- 端外扫码：/auth/dingtalk/url 生成授权页 → 钉钉回跳带 code → 同上
"""

from __future__ import annotations
import time
import uuid
from datetime import datetime, timedelta

import jwt

from app.config import get_settings
from app.schemas import UserContext


def sign_jwt(user: UserContext, scope: str = "user") -> str:
    s = get_settings()
    now = datetime.utcnow()
    payload = {
        "sub": user.user_id,
        "dept": user.dept,
        "acl": user.acl,
        "role": user.role,
        "scope": scope,
        "iat": now,
        "exp": now + timedelta(hours=s.jwt_expire_hours),
        "jti": uuid.uuid4().hex[:12],
    }
    if scope == "service":
        # 中台服务令牌：终端用户权限走 act_as_*（on-behalf-of，方案 3.12）。
        # dept/acl 留空——服务本身不属于任何部门，不携带自有数据权限。
        payload["act_as_dept"] = user.act_as_dept
        payload["act_as_acl"] = user.act_as_acl
        payload["dept"] = []
        payload["acl"] = []
    return jwt.encode(payload, s.jwt_secret, algorithm="HS256")


def sign_service_jwt(actor: str, act_as_dept: list[str] | None = None,
                     act_as_acl: list[str] | None = None,
                     expires_minutes: int = 5) -> str:
    """中台服务令牌（短时效）：用 SERVICE_SHARED_SECRET 签发，仅限 /search。

    - actor：调用方标识（写入日志/审计，如 "ai-platform/agent-01"）
    - act_as_dept / act_as_acl：终端用户权限，由中台核实后声明——Agent 不得自填
    - 密钥与主 JWT_SECRET 分离，泄漏面收敛在 /search
    """
    s = get_settings()
    if not s.service_shared_secret:
        raise RuntimeError("SERVICE_SHARED_SECRET 未配置，无法签发服务令牌")
    now = datetime.utcnow()
    payload = {
        "sub": f"service:{actor}",
        "scope": "service",
        "dept": [], "acl": [],
        "act_as_dept": act_as_dept or [],
        "act_as_acl": act_as_acl or [],
        "iat": now,
        "exp": now + timedelta(minutes=expires_minutes),
        "jti": uuid.uuid4().hex[:12],
    }
    return jwt.encode(payload, s.service_shared_secret, algorithm="HS256")


def decode_jwt(token: str) -> UserContext:
    s = get_settings()
    try:
        payload = jwt.decode(token, s.jwt_secret, algorithms=["HS256"])
    except jwt.InvalidSignatureError:
        # 主密钥验签失败：可能是中台服务令牌（用 SERVICE_SHARED_SECRET 签发）。
        # 分密钥验证：服务令牌签不出员工身份，员工令牌也冒充不了服务身份。
        if not s.service_shared_secret:
            raise
        payload = jwt.decode(token, s.service_shared_secret, algorithms=["HS256"])
        if payload.get("scope") != "service":
            raise jwt.InvalidTokenError("用服务密钥签发的令牌必须带 scope=service")
        return UserContext(
            user_id=payload["sub"], dept=payload.get("dept", []),
            acl=payload.get("acl", []), role="service",
            scope="service",
            act_as_dept=payload.get("act_as_dept", []),
            act_as_acl=payload.get("act_as_acl", []),
        )
    if payload.get("scope") == "service":
        # scope 声明为 service 但却能用主密钥验签——伪造（服务令牌只能用服务密钥签）。
        raise jwt.InvalidTokenError("service 令牌必须由 SERVICE_SHARED_SECRET 签发")
    return UserContext(
        user_id=payload["sub"], dept=payload.get("dept", []),
        acl=payload.get("acl", []), role=payload.get("role", "user"),
        scope=payload.get("scope", "user"),
    )


def dev_user(user_id: str | None = None, dept: list[str] | None = None) -> UserContext:
    """dev 模式假用户：无需钉钉应用即可测部门权限过滤。"""
    s = get_settings()
    return UserContext(
        user_id=user_id or s.dev_user_id,
        dept=dept if dept is not None else [s.dev_dept],
        acl=[], role=s.dev_role,
    )
