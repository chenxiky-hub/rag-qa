# -*- coding: utf-8 -*-
"""身份档案存储：app_user / org_unit 两张表的读写（双后端同形）。

与 store.py 主体的关系:身份档案的表结构与 CRUD 独立成文件——避免主 store
继续膨胀,identity.py 通过本模块操作档案,MySQL 与 memory 两后端行为一致。

表结构:
- app_user:钉钉用户档案。status='disabled' 即拒登(登录链路强制检查);
  dept_json 是登录/同步时的部门快照(检索权限以 JWT 里的 dept 为准,
  这里是治理视图——查"谁在什么部门、什么状态")
- org_unit:部门树快照(组织同步落库,管理界面展示用)
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------- 建表(幂等,两后端各一次) ----------------

def ensure_tables_mysql(store) -> None:
    """MySQL:app_user + org_unit 幂等建表(_ensure_trace_schema 同风格)。"""
    with store._mysql_cursor_ctx() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS app_user (
            user_id VARCHAR(64) PRIMARY KEY,
            name VARCHAR(128) DEFAULT '',
            dept_json TEXT,
            status VARCHAR(16) DEFAULT 'active',
            source VARCHAR(32) DEFAULT '',
            last_login_at DATETIME NULL,
            updated_at DATETIME NULL)""")
        cur.execute("""CREATE TABLE IF NOT EXISTS org_unit (
            dept_id VARCHAR(32) PRIMARY KEY,
            name VARCHAR(128) DEFAULT '',
            parent_id VARCHAR(32) DEFAULT '',
            updated_at DATETIME NULL)""")


def ensure_tables_memory(store) -> None:
    """memory:挂 store 实例上的 sqlite(进程内生命周期,零全局状态)。"""
    if hasattr(store, "_identity_conn"):
        return
    from app.config import get_settings
    conn = sqlite3.connect(get_settings().sqlite_path, check_same_thread=False)
    conn.execute("""CREATE TABLE IF NOT EXISTS app_user (
        user_id TEXT PRIMARY KEY, name TEXT, dept_json TEXT,
        status TEXT DEFAULT 'active', source TEXT,
        last_login_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS org_unit (
        dept_id TEXT PRIMARY KEY, name TEXT, parent_id TEXT, updated_at TEXT)""")
    conn.commit()
    store._identity_conn = conn
    store._identity_lock = threading.Lock()


# ---------------- upsert ----------------

def upsert_user_mysql(store, user_id: str, name: str, depts: list[str],
                      source: str = "dingtalk", login: bool = True) -> None:
    with store._mysql_cursor_ctx() as cur:
        cur.execute(
            """INSERT INTO app_user
               (user_id, name, dept_json, status, source, last_login_at, updated_at)
               VALUES (%s,%s,%s,'active',%s,IF(%s,NOW(),NULL),NOW())
               ON DUPLICATE KEY UPDATE
                 name=VALUES(name), dept_json=VALUES(dept_json),
                 source=VALUES(source),
                 last_login_at=IF(%s,NOW(),last_login_at), updated_at=NOW()""",
            (user_id, name, ",".join(depts), source, login, login))


def upsert_user_memory(store, user_id: str, name: str, depts: list[str],
                       source: str = "dingtalk", login: bool = True) -> None:
    now = _now()
    with store._identity_lock:
        store._identity_conn.execute(
            """INSERT INTO app_user
               (user_id, name, dept_json, status, source, last_login_at, updated_at)
               VALUES (?,?,?,'active',?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 name=excluded.name, dept_json=excluded.dept_json,
                 source=excluded.source,
                 last_login_at=CASE WHEN ? THEN excluded.last_login_at
                                    ELSE last_login_at END,
                 updated_at=excluded.updated_at""",
            (user_id, name, ",".join(depts), source, now, now, login))
        store._identity_conn.commit()


def upsert_users_bulk_mysql(store, users: list[dict]) -> int:
    """组织同步批量 upsert(含部门快照;不动 last_login_at,login=False)。"""
    with store._mysql_cursor_ctx() as cur:
        for u in users:
            cur.execute(
                """INSERT INTO app_user
                   (user_id, name, dept_json, status, source, last_login_at, updated_at)
                   VALUES (%s,%s,%s,'active','org-sync',NULL,NOW())
                   ON DUPLICATE KEY UPDATE
                     name=VALUES(name), dept_json=VALUES(dept_json),
                     status='active', updated_at=NOW()""",
                (u["userid"], u.get("name", ""), ",".join(u.get("dept_id_list", []))))
    return len(users)


