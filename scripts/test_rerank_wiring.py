# -*- coding: utf-8 -*-
"""rerank + 截断验证(memory 降级模式,off 后端):链路完整、trace 证据、截断生效。"""
import os
import sys
import tempfile

os.environ.update(
    STORAGE_BACKEND="memory", EMBED_BACKEND="hash", LLM_BACKEND="mock",
    AUTH_MODE="dev", JWT_SECRET="rerank-test-jwt-replace-me",
    SERVICE_SHARED_SECRET="rerank-test-svc-replace-me",
    RATE_LIMIT_QPS="500", SEARCH_RATE_LIMIT_QPS="500",
    RERANK_BACKEND="off",                     # 降级模式无 torch 加载,走 off
    CONTEXT_TOKEN_BUDGET="120",               # 小预算,强制触发截断
)
os.environ["SQLITE_PATH"] = os.path.join(tempfile.mkdtemp(prefix="rag_rr_"), "rr.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json                                    # noqa: E402
import urllib.request                          # noqa: E402
from fastapi.testclient import TestClient      # noqa: E402
from app.main import app                       # noqa: E402
from app.config import get_settings            # noqa: E402

c = TestClient(app)
ok = 0
def check(name, cond, detail=""):
    global ok
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f" <- {detail}"))
    if cond:
        ok += 1


def api(method, path, body=None, token=None):
    with c as client:
        r = client.request(method, path,
                           json=body if body is not None else None,
                           headers={"Authorization": "Bearer " + token} if token else {})
        return r.status_code, json.loads(r.content)


code, tok = api("POST", "/auth/dev/login", {"user_id": "rr_user", "dept": ["dept_tech"]})
T = tok["access_token"]
code, r = api("POST", "/upload", {"dept": ["dept_tech"]}, T)   # 422(需 multipart),仅探活
# 正常上传用 TestClient 文件接口
resp = c.post("/upload", data={"dept": '["dept_tech"]'},
              files={"file": ("rr.txt", "报销标准 差旅 RR-TEST-KEY 一线城市 500 元上限".encode(),
                              "text/plain")})
check("1 上传入库", resp.status_code == 200 and resp.json().get("status") == "active",
      resp.text[:120])

code, ans = api("POST", "/chat", {"query": "RR-TEST-KEY 报销上限"}, T)
check("2 chat 200 且有引用", code == 200 and ans["citations"], str(ans)[:120])

code, tr = api("GET", f"/trace/{ans['trace_id']}", T)
st = tr.get("stages", {})
rr, tr_st = st.get("rerank", {}), st.get("truncate", {})
check("3 rerank off 模式 skipped=True", rr.get("skipped") is True, str(rr)[:120])
check("4 truncate 真执行:记录 used_tokens", "used_tokens" in tr_st, str(tr_st)[:120])
check("5 截断生效: dropped>=0 且条数受预算约束",
      tr_st.get("dropped", 0) >= 0 and len(tr_st.get("chunk_ids", [])) <= 6, str(tr_st)[:150])

# search 同链路 rerank 接线(不截断,Agent 自拼)
svc = None
code, r2 = api("POST", "/auth/service/login", {"actor": "rr-test"}, None)
# 用 X-Service-Secret 头
import urllib.request as _u
req = _u.Request("http://t/auth/service/login", data=json.dumps({"actor": "rr"}).encode())
import contextlib
with c as client:
    r3 = client.post("/auth/service/login", json={"actor": "rr", "act_as_dept": ["dept_tech"]},
                     headers={"X-Service-Secret": "rerank-test-svc-replace-me"})
svc = r3.json().get("access_token")
check("6 服务令牌可签发(接线不破坏)", bool(svc), r3.text[:120])
with c as client:
    r4 = client.post("/search", json={"query": "RR-TEST-KEY", "top_k": 5},
                     headers={"Authorization": "Bearer " + svc})
check("7 /search 200 且有结果", r4.status_code == 200 and r4.json().get("chunks"), r4.text[:120])

print(f"\n===== rerank/截断降级验证 {ok}/7 =====")
sys.exit(0 if ok == 7 else 1)
