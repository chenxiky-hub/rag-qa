# -*- coding: utf-8 -*-
"""身份与组织同步：钉钉客户端 + 用户档案 + 组织增量。

职责边界（登录链路的三层分工）：
- auth.py：纯令牌——JWT 签发/验签/service 令牌，无任何外部 IO
- identity.py：身份事实——钉钉 code 换身份、部门解析、档案 upsert、组织同步
- routes.py：端点编排——把上面两层接进 HTTP

组织同步的存储口径（与 docs 方案 3.7 对齐）：
- 钉钉 dept_id 直接入库（字符串），不做业务编码映射——映射表 P2 再说
- sync_org() 增量 upsert 部门与人员；钉钉删人/调岗时 upsert 不到的人标记
  status='disabled'（不在本次名单 = 组织里已无此人，登录即被拒）
- 内存库（memory 模式）下同步功能自动降级跳过（开发环境无通讯录）
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import httpx

from app.config import get_settings
from app.schemas import UserContext

# ---------------- 钉钉官方接口客户端 ----------------

_TOKEN_TTL_MARGIN = 300          # 提前 5 分钟刷新（官方 7200s）
_MAX_RETRY = 2                   # 网络错误重试（指数退避 1s/2s）
_topapi_limiter = {"t": 0.0}     # topapi 轻量节流（官方限流 20 qps/app）
_limiter_lock = threading.Lock()


def _throttle_topapi():
    with _limiter_lock:
        wait = _topapi_limiter["t"] - time.time()
        if wait > 0:
            time.sleep(wait)
        _topapi_limiter["t"] = time.time() + 0.06   # ~16 qps 上限


class DingTalkError(RuntimeError):
    """钉钉接口业务失败(errcode != 0)——与网络错误区分,登录时映射 401/502。"""


def _post(url: str, *, params: dict | None = None, json_body: dict | None = None) -> dict:
    """带重试+节流的 topapi POST。网络错误重试,业务错误抛 DingTalkError。"""
    last = None
    for attempt in range(_MAX_RETRY + 1):
        try:
            _throttle_topapi()
            resp = httpx.post(url, params=params, json=json_body or {}, timeout=10)
            data = resp.json()
            errcode = data.get("errcode")
            if errcode in (None, 0):
                return data
            # token 失效类错误不重试(上层会刷新 token 后重入)
            raise DingTalkError(f"errcode={errcode} errmsg={data.get('errmsg')}")
        except (httpx.TransportError, httpx.TimeoutException) as e:
            last = e
            if attempt < _MAX_RETRY:
                time.sleep(2 ** attempt)
    raise DingTalkError(f"钉钉接口网络失败(已重试 {_MAX_RETRY} 次): {last}")


class DingTalkClient:
    """企业内部应用客户端:access_token 进程内缓存(带锁,过期前提前刷新)。"""

    def __init__(self):
        self._token = None
        self._token_expire_at = 0.0
        self._lock = threading.Lock()

    def _get_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_expire_at:
                return self._token
            s = get_settings()
            data = _post("https://oapi.dingtalk.com/gettoken", params={
                "appkey": s.dingtalk_client_id,
                "appsecret": s.dingtalk_client_secret,
            })
            self._token = data["access_token"]
            self._token_expire_at = time.time() + int(data.get("expires_in", 7200)) \
                - _TOKEN_TTL_MARGIN
            return self._token

    def invalidate_token(self):
        """token 失效时由上层调用,下次请求强制重取。"""
        with self._lock:
            self._token = None
            self._token_expire_at = 0.0

    def _call(self, api_path: str, body: dict) -> dict:
        """调 topapi:token 失效(40014/40035等)自动刷新重试一次。"""
        for attempt in range(2):
            token = self._get_token()
            try:
                data = _post(f"https://oapi.dingtalk.com{api_path}",
                             params={"access_token": token}, json_body=body)
                if data.get("errcode") in (0, None):
                    return data.get("result", data)
                if data.get("errcode") in (40014, 40035, 88, 60005):
                    self.invalidate_token()
                    continue
                raise DingTalkError(f"{api_path} errcode={data.get('errcode')} "
                                    f"errmsg={data.get('errmsg')}")
            except DingTalkError:
                raise
            except Exception as e:               # 兜底:非预期结构/网络异常
                if attempt == 0:
                    continue
                raise DingTalkError(f"{api_path} 调用失败: {e}") from e
        raise DingTalkError(f"{api_path} token 刷新后仍失败")

    # ---- 登录链路 ----
    def get_user_by_code(self, code: str, source: str) -> dict:
        """免登/OAuth2 code 换 userId+unionId(端内/端外官方接口一致,v2 接口)。"""
        result = self._call("/topapi/v2/user/getuserinfo", {"code": code})
        return {"user_id": result.get("userid") or result.get("userId"),
                "union_id": result.get("unionid") or result.get("unionId"),
                "name": result.get("name") or result.get("device_id") and "" or ""}

    def get_user_detail(self, userid: str) -> dict:
        """通讯录单用户详情(部门列表/姓名/工号)。"""
        r = self._call("/topapi/v2/user/get", {"userid": userid})
        return {
            "userid": r.get("userid"),
            "name": r.get("name", ""),
            "dept_id_list": [str(d) for d in r.get("dept_id_list", [])],
            "job_number": r.get("job_number", ""),
        }

    # ---- 组织同步 ----
    def list_sub_departments(self, dept_id: int = 1) -> list[dict]:
        """拉部门子树(逐层,根=1)。返回 [{dept_id, name, parent_id}]。"""
        out = []
        queue = [dept_id]
        while queue:
            cur = queue.pop(0)
            r = self._call("/topapi/v2/department/listsub", {"dept_id": cur})
            for d in r:
                did = int(d.get("dept_id"))
                queue.append(did)
                out.append({"dept_id": str(did), "name": d.get("name", ""),
                            "parent_id": str(cur)})
        return out

    def list_dept_users(self, dept_id: str, cursor: int = 0) -> dict:
        """部门人员列表(游标分页,官方单页上限 100)。"""
        r = self._call("/topapi/v2/user/list", {
            "dept_id": int(dept_id), "cursor": cursor, "size": 100,
            "contain_access_limit": False})
        users = [{"userid": u.get("userid"), "name": u.get("name", ""),
                  "dept_id_list": [str(d) for d in u.get("dept_id_list", [])]}
                 for u in r.get("list", [])]
        return {"users": users, "has_more": bool(r.get("has_more")),
                "next_cursor": r.get("next_cursor") or 0}


_client: DingTalkClient | None = None
_client_lock = threading.Lock()


def get_dingtalk_client() -> DingTalkClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = DingTalkClient()
        return _client


def invalidate_dingtalk_token() -> None:
    """凭证热更新后由配置层调用：作废 token 缓存，下次请求用新凭证重取。"""
    if _client is not None:
        _client.invalidate_token()


# ---------------- 用户档案(登录链路的持久化层) ----------------
# 读写全部委托 identity_store(双后端同形),本层只做登录语义编排。

def upsert_user_profile(store, user_id: str, name: str, depts: list[str],
                        source: str = "dingtalk") -> None:
    """登录时写档案:upsert 用户+部门快照+刷新 last_login_at。"""
    from app import identity_store
    if hasattr(store, "_mysql_cursor_ctx"):
        identity_store.upsert_user_mysql(store, user_id, name, depts, source)
    else:
        identity_store.ensure_tables_memory(store)
        identity_store.upsert_user_memory(store, user_id, name, depts, source)


def get_user_status(store, user_id: str) -> str | None:
    from app import identity_store
    return identity_store.get_user_status(store, user_id)


def resolve_user(store, user_id: str, name: str, depts: list[str],
                 source: str = "dingtalk") -> UserContext:
    """登录链路统一入口:disabled 拒登 → upsert 档案 → 返回 UserContext。

    - disabled:档案存在且 status='disabled' → 拒登(组织里已无此人/被停用)
    - 新用户(无档案):upsert 激活后放行(首登自建档案,组织同步未跑时不挡人)
    """
    status = get_user_status(store, user_id)
    if status == "disabled":
        raise PermissionError(f"用户 {user_id} 已被停用,禁止登录")
    upsert_user_profile(store, user_id, name, depts, source)
    return UserContext(user_id=user_id, dept=depts, acl=[], role="user")


# ---------------- 组织增量同步 ----------------

def sync_org(store) -> dict:
    """全量拉部门树+人员,增量 upsert;不在名单的既有用户标记 disabled。

    量级假设:千人以内企业。部门树逐层 BFS(每层一个 API),人员按部门
    游标分页;结束后统一 diff 禁用,批量写库。
    """
    from app import identity_store
    cli = get_dingtalk_client()
    t0 = time.time()

    depts = cli.list_sub_departments(1)
    seen: dict[str, dict] = {}
    for d in depts:
        cur = 0
        while True:
            page = cli.list_dept_users(d["dept_id"], cur)
            for u in page["users"]:
                seen.setdefault(u["userid"], u)
            if not page["has_more"]:
                break
            cur = page["next_cursor"]

    if hasattr(store, "_mysql_cursor_ctx"):
        identity_store.upsert_org_units_mysql(store, depts)
        identity_store.upsert_users_bulk_mysql(store, list(seen.values()))
        disabled = identity_store.disable_users_not_in_mysql(store, seen.keys())
    else:
        identity_store.ensure_tables_memory(store)
        identity_store.upsert_org_units_memory(store, depts)
        identity_store.upsert_users_bulk_memory(store, list(seen.values()))
        disabled = identity_store.disable_users_not_in_memory(store, seen.keys())

    return {"departments": len(depts), "users": len(seen),
            "disabled": disabled, "elapsed_s": round(time.time() - t0, 1)}
