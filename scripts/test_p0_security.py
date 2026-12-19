# -*- coding: utf-8 -*-
"""P0 安全修复验证：/search 越权透传 + service on-behalf-of + 归档运维通道。

覆盖(对应 2026-XX 生产差距分析 #1/#2/#3):
  A. /search 权限边界:员工 JWT 为准,请求体 dept/acl 默认拒绝(403)
  B. 服务身份:/auth/service/login 密钥换短时效令牌,act_as_* 过滤,空权限拒绝
  C. 令牌隔离:服务密钥签不出用户身份,主密钥签不出服务身份(分密钥验证)
  D. 运维通道:service 令牌可调 /admin/archive-traces,普通用户角色仍 403
  E. 兼容开关:ALLOW_SEARCH_DEPT_PASSTHROUGH=true 时旧请求体透传可用(降级语义)
  F. 生产校验:validate_production 对新配置项报警

用法: python scripts/test_p0_security.py   (零外部依赖,memory 后端)
"""
import os
import sys
import tempfile
import time

# 环境必须在导入 app 之前固定(Settings 有 lru_cache + 读 .env)
os.environ.update(
    STORAGE_BACKEND="memory", EMBED_BACKEND="hash", LLM_BACKEND="mock",
    AUTH_MODE="dev", JWT_SECRET="p0-test-jwt-secret-replace-me",
    SERVICE_SHARED_SECRET="p0-test-service-secret-replace-me",
    ALLOW_SEARCH_DEPT_PASSTHROUGH="false",
    RATE_LIMIT_QPS="500", SEARCH_RATE_LIMIT_QPS="500",
    CORS_ORIGINS="http://localhost:5173",
)
_tmp = tempfile.mkdtemp(prefix="rag_p0_")
os.environ["SQLITE_PATH"] = os.path.join(_tmp, "p0.db")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jwt as pyjwt                                   # noqa: E402
from fastapi.testclient import TestClient             # noqa: E402
from app.auth import decode_jwt, sign_jwt             # noqa: E402
from app.config import Settings, get_settings         # noqa: E402
from app.main import app                              # noqa: E402
from app.schemas import UserContext                   # noqa: E402

c = TestClient(app)
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f"  <- {detail}"))


def tok(dept, role="user", uid="u1", acl=None):
    return sign_jwt(UserContext(user_id=uid, dept=dept, acl=acl or [], role=role))


def h(t):
    return {"Authorization": f"Bearer {t}"}


ADMIN = tok(["dept_tech"], role="admin", uid="admin001")
TECH = tok(["dept_tech"], uid="tech001")

# ---------- 造数:两个部门的文档(关键词可区分) ----------
TECH_KW, HR_KW = "QUANTUMVPN", "ANNUALFEST"
r = c.post("/upload", headers=h(ADMIN), data={"dept": '["dept_tech"]'},
           files={"file": ("tech.txt", f"技术部 VPN 指南 {TECH_KW} 内网直连须审批".encode(), "text/plain")})
doc_tech = r.json().get("doc_id")
r = c.post("/upload", headers=h(ADMIN), data={"dept": '["dept_hr"]'},
           files={"file": ("hr.txt", f"人力资源部年假制度 {HR_KW} 年假五天生效".encode(), "text/plain")})
doc_hr = r.json().get("doc_id")
check("seed: 两部门文档入库", bool(doc_tech) and bool(doc_hr), r.text[:200])

# ---------- A. /search 权限边界 ----------
r = c.post("/search", headers=h(TECH), json={"query": f"{TECH_KW} 指南", "top_k": 5})
body = r.json()
texts = " ".join(ch["text"] for ch in body.get("chunks", []))
check("A1 tech 用户检索只见本部门", r.status_code == 200 and TECH_KW in texts and HR_KW not in texts,
      f"code={r.status_code} texts={texts[:120]}")

r = c.post("/search", headers=h(TECH), json={"query": "年假", "top_k": 5, "dept": ["dept_hr"]})
check("A2 请求体声明他部门 -> 403", r.status_code == 403, f"code={r.status_code} {r.text[:120]}")

r = c.post("/search", headers=h(TECH),
           json={"query": "年假", "top_k": 5, "acl": [f"doc:{doc_hr}"]})
check("A3 请求体声明他文档 ACL -> 403", r.status_code == 403, f"code={r.status_code} {r.text[:120]}")

r = c.post("/search", headers=h(TECH), json={"query": "年假", "top_k": 5})
texts2 = " ".join(ch["text"] for ch in r.json().get("chunks", []))
check("A4 不带 dept 的正常请求仍 200", r.status_code == 200, f"code={r.status_code} {r.text[:120]}")
check("A5 且不泄露他部门内容", HR_KW not in texts2, texts2[:120])

# ---------- B. 服务身份 on-behalf-of ----------
r = c.post("/auth/service/login", json={"actor": "p0-test", "act_as_dept": ["dept_tech"]})
check("B1 服务登录缺密钥 -> 401", r.status_code == 401, f"code={r.status_code} {r.text[:120]}")
r = c.post("/auth/service/login", json={"actor": "p0-test"},
           headers={"X-Service-Secret": "wrong-secret"})
check("B2 错误服务密钥 -> 401", r.status_code == 401, f"code={r.status_code}")
r = c.post("/auth/service/login", json={"actor": "p0-test", "act_as_dept": ["dept_tech"]},
           headers={"X-Service-Secret": "p0-test-service-secret-replace-me"})
