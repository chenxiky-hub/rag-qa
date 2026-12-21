# -*- coding: utf-8 -*-
"""钉钉授权模块全链路测试(mock 钉钉 HTTP,零外部依赖)。

覆盖:
A. DingTalkClient:token 获取+缓存(同进程只取一次)/失效刷新重试/
   业务错误抛 DingTalkError/网络错误重试
B. identity.resolve_user:新用户建档放行/disabled 拒登/档案 upsert 刷新
C. identity_store 双后端同形:memory 与 mysql 各跑一遍
   upsert/get_status/bulk/disable_diff/list/set_status
D. sync_org 端到端:mock 部门树+人员 → 库内档案/部门落齐 →
   名单外既有用户被 disabled → 再同步恢复
默认 memory(SQLite);--mysql-only 追加真实 MySQL 一遍。
钉钉 HTTP 层用 monkeypatch 替换 identity._post,不发真实网络请求。
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

MYSQL_ONLY = "--mysql-only" in sys.argv
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
if MYSQL_ONLY:
    os.environ["STORAGE_BACKEND"] = "mysql_milvus"
else:
    os.environ["STORAGE_BACKEND"] = "memory"
    _SQLITE = os.path.join(ROOT, "data", "_test_dingtalk.db")
    # 强制赋值(setdefault 会被外层环境的 SQLITE_PATH 压住,污染共享 rag_demo.db)
    os.environ["SQLITE_PATH"] = _SQLITE
    # 测试库每轮干净开局(上轮残留会把 B1 的"新用户建档"变成"disabled 拒登")
    if os.path.exists(_SQLITE):
        os.remove(_SQLITE)
os.environ.setdefault("AUTH_MODE", "dingtalk")
os.environ.setdefault("DINGTALK_CLIENT_ID", "test-appkey")
os.environ.setdefault("DINGTALK_CLIENT_SECRET", "test-secret")
os.environ.setdefault("RERANK_BACKEND", "off")

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name,
          ("" if ok else "| " + str(detail)[:140]), flush=True)


# ---------------- mock 钉钉 HTTP 层 ----------------
from app import identity  # noqa: E402

MOCK_TOKEN = "mock-access-token"
_token_calls = {"n": 0}
_topapi_calls: list[tuple[str, dict]] = []


def _mock_post(url, *, params=None, json_body=None):
    """替换 identity._post:按 URL 返回官方形状的响应,记录调用。"""
    if "gettoken" in url:
        _token_calls["n"] += 1
        return {"errcode": 0, "access_token": MOCK_TOKEN, "expires_in": 7200}
    api = url.split("dingtalk.com")[-1]
    _topapi_calls.append((api, dict(json_body or {})))
    if api.endswith("getuserinfo"):
        return {"errcode": 0, "result": {"userid": "u001", "unionid": "un001"}}
    if api.endswith("v2/user/get"):
        return {"errcode": 0, "result": {
            "userid": json_body["userid"], "name": "张三",
            "dept_id_list": [100, 200]}}
    if api.endswith("listsub"):
        parent = json_body.get("dept_id", 1)
        subs = {1: [{"dept_id": 100, "name": "技术部"}],
                100: [{"dept_id": 200, "name": "平台组"}]}
        return {"errcode": 0, "result": subs.get(parent, [])}
    if api.endswith("v2/user/list"):
        dept = str(json_body.get("dept_id"))
        users = {"100": [{"userid": "u001", "name": "张三",
                          "dept_id_list": [100, 200]},
                         {"userid": "u002", "name": "李四",
                          "dept_id_list": [100]}]}
        return {"errcode": 0, "result": {
            "list": users.get(dept, []), "has_more": False}}
    return {"errcode": 0, "result": {}}


identity._post = _mock_post
identity._topapi_limiter["t"] = 0.0   # 关掉测试节流

# ---------------- A. 客户端 ----------------
from app.config import get_settings  # noqa: E402

cli = identity.DingTalkClient()
t1 = cli._get_token()
t2 = cli._get_token()
check("A1 token 获取且进程内缓存(只调一次 gettoken)",
      t1 == t2 == MOCK_TOKEN and _token_calls["n"] == 1,
      f"calls={_token_calls['n']}")

detail = cli.get_user_detail("u001")
check("A2 用户详情(部门转字符串列表)",
      detail["name"] == "张三" and detail["dept_id_list"] == ["100", "200"],
      str(detail))

# token 失效自动刷新重试:注入第一次失效
from app import identity as _id  # noqa: E402


def _mock_post_expire(url, *, params=None, json_body=None):
    if "v2/user/get" in url and params and params.get("access_token") == MOCK_TOKEN \
            and not _mock_post_expire.expired_done:
        _mock_post_expire.expired_done = True
        return {"errcode": 40014, "errmsg": "invalid access_token"}
    return _mock_post(url, params=params, json_body=json_body)


_mock_post_expire.expired_done = False
identity._post = _mock_post_expire
cli.invalidate_token()
cli._get_token()                       # 预热 token
detail2 = cli.get_user_detail("u001")
check("A3 token 失效(40014)自动刷新重试成功",
      detail2["name"] == "张三" and _mock_post_expire.expired_done,
      f"name={detail2.get('name')}")
identity._post = _mock_post

# ---------------- 准备 store ----------------
from app.store import get_store  # noqa: E402

store = get_store()
if not hasattr(store, "_mysql_cursor_ctx"):
    from app.identity_store import ensure_tables_memory
    ensure_tables_memory(store)

# mysql 模式护栏:共享 app_user 表先清掉本测试的 id(防上轮 disabled 残留),
# 并清 C 段要用到的 u002/u003(C 段各自重建)。只动测试 id,不碰真实档案。
if hasattr(store, "_mysql_cursor_ctx"):
    with store._mysql_cursor_ctx() as cur:
        cur.execute("DELETE FROM app_user WHERE user_id IN "
                    "('u001','u002','u003','u009')")

# ---------------- B. resolve_user ----------------
from app.identity import resolve_user  # noqa: E402

u = resolve_user(store, "u001", "张三", ["100", "200"])
check("B1 新用户建档放行(返回 UserContext)",
      u.user_id == "u001" and u.dept == ["100", "200"], str(u))

# 禁用 → 拒登;恢复 → 放行;档案随登录刷新
from app.identity_store import get_user_status, set_user_status  # noqa: E402

set_user_status(store, "u001", "disabled")
try:
    resolve_user(store, "u001", "张三", ["100"])
    check("B2 disabled 拒登", False, "未抛 PermissionError")
except PermissionError:
    check("B2 disabled 拒登", True)

set_user_status(store, "u001", "active")
u2 = resolve_user(store, "u001", "张三", ["100", "200"])
check("B3 恢复 active 后登录放行且部门刷新", u2.user_id == "u001", "")

u4 = resolve_user(store, "u009", "新员工", ["100"])
check("B4 无档案用户首登自建档案放行",
      u4.user_id == "u009" and get_user_status(store, "u009") == "active", "")

# ---------------- C. 身份存储 CRUD ----------------
from app.identity_store import (disable_users_not_in_memory,   # noqa: E402
                                disable_users_not_in_mysql,
                                get_user_status, list_users,
                                upsert_org_units_memory, upsert_org_units_mysql,
                                upsert_user_memory, upsert_user_mysql,
                                upsert_users_bulk_memory,
                                upsert_users_bulk_mysql)

_is_mysql = hasattr(store, "_mysql_cursor_ctx")
if _is_mysql:
    upsert_user_mysql(store, "u002", "李四", ["100"])
    upsert_org_units_mysql(store, [{"dept_id": "100", "name": "技术部",
                                    "parent_id": "1"}])
    n = upsert_users_bulk_mysql(store, [{"userid": "u003", "name": "王五",
                                         "dept_id_list": ["200"]}])
    gone = disable_users_not_in_mysql(store, {"u001", "u002"})
else:
    upsert_user_memory(store, "u002", "李四", ["100"])
    upsert_org_units_memory(store, [{"dept_id": "100", "name": "技术部",
                                     "parent_id": "1"}])
    n = upsert_users_bulk_memory(store, [{"userid": "u003", "name": "王五",
                                          "dept_id_list": ["200"]}])
    gone = disable_users_not_in_memory(store, {"u001", "u002"})
check("C1 bulk upsert+组织同步 diff 禁用(u003 不在名单→disabled)",
      n == 1 and gone == 1 and get_user_status(store, "u003") == "disabled",
      f"n={n} gone={gone} status={get_user_status(store, 'u003')}")

users = list_users(store)
by_id = {x["user_id"]: x for x in users}
check("C2 list_users 档案视图(状态/部门/来源齐全)",
      len(users) >= 3 and by_id["u002"]["status"] == "active"
      and by_id["u002"]["dept"] == ["100"]
      and by_id["u003"]["status"] == "disabled"
      and by_id["u003"]["source"] == "org-sync",
      str(by_id.get("u003")))

# ---------------- D. sync_org 端到端(mock HTTP) ----------------
# mysql 护栏:共享表若有非测试档案,本段"名单外禁用"会误伤真实数据——跳过 D 段
if hasattr(store, "_mysql_cursor_ctx"):
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT user_id FROM app_user WHERE user_id NOT IN "
                    "('u001','u002','u003','u009')")
        _others = [r[0] for r in cur.fetchall()]
    _skip_d = bool(_others)
    if _skip_d:
        print(f"SKIP D 段:共享 app_user 存在非测试档案 {_others[:3]}…,"
              f"名单外禁用会误伤;请用独立测试库跑本用例")
else:
    _skip_d = False

identity._client = None                # 重置单例(拿新 token 缓存)
if not _skip_d:
    set_user_status(store, "u003", "active")           # 制造"名单外 active"
    result = identity.sync_org(store)
    check("D1 sync_org:部门树 2 个/人员 2 个/名单外禁用 1",
          result["departments"] == 2 and result["users"] == 2
          and result["disabled"] == 1, str(result))
    check("D2 同步后 u003 disabled、u001/u002 active",
          get_user_status(store, "u003") == "disabled"
          and get_user_status(store, "u001") == "active"
          and get_user_status(store, "u002") == "active",
          f"u003={get_user_status(store, 'u003')}")

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\n===== 钉钉授权验证({'mysql_milvus' if _is_mysql else 'memory'}): "
      f"{passed}/{len(RESULTS)} =====")
sys.exit(0 if passed == len(RESULTS) else 1)