def upsert_users_bulk_memory(store, users: list[dict]) -> int:
    now = _now()
    with store._identity_lock:
        for u in users:
            store._identity_conn.execute(
                """INSERT INTO app_user
                   (user_id, name, dept_json, status, source, last_login_at, updated_at)
                   VALUES (?,?,?,'active','org-sync',NULL,?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     name=excluded.name, dept_json=excluded.dept_json,
                     status='active', updated_at=excluded.updated_at""",
                (u["userid"], u.get("name", ""),
                 ",".join(u.get("dept_id_list", [])), now))
        store._identity_conn.commit()
    return len(users)


def upsert_org_units_mysql(store, depts: list[dict]) -> int:
    with store._mysql_cursor_ctx() as cur:
        for d in depts:
            cur.execute(
                """INSERT INTO org_unit (dept_id, name, parent_id, updated_at)
                   VALUES (%s,%s,%s,NOW())
                   ON DUPLICATE KEY UPDATE
                     name=VALUES(name), parent_id=VALUES(parent_id), updated_at=NOW()""",
                (d["dept_id"], d.get("name", ""), d.get("parent_id", "")))
    return len(depts)


def upsert_org_units_memory(store, depts: list[dict]) -> int:
    now = _now()
    with store._identity_lock:
        for d in depts:
            store._identity_conn.execute(
                """INSERT INTO org_unit (dept_id, name, parent_id, updated_at)
                   VALUES (?,?,?,?)
                   ON CONFLICT(dept_id) DO UPDATE SET
                     name=excluded.name, parent_id=excluded.parent_id,
                     updated_at=excluded.updated_at""",
                (d["dept_id"], d.get("name", ""), d.get("parent_id", ""), now))
        store._identity_conn.commit()
    return len(depts)


# ---------------- 治理查询 ----------------

def disable_users_not_in_mysql(store, keep_ids) -> int:
    keep = set(keep_ids)
    with store._mysql_cursor_ctx() as cur:
        cur.execute("SELECT user_id FROM app_user WHERE status='active' "
                    "AND source='org-sync'")
        gone = [r[0] for r in cur.fetchall() if r[0] not in keep]
        for uid in gone:
            cur.execute("UPDATE app_user SET status='disabled', updated_at=NOW() "
                        "WHERE user_id=%s", (uid,))
    return len(gone)


def disable_users_not_in_memory(store, keep_ids) -> int:
    keep = set(keep_ids)
    with store._identity_lock:
        rows = store._identity_conn.execute(
            "SELECT user_id FROM app_user WHERE status='active' "
            "AND source='org-sync'").fetchall()
        gone = [r[0] for r in rows if r[0] not in keep]
        for uid in gone:
            store._identity_conn.execute(
                "UPDATE app_user SET status='disabled', updated_at=? WHERE user_id=?",
                (_now(), uid))
        store._identity_conn.commit()
    return len(gone)


def get_user_status(store, user_id: str) -> str | None:
    if hasattr(store, "_mysql_cursor_ctx"):
        with store._mysql_cursor_ctx() as cur:
            cur.execute("SELECT status FROM app_user WHERE user_id=%s", (user_id,))
            row = cur.fetchone()
            return row[0] if row else None
    ensure_tables_memory(store)
    row = store._identity_conn.execute(
        "SELECT status FROM app_user WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row else None


def list_users(store) -> list[dict]:
    """管理界面:全量档案(治理视图)。"""
    if hasattr(store, "_mysql_cursor_ctx"):
        with store._mysql_cursor_ctx() as cur:
            cur.execute("SELECT user_id, name, dept_json, status, source, "
                        "last_login_at, updated_at FROM app_user ORDER BY user_id")
            rows = cur.fetchall()
    else:
        ensure_tables_memory(store)
        rows = store._identity_conn.execute(
            "SELECT user_id, name, dept_json, status, source, "
            "last_login_at, updated_at FROM app_user ORDER BY user_id").fetchall()
    return [{"user_id": r[0], "name": r[1], "dept": (r[2] or "").split(","),
             "status": r[3], "source": r[4],
             "last_login_at": str(r[5]) if r[5] else None,
             "updated_at": str(r[6]) if r[6] else None} for r in rows]


def set_user_status(store, user_id: str, status: str) -> bool:
    """管理员启停用户(手动禁用/恢复)。返回是否确有此档案。"""
    assert status in ("active", "disabled")
    if hasattr(store, "_mysql_cursor_ctx"):
        with store._mysql_cursor_ctx() as cur:
            cur.execute("UPDATE app_user SET status=%s, updated_at=NOW() "
                        "WHERE user_id=%s", (status, user_id))
            return cur.rowcount > 0
    ensure_tables_memory(store)
    with store._identity_lock:
        cur = store._identity_conn.execute(
            "UPDATE app_user SET status=?, updated_at=? WHERE user_id=?",
            (status, _now(), user_id))
        store._identity_conn.commit()
        return cur.rowcount > 0