svc_tok = r.json().get("access_token", "")
check("B3 正确密钥换到服务令牌", r.status_code == 200 and svc_tok, r.text[:200])

r = c.post("/search", headers=h(svc_tok), json={"query": f"{TECH_KW}", "top_k": 5})
texts3 = " ".join(ch["text"] for ch in r.json().get("chunks", []))
check("B4 服务令牌按 act_as_dept 过滤", r.status_code == 200 and TECH_KW in texts3 and HR_KW not in texts3,
      f"code={r.status_code} {texts3[:120]}")

r = c.post("/search", headers=h(svc_tok), json={"query": "年假", "top_k": 5, "dept": ["dept_hr"]})
check("B5 服务令牌请求体声明部门 -> 403", r.status_code == 403, f"code={r.status_code}")

r = c.post("/auth/service/login", json={"actor": "p0-test"},
           headers={"X-Service-Secret": "p0-test-service-secret-replace-me"})
empty_tok = r.json().get("access_token", "")
r = c.post("/search", headers=h(empty_tok), json={"query": "年假", "top_k": 5})
check("B6 空 act_as_* 服务令牌拒绝检索", r.status_code == 403, f"code={r.status_code} {r.text[:120]}")

# ---------- C. 令牌隔离(分密钥) ----------
now = int(time.time())
forged_user = pyjwt.encode(
    {"sub": "evil", "dept": ["dept_hr"], "acl": [], "role": "admin", "scope": "user",
     "iat": now, "exp": now + 300, "jti": "f1"},
    "p0-test-service-secret-replace-me", algorithm="HS256")
r = c.get("/docs", headers={"Authorization": f"Bearer {forged_user}"})
check("C1 服务密钥伪造用户令牌 -> 401", r.status_code == 401, f"code={r.status_code} {r.text[:120]}")

forged_svc = pyjwt.encode(
    {"sub": "service:evil", "dept": [], "acl": [], "scope": "service",
     "act_as_dept": ["dept_hr"], "act_as_acl": [], "iat": now, "exp": now + 300, "jti": "f2"},
    "p0-test-jwt-secret-000", algorithm="HS256")
r = c.post("/search", headers={"Authorization": f"Bearer {forged_svc}"},
           json={"query": "年假", "top_k": 5})
check("C2 主密钥伪造服务令牌 -> 401", r.status_code == 401, f"code={r.status_code} {r.text[:120]}")

u = decode_jwt(svc_tok)
check("C3 服务令牌解析:scope=service 且 dept 空",
      u.is_service and u.dept == [] and u.act_as_dept == ["dept_tech"],
      f"scope={u.scope} dept={u.dept} act_as={u.act_as_dept}")

# ---------- D. 运维通道(归档) ----------
c.post("/chat", headers=h(TECH), json={"query": f"{TECH_KW} 怎么用"})
r = c.post("/admin/archive-traces", headers=h(svc_tok))
check("D1 service 令牌可归档 trace", r.status_code == 200, f"code={r.status_code} {r.text[:200]}")
PLAIN = tok(["dept_tech"], role="user", uid="plain001")
r = c.post("/admin/archive-traces", headers=h(PLAIN))
check("D2 普通用户角色仍 403", r.status_code == 403, f"code={r.status_code}")
r = c.post("/admin/archive-traces", headers=h(ADMIN))
check("D3 人类管理员仍可归档", r.status_code == 200, f"code={r.status_code}")

# ---------- E. 兼容开关(默认关,显式开才放行旧契约) ----------
os.environ["ALLOW_SEARCH_DEPT_PASSTHROUGH"] = "true"
get_settings.cache_clear()
r = c.post("/search", headers=h(TECH), json={"query": "年假", "top_k": 5, "dept": ["dept_hr"]})
texts4 = " ".join(ch["text"] for ch in r.json().get("chunks", []))
check("E1 显式开透传后旧契约可用", r.status_code == 200 and HR_KW in texts4,
      f"code={r.status_code} {texts4[:120]}")
os.environ["ALLOW_SEARCH_DEPT_PASSTHROUGH"] = "false"
get_settings.cache_clear()
r = c.post("/search", headers=h(TECH), json={"query": "年假", "top_k": 5, "dept": ["dept_hr"]})
check("E2 关回透传立即恢复 403", r.status_code == 403, f"code={r.status_code}")

# ---------- F. 生产校验报警 ----------
s = Settings(_env_file=None, jwt_secret="x" * 32, storage_backend="memory",
             llm_backend="mock", auth_mode="dev", cors_origins="http://x",
             service_shared_secret="", allow_search_dept_passthrough=True)
issues = s.validate_production()
check("F1 未配 SERVICE_SHARED_SECRET 会在生产校验报警",
      any("SERVICE_SHARED_SECRET" in i for i in issues), str(issues))
check("F2 透传开关开着会在生产校验报警",
      any("ALLOW_SEARCH_DEPT_PASSTHROUGH" in i for i in issues), str(issues))

# ---------- 常规链路回归:chat 权限不回归 ----------
r = c.post("/chat", headers=h(TECH), json={"query": "年假制度"})
cite_text = " ".join(ci.get("text", "") for ci in r.json().get("citations", []))
check("R1 chat 引用不跨部门泄露", HR_KW not in cite_text, cite_text[:200])

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\n===== P0 安全验证: {passed}/{len(RESULTS)} 通过 =====")
sys.exit(0 if passed == len(RESULTS) else 1)
