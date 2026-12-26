"""存储抽象层：同一套接口，memory（sqlite+内存向量）与 mysql_milvus 两个实现。

关键不变量（方案 4.5）：
- MySQL 是真相源，Milvus 是可重建派生索引
- chunk_id 幂等 upsert；检索只认 current_version + status=active
- dept 多部门数组：用户部门与 chunk 部门有交集才可见（P1 修正硬伤已落地）
"""
from __future__ import annotations
import json
import sqlite3
import threading
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

import numpy as np

from app.config import get_settings
from app.schemas import ChunkHit, TraceRecord, UserContext


class BaseStore(ABC):
    @abstractmethod
    def save_document(self, doc_id, title, dept, file_hash, version, chunker_ver,
                      embed_model_ver, chunks: list[dict]) -> None: ...

    @abstractmethod
    def get_current_version(self, doc_id: str) -> int | None: ...

    @abstractmethod
    def set_current_version(self, doc_id: str, version: int) -> None: ...

    @abstractmethod
    def search(self, query_vec: list[float], top_k: int, user: UserContext,
               trace_id: str) -> list[ChunkHit]: ...

    def search_hybrid(self, query: str, query_vec, top_k, user, trace_id,
                      dense_k: int = 20, sparse_k: int = 20) -> dict:
        """双路召回统一契约：{"hits","dense","sparse"}。

        默认实现退化为 dense 单路（兼容旧后端）；memory 用 BM25+RRF，
        Milvus 用 dense+sparse 混合搜索。两后端行为一致，调用方无感。
        """
        return {"hits": self.search(query_vec, top_k, user, trace_id),
                "dense": [], "sparse": []}

    @abstractmethod
    def save_trace(self, trace: TraceRecord) -> None: ...

    @abstractmethod
    def get_trace(self, trace_id: str) -> TraceRecord | None: ...

    @abstractmethod
    def enqueue(self, event_id: str, event_type: str, payload: dict) -> None: ...

    @abstractmethod
    def list_docs(self) -> list[dict]: ...

    @abstractmethod
    def set_feedback(self, trace_id: str, feedback: str, comment: str = "") -> bool: ...

    @abstractmethod
    def list_bad_cases(self, limit: int = 100) -> list[dict]: ...

    @abstractmethod
    def append_chat_message(self, session_id: str, user_id: str, role: str,
                            query: str = "", answer: str = "", trace_id: str = "") -> None: ...

    @abstractmethod
    def get_chat_history(self, session_id: str, user_id: str, limit: int = 6) -> list[dict]:
        """会话最近 N 条消息（旧→新）。user_id 绑定——防跨用户读会话。"""

    @abstractmethod
    def list_sessions(self, user_id: str, limit: int = 50) -> list[dict]:
        """用户的历史会话列表（最后活跃倒序）：sid/标题(首问)/最后活跃/消息数。"""
    @abstractmethod
    def delete_doc(self, doc_id: str):
        """删除文档：元信息与全部版本 chunk 物理清除，派生索引同步清理。

        返回 {doc_id, title, chunks_removed}；文档不存在返回 None。
        """
        ...

    @abstractmethod
    def update_doc_dept(self, doc_id: str, dept: list[str]) -> bool:
        """管理员修正文档部门：doc 与其全部 chunk 同步更新。"""
        ...


# ============================================================
# memory 实现：sqlite 存元信息/trace，numpy 内存向量（零外部依赖）
# ============================================================
class MemoryStore(BaseStore):
    def __init__(self, db_path: str, dim: int):
        self.db_path = db_path
        self.dim = dim
        self._lock = threading.RLock()
        self._vecs: dict[str, np.ndarray] = {}     # chunk_id -> vector
        self._meta: dict[str, dict] = {}           # chunk_id -> meta
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._bm25 = None  # _init_tables 内构建（从 chunk 表恢复）
        self._init_tables()

    def _init_tables(self):
        c = self._conn
        c.executescript("""
        CREATE TABLE IF NOT EXISTS doc (
            doc_id TEXT PRIMARY KEY, current_version INT DEFAULT 0,
            status TEXT, title TEXT, dept TEXT, file_hash TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS doc_version (
            doc_id TEXT, version INT, chunker_ver TEXT, embed_model_ver TEXT,
            file_hash TEXT, status TEXT, PRIMARY KEY(doc_id, version));
        CREATE TABLE IF NOT EXISTS chunk (
            chunk_id TEXT PRIMARY KEY, doc_id TEXT, version INT, seq INT,
            chunk_hash TEXT, text TEXT, page INT, section TEXT, dept TEXT,
            parent_id TEXT, image_id TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS outbox (
            event_id TEXT PRIMARY KEY, event_type TEXT, payload TEXT,
            status TEXT, retry_count INT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS qa_trace (
            trace_id TEXT PRIMARY KEY, user_id TEXT, dept TEXT, query TEXT,
            ts TEXT, stages TEXT, answer TEXT, feedback TEXT, comment TEXT DEFAULT '',
            latency_breakdown TEXT, cost TEXT);
        CREATE TABLE IF NOT EXISTS qa_trace_archive (
            trace_id TEXT PRIMARY KEY, user_id TEXT, dept TEXT, query TEXT,
            ts TEXT, stages TEXT, answer TEXT, feedback TEXT, comment TEXT DEFAULT '',
            latency_breakdown TEXT, cost TEXT, archived_at TEXT);
        CREATE TABLE IF NOT EXISTS chat_message (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, user_id TEXT,
            role TEXT, query TEXT, answer TEXT, trace_id TEXT, ts TEXT);
        CREATE INDEX IF NOT EXISTS idx_chat_msg_sid ON chat_message(session_id, id);
        CREATE INDEX IF NOT EXISTS idx_chat_msg_user ON chat_message(user_id, id);
        CREATE INDEX IF NOT EXISTS idx_qa_trace_ts ON qa_trace(ts);
        CREATE INDEX IF NOT EXISTS idx_qa_trace_fb ON qa_trace(feedback);
        CREATE TABLE IF NOT EXISTS vec_cache (
            chunk_id TEXT PRIMARY KEY, embed_ver TEXT, dim INT, vec BLOB);
        """)
        c.commit()
        # P2 图片双通道:存量库 chunk 表幂等补 image_id 列(重复执行吞 duplicate column)
        try:
            c.execute("ALTER TABLE chunk ADD COLUMN image_id TEXT DEFAULT ''")
            c.commit()
        except Exception:
            pass
        # 反馈闭环:存量库 qa_trace/qa_trace_archive 幂等补 comment 列(点踩纠错文本)
        for tbl in ("qa_trace", "qa_trace_archive"):
            try:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN comment TEXT DEFAULT ''")
                c.commit()
            except Exception:
                pass
        # 启动时把 sqlite 里的 chunk 元信息载入内存索引映射（向量不持久化，简化骨架）
        for row in c.execute("SELECT chunk_id, doc_id, version, dept, text, page, section, image_id FROM chunk"):
            self._meta[row["chunk_id"]] = dict(row)
        # 向量持久化重载：重启不丢索引（memory 后端也必须满足"派生数据可恢复"）
        # embed_ver 不匹配的缓存直接失效——换 embedding 模型后旧向量空间不可混用
        n_vec = 0
        for row in c.execute("SELECT chunk_id, embed_ver, dim, vec FROM vec_cache"):
            if row["dim"] != self.dim:
                continue
            arr = np.frombuffer(row["vec"], dtype=np.float32)
            if arr.size == self.dim:
                self._vecs[row["chunk_id"]] = arr.copy()
                n_vec += 1
        if n_vec:
            import logging
            logging.getLogger("rag").info(
                "vec_cache_reloaded", extra={"count": n_vec})
        # BM25 稀疏索引：与向量同源重建（派生索引，从 chunk 表可恢复）
        from app.retrieval import BM25Index
        self._bm25 = BM25Index()
        for cid, meta in self._meta.items():
            self._bm25.add(cid, meta["text"])

    def _rebuild_bm25(self) -> None:
        from app.retrieval import BM25Index
        self._bm25 = BM25Index()
        for cid, meta in self._meta.items():
            self._bm25.add(cid, meta["text"])

    def _visible_ids(self, user) -> set[str]:
        """版本指针 + 部门/ACL 过滤后的可见 chunk 集（双路召回共用的候选池）。"""
        user_depts = set(user.dept)
        user_acl = set(user.acl)
        visible = set()
        for cid, meta in self._meta.items():
            if meta["version"] != self.get_current_version(meta["doc_id"]):
                continue
            chunk_dept = set(json.loads(meta.get("dept") or "[]"))
            dept_ok = bool(user_depts & chunk_dept)
            acl_ok = meta["doc_id"] in user_acl
            if (user_depts or user_acl) and not (dept_ok or acl_ok):
                continue
            if not (user_depts or user_acl) and chunk_dept:
                continue
            visible.add(cid)
        return visible

    def save_document(self, doc_id, title, dept, file_hash, version, chunker_ver,
                      embed_model_ver, chunks):
        with self._lock:
            c = self._conn
            now = datetime.now().isoformat()
            c.execute("INSERT OR IGNORE INTO doc VALUES (?,?,?,?,?,?,?)",
                      (doc_id, 0, "building", title, json.dumps(dept, ensure_ascii=False),
                       file_hash, now))
            c.execute("INSERT OR REPLACE INTO doc_version VALUES (?,?,?,?,?,?)",
                      (doc_id, version, chunker_ver, embed_model_ver, file_hash, "building"))
            for ch in chunks:
                cid = ch["chunk_id"]
                c.execute("INSERT OR REPLACE INTO chunk VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                    cid, doc_id, version, ch["seq"], ch["chunk_hash"], ch["text"],
                    ch.get("page", 0), ch.get("section", ""),
                    json.dumps(dept, ensure_ascii=False), ch.get("parent_id", ""),
                    ch.get("image_id", "")))
                self._meta[cid] = {
                    "chunk_id": cid, "doc_id": doc_id, "version": version,
                    "dept": json.dumps(dept, ensure_ascii=False), "text": ch["text"],
                    "page": ch.get("page", 0), "section": ch.get("section", ""),
                    "title": title,
                }
                self._vecs[cid] = np.asarray(ch["dense"], dtype=np.float32)
                # 向量持久化：重启不丢（blob 存储，幂等覆盖；embed_ver 变更时旧缓存失效）
                c.execute("INSERT OR REPLACE INTO vec_cache VALUES (?,?,?,?)",
                          (cid, embed_model_ver, self.dim,
                           np.asarray(ch["dense"], dtype=np.float32).tobytes()))
                # BM25 稀疏索引同步（同 chunk_id 幂等：先移除旧 token 再加新）
                if self._bm25 is not None:
                    self._bm25.remove(cid)
                    self._bm25.add(cid, ch["text"])
            # outbox：与生产实现同构，同事务落库。
            # P0 无异步 worker 消费，但必须落库——否则降级模式无法演练双写一致性，
            # 且从 memory 切到 mysql_milvus 时行为会突变（四档模式必须行为一致）。
            c.execute("INSERT OR IGNORE INTO outbox VALUES (?,?,?,?,?,?)",
                      (f"{doc_id}:v{version}:index", "index_document",
                       json.dumps({"doc_id": doc_id, "version": version}, ensure_ascii=False),
                       "pending", 0, now))
            c.commit()

    def get_current_version(self, doc_id):
        row = self._conn.execute(
            "SELECT current_version FROM doc WHERE doc_id=?", (doc_id,)).fetchone()
        return row[0] if row else None

    def set_current_version(self, doc_id, version):
        with self._lock:
            # 一个事务内：切换指针 + 标记文档 active + 旧版 archived
            c = self._conn
            c.execute("UPDATE doc SET current_version=?, status='active' WHERE doc_id=?",
                      (version, doc_id))
            c.execute("UPDATE doc_version SET status='archived' WHERE doc_id=? AND version<?",
                      (doc_id, version))
            c.execute("UPDATE doc_version SET status='active' WHERE doc_id=? AND version=?",
                      (doc_id, version))
            c.commit()

    def search(self, query_vec, top_k, user, trace_id, query_text: str = ""):
        """dense 单路（向后兼容）。检索编排统一走 search_hybrid。"""
        with self._lock:
            q = np.asarray(query_vec, dtype=np.float32)
            allowed = self._visible_ids(user)
            candidates = []
            for cid in allowed:
                meta = self._meta.get(cid)
                vec = self._vecs.get(cid)
                if meta is None or vec is None:
                    continue
                score = float(np.dot(q, vec) / (np.linalg.norm(q) * np.linalg.norm(vec) + 1e-9))
                candidates.append((score, cid, meta))
            candidates.sort(key=lambda x: x[0], reverse=True)
            hits = []
            for score, cid, meta in candidates[:top_k]:
                hits.append(self._to_hit(score, cid, meta))
            return hits

    def search_hybrid(self, query: str, query_vec, top_k, user, trace_id,
                      dense_k: int = 20, sparse_k: int = 20) -> dict:
        """双路召回 + RRF 融合（P1 核心）。

        返回 {"hits": [...], "dense": [...], "sparse": [...]}——两路原始证据
        一并返回，供 trace 五层归因 L1 记录（哪路命中了 gold chunk 一眼可查）。
        """
        from app.retrieval import rrf_fuse
        with self._lock:
            allowed = self._visible_ids(user)
            # dense 路
            q = np.asarray(query_vec, dtype=np.float32)
            dcands = []
            for cid in allowed:
                meta = self._meta.get(cid)
                vec = self._vecs.get(cid)
                if meta is None or vec is None:
                    continue
                score = float(np.dot(q, vec) / (np.linalg.norm(q) * np.linalg.norm(vec) + 1e-9))
                dcands.append((score, cid, meta))
            dcands.sort(key=lambda x: x[0], reverse=True)
            dense_hits = [self._to_hit(s, c, m) for s, c, m in dcands[:dense_k]]
            # sparse 路（BM25，作用于同一可见候选池）
            sparse_hits = []
            if self._bm25 is not None and query:
                for cid, s in self._bm25.search(query, sparse_k, allowed_ids=allowed):
                    meta = self._meta.get(cid)
                    if meta is not None:
                        sparse_hits.append(self._to_hit(round(s, 4), cid, meta))
            fused = rrf_fuse(dense_hits, sparse_hits, top_k)
            return {"hits": fused, "dense": dense_hits, "sparse": sparse_hits}

    def _to_hit(self, score, cid, meta) -> ChunkHit:
        return ChunkHit(
            chunk_id=cid, doc_id=meta["doc_id"], text=meta["text"],
            score=round(score, 4), page=meta.get("page", 0),
            section=meta.get("section", ""),
            source_doc=meta.get("title", meta["doc_id"]),
            image_id=meta.get("image_id", ""),
        )

    def save_trace(self, trace):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO qa_trace "
                "(trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,"
                "latency_breakdown,cost) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                    trace.trace_id, trace.user_id, json.dumps(trace.dept, ensure_ascii=False),
                    trace.query, trace.ts.isoformat(), json.dumps(trace.stages, ensure_ascii=False),
                    trace.answer, trace.feedback, trace.comment,
                    json.dumps(trace.latency_breakdown), json.dumps(trace.cost)))
            self._conn.commit()

    def get_trace(self, trace_id):
        row = self._conn.execute(
            "SELECT * FROM qa_trace WHERE trace_id=?", (trace_id,)).fetchone()
        if not row:
            return None
        return TraceRecord(
            trace_id=row["trace_id"], user_id=row["user_id"],
            dept=json.loads(row["dept"]), query=row["query"],
            ts=datetime.fromisoformat(row["ts"]), stages=json.loads(row["stages"]),
            answer=row["answer"], feedback=row["feedback"],
            comment=row["comment"] or "",
            latency_breakdown=json.loads(row["latency_breakdown"] or "{}"),
            cost=json.loads(row["cost"] or "{}"),
        )

    def enqueue(self, event_id, event_type, payload):
        with self._lock:
            self._conn.execute("INSERT OR IGNORE INTO outbox VALUES (?,?,?,?,?,?)",
                               (event_id, event_type, json.dumps(payload, ensure_ascii=False),
                                "pending", 0, datetime.now().isoformat()))
            self._conn.commit()

    def list_docs(self):
        rows = self._conn.execute(
            "SELECT doc_id, current_version, status, title, dept FROM doc").fetchall()
        return [{"doc_id": r["doc_id"], "current_version": r["current_version"],
                 "status": r["status"], "title": r["title"],
                 "dept": json.loads(r["dept"] or "[]")} for r in rows]

    def delete_doc(self, doc_id: str):
        with self._lock:
            c = self._conn
            row = c.execute("SELECT title FROM doc WHERE doc_id=?", (doc_id,)).fetchone()
            if not row:
                return None
            cids = [r["chunk_id"] for r in
                    c.execute("SELECT chunk_id FROM chunk WHERE doc_id=?", (doc_id,)).fetchall()]
            c.execute("DELETE FROM chunk WHERE doc_id=?", (doc_id,))
            c.execute("DELETE FROM doc_version WHERE doc_id=?", (doc_id,))
            for cid in cids:
                c.execute("DELETE FROM vec_cache WHERE chunk_id=?", (cid,))
            c.execute("DELETE FROM doc WHERE doc_id=?", (doc_id,))
            # 删除事件落 outbox：与生产实现同构（审计 + 未来跨存储清理）
            c.execute("INSERT OR IGNORE INTO outbox VALUES (?,?,?,?,?,?)",
                      (f"{doc_id}:delete", "delete_document",
                       json.dumps({"doc_id": doc_id}, ensure_ascii=False),
                       "pending", 0, datetime.now().isoformat()))
            c.commit()
            for cid in cids:
                self._meta.pop(cid, None)
                self._vecs.pop(cid, None)
                if self._bm25 is not None:
                    self._bm25.remove(cid)
            return {"doc_id": doc_id, "title": row["title"],
                    "chunks_removed": len(cids)}

    def update_doc_dept(self, doc_id: str, dept: list[str]) -> bool:
        with self._lock:
            c = self._conn
            if not c.execute("SELECT 1 FROM doc WHERE doc_id=?", (doc_id,)).fetchone():
                return False
            dept_json = json.dumps(dept, ensure_ascii=False)
            c.execute("UPDATE doc SET dept=? WHERE doc_id=?", (dept_json, doc_id))
            c.execute("UPDATE chunk SET dept=? WHERE doc_id=?", (dept_json, doc_id))
            c.commit()
            for meta in self._meta.values():
                if meta["doc_id"] == doc_id:
                    meta["dept"] = dept_json
            return True

    def set_feedback(self, trace_id, feedback, comment=""):
        with self._lock:
            # comment 只在传入非空时覆盖，避免点赞/重复点踩把已有纠错文本冲掉
            if comment:
                cur = self._conn.execute(
                    "UPDATE qa_trace SET feedback=?, comment=? WHERE trace_id=?",
                    (feedback, comment, trace_id))
            else:
                cur = self._conn.execute(
                    "UPDATE qa_trace SET feedback=? WHERE trace_id=?", (feedback, trace_id))
            self._conn.commit()
            return cur.rowcount > 0

    def list_bad_cases(self, limit=100):
        rows = self._conn.execute(
            "SELECT trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,cost "
            "FROM qa_trace WHERE feedback IN ('bad','wrong','irrelevant') "
            "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [{"trace_id": r["trace_id"], "user_id": r["user_id"],
                 "dept": json.loads(r["dept"] or "[]"), "query": r["query"],
                 "ts": r["ts"], "answer": r["answer"], "feedback": r["feedback"],
                 "comment": r["comment"] or "",
                 "stages": json.loads(r["stages"] or "{}"),
                 "cost": json.loads(r["cost"] or "{}")} for r in rows]

    def mark_doc_failed(self, doc_id: str, version: int, reason: str = "") -> None:
        """失败态落库:version/doc 置 failed,取消该版本未投递的 outbox 事件。

        只在版本尚未 active 时才置 failed——已 active 的文档不受补偿逻辑影响。
        """
        with self._lock:
            self._conn.execute(
                "UPDATE doc_version SET status='failed' WHERE doc_id=? AND version=?",
                (doc_id, version))
            cur = self._conn.execute(
                "SELECT current_version, status FROM doc WHERE doc_id=?", (doc_id,))
            row = cur.fetchone()
            if row and row["status"] != "active":
                self._conn.execute(
                    "UPDATE doc SET status='failed' WHERE doc_id=?", (doc_id,))
            self._conn.execute(
                "UPDATE outbox SET status='cancelled' WHERE status='pending'"
                " AND json_extract(payload, '$.doc_id')=? AND json_extract(payload, '$.version')=?",
                (doc_id, version))
            self._conn.commit()

    def archive_traces(self, days: int) -> int:
        """trace 保留期治理：超期记录搬 qa_trace_archive 后删除(不丢数据)。"""
        from datetime import timedelta
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """INSERT OR IGNORE INTO qa_trace_archive
                   (trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,
                    latency_breakdown,cost,archived_at)
                   SELECT trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,
                          latency_breakdown,cost, ?
                   FROM qa_trace WHERE ts < ?""",
                (datetime.now().isoformat(), cutoff))
            cur = self._conn.execute("DELETE FROM qa_trace WHERE ts < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount

    def append_chat_message(self, session_id, user_id, role, query="", answer="", trace_id=""):
        with self._lock:
            self._conn.execute(
                "INSERT INTO chat_message (session_id,user_id,role,query,answer,trace_id,ts) "
                "VALUES (?,?,?,?,?,?,?)",
                (session_id, user_id, role, query, answer, trace_id,
                 datetime.now().isoformat()))
            self._conn.commit()

    def get_chat_history(self, session_id, user_id, limit=6):
        rows = self._conn.execute(
            "SELECT role,query,answer,trace_id,ts FROM chat_message "
            "WHERE session_id=? AND user_id=? ORDER BY id DESC LIMIT ?",
            (session_id, user_id, limit)).fetchall()
        rows.reverse()   # 取最近 N 条后反转为旧→新，供改写器按时间序读
        return [dict(r) for r in rows]

    def list_sessions(self, user_id, limit=50, q="", page=1, page_size=20):
        """历史会话列表：最后活跃倒序 + 内容搜索 + 服务端分页。

        q 搜索会话内全部提问/回答文本（LIKE），任一条命中则整个会话入选。
        返回 {sessions, total, page, page_size}；兼容旧调用（不传分页=取 limit 条）。
        """
        # 内存聚合（该用户全部会话）→ 过滤 → 排序 → 切片。当前量级（单用户会话数
        # 远小于分页库收益点）选简单正确的实现；会话数破千再考虑 SQL 窗口函数。
        rows = self._conn.execute(
            """SELECT session_id, MIN(ts) AS started, MAX(ts) AS last_active,
                      COUNT(*) AS msgs,
                      (SELECT query FROM chat_message m2
                       WHERE m2.session_id = m.session_id AND m2.user_id = m.user_id
                         AND query != '' ORDER BY id LIMIT 1) AS title
               FROM chat_message m WHERE user_id=?
               GROUP BY session_id ORDER BY MAX(ts) DESC""",
            (user_id,)).fetchall()
        all_rows = [{"session_id": r["session_id"], "title": (r["title"] or "(无文字)")[:40],
                     "started": r["started"], "last_active": r["last_active"],
                     "msgs": r["msgs"]} for r in rows]
        if q:
            needle = q.lower()
            hit_sids = {r["session_id"] for r in self._conn.execute(
                "SELECT DISTINCT session_id FROM chat_message "
                "WHERE user_id=? AND (query LIKE ? OR answer LIKE ?)",
                (user_id, f"%{q}%", f"%{q}%")).fetchall()}
            # 标题（首问）也参与匹配；LIKE 大小写敏感性由存储引擎决定，统一 lower 双保险
            all_rows = [x for x in all_rows
                        if x["session_id"] in hit_sids or needle in x["title"].lower()]
        total = len(all_rows)
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))
        start = (page - 1) * page_size
        return {"sessions": all_rows[start:start + page_size],
                "total": total, "page": page, "page_size": page_size}

    def get_session_messages(self, session_id, user_id, limit=200):
        """恢复会话：按消息序返回双条成组数据（含 trace 元数据，供前端反馈/归因）。"""
        rows = self._conn.execute(
            """SELECT m.role, m.query, m.answer, m.trace_id, m.ts,
                      t.feedback, t.comment, t.latency_breakdown, t.cost
               FROM chat_message m LEFT JOIN qa_trace t ON m.trace_id = t.trace_id
               WHERE m.session_id=? AND m.user_id=? ORDER BY m.id ASC LIMIT ?""",
            (session_id, user_id, limit)).fetchall()
        # 与 MySQL 版同形：latency_breakdown → latency_ms（前端不感知后端差异）
        return [{"role": r["role"], "query": r["query"], "answer": r["answer"],
                 "trace_id": r["trace_id"], "ts": r["ts"],
                 "feedback": r["feedback"], "comment": r["comment"],
                 "latency_ms": json.loads(r["latency_breakdown"] or "{}"),
                 "cost": json.loads(r["cost"] or "{}")}
                for r in rows]

    def metrics_aggregate(self) -> dict:
        """SQL 聚合代替全表扫描;阶段分位数取最近 5000 条(ts 索引截断)。"""
        with self._lock:
            total, bad, tokens = self._conn.execute(
                """SELECT COUNT(*),
                          SUM(CASE WHEN feedback IN ('bad','wrong','irrelevant')
                               THEN 1 ELSE 0 END),
                          COALESCE(SUM(json_extract(cost, '$.total_tokens')), 0)
                   FROM qa_trace""").fetchone()
            if not total:
                return {"total": 0, "bad_cases": 0, "total_tokens": 0, "stages_ms": {}}
            rows = self._conn.execute(
                """SELECT latency_breakdown FROM qa_trace
                   ORDER BY ts DESC LIMIT 5000""").fetchall()
        stages_ms = {}
        for r in rows:
            try:
                lat = json.loads(r["latency_breakdown"] or "{}")
            except Exception:
                continue
            for k, v in lat.items():
                stages_ms.setdefault(k, []).append(float(v))
        stages = {}
        for k, vals in stages_ms.items():
            vals.sort()
            stages[k] = {"p50": vals[len(vals) // 2],
                         "p99": vals[min(len(vals) - 1, int(len(vals) * 0.99))],
                         "samples": len(vals)}
        return {"total": total, "bad_cases": bad or 0,
                "total_tokens": int(tokens or 0), "stages_ms": stages}


# ============================================================
# mysql_milvus 实现：生产路径（真相源 MySQL + 派生索引 Milvus）
# ============================================================
def _dept_to_pipe(dept) -> str:
    """dept 转分隔符字符串 |d1|d2|：Milvus VARCHAR 过滤用 like 交集。

    入参兼容：JSON 字符串（MySQL 取出）/ list（直接传入）。
    MySQL 侧继续存 JSON 数组（真相源），仅 Milvus 冗余副本转 pipe 格式。
    """
    if isinstance(dept, str):
        try:
            dept = json.loads(dept or "[]")
        except Exception:
            dept = [dept] if dept else []
    if not isinstance(dept, list):
        dept = [str(dept)] if dept else []
    return "|" + "|".join(str(d) for d in dept) + "|" if dept else "|"


class _MySQLPool:
    """极简 MySQL 连接池(纯标准库,零新依赖)。

    - 预建 pool_size 条连接,LIFO 复用(热连接优先)
    - 借出时 ping 活检,坏连接重造;池耗尽时新建临时连接不阻塞业务
    - 归还时活检出坏连接则丢弃重造,保证池内常驻连接健康
    """

    def __init__(self, connect_fn, pool_size: int = 4):
        import queue
        self._connect_fn = connect_fn
        self._pool = queue.LifoQueue(maxsize=pool_size)
        for _ in range(pool_size):
            self._pool.put(self._new_conn())

    def _new_conn(self):
        return self._connect_fn()

    def acquire(self, timeout: float = 10.0):
        try:
            conn = self._pool.get(timeout=timeout)
        except Exception:
            return self._new_conn()   # 池耗尽:临时连接兜底,不阻塞业务
        try:
            conn.ping(reconnect=True)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = self._new_conn()
        return conn

    def release(self, conn) -> None:
        try:
            conn.ping(reconnect=True)
            self._pool.put(conn, block=False)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            try:
                self._pool.put(self._new_conn(), block=False)
            except Exception:
                pass   # 池满:丢弃,下次 acquire 走临时连接路径


class MySQLMilvusStore(BaseStore):
    def __init__(self, settings):
        self.s = settings
        import pymysql
        from pymilvus import MilvusClient

        def _connect():
            return pymysql.connect(
                host=settings.mysql_host, port=settings.mysql_port,
                user=settings.mysql_user, password=settings.mysql_password,
                database=settings.mysql_db, charset="utf8mb4", autocommit=False)

        self._mysql_pool = _MySQLPool(
            _connect, pool_size=max(2, int(getattr(settings, "mysql_pool_size", 4))))
        self.milvus = MilvusClient(uri=settings.milvus_uri)
        self.collection = settings.milvus_alias   # 应用只认 alias
        # BM25 关键词路(方案 A):内存索引,真相源 MySQL 加载,写删同步维护。
        # 千 chunk 量级毫秒级;百万级时按方案 6 切换阈值升级 Milvus SPARSE 字段。
        from app.retrieval import BM25Index
        self._bm25 = BM25Index()
        self._bm25_lock = threading.RLock()
        self._ensure_trace_schema()
        self._bm25_load_from_mysql()

    def _ensure_trace_schema(self):
        """幂等补建 trace 优化结构:归档表 + ts/feedback 索引(存量库直接受益)。"""
        conn = self._mysql_pool.acquire()
        try:
            cur = conn.cursor()
            cur.execute("""CREATE TABLE IF NOT EXISTS qa_trace_archive (
                trace_id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(64), dept TEXT,
                query MEDIUMTEXT, ts DATETIME, stages JSON, answer MEDIUMTEXT,
                feedback VARCHAR(16), comment TEXT, latency_breakdown JSON, cost JSON,
                archived_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
            try:
                cur.execute("ALTER TABLE qa_trace ADD INDEX idx_qa_trace_ts (ts)")
            except Exception:
                pass   # 1061 已存在
            try:
                cur.execute("ALTER TABLE qa_trace ADD INDEX idx_qa_trace_fb (feedback)")
            except Exception:
                pass
            # 反馈闭环:存量 qa_trace 幂等补 comment 列(点踩纠错文本;1060 已存在则吞掉)
            try:
                cur.execute("ALTER TABLE qa_trace ADD COLUMN comment TEXT")
            except Exception:
                pass
            # 多轮改写:会话消息表(session_id+user_id 绑定,查询改写器读最近 N 轮)
            # collation 红线:本表与 JOIN 对象 qa_trace 必须一致,否则 '=' 报 1267。
            # 存量 qa_trace 是库默认(utf8mb4_0900_ai_ci,init_db 建表未显式指定),
            # 故本表建表/迁移都向 0900_ai_ci 对齐——先查 qa_trace 实际 collation 动态跟随。
            cur.execute("""CREATE TABLE IF NOT EXISTS chat_message (
                id BIGINT AUTO_INCREMENT PRIMARY KEY, session_id VARCHAR(64) NOT NULL,
                user_id VARCHAR(64) NOT NULL, role VARCHAR(16), query MEDIUMTEXT,
                answer MEDIUMTEXT, trace_id VARCHAR(64),
                ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_chat_msg_sid (session_id, id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            try:
                cur.execute("ALTER TABLE chat_message ADD INDEX idx_chat_msg_user (user_id, id)")
            except Exception:
                pass   # 1061 已存在
            # 动态对齐:读 qa_trace 的 collation,本表不一致则 CONVERT 过去(两表同源即可 JOIN)
            cur.execute("""SELECT TABLE_COLLATION FROM information_schema.TABLES
                           WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='qa_trace'""")
            _row = cur.fetchone()
            _qc = _row[0] if _row and _row[0] else "utf8mb4_0900_ai_ci"
            cur.execute("""SELECT TABLE_COLLATION FROM information_schema.TABLES
                           WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='chat_message'""")
            _row2 = cur.fetchone()
            if _row2 and _row2[0] and _row2[0] != _qc:
                cur.execute(f"ALTER TABLE chat_message CONVERT TO CHARACTER SET utf8mb4 "
                            f"COLLATE {_qc}")
            # P2 图片双通道:存量 chunk 表幂等补 image_id 列(1060 已存在则吞掉)
            try:
                cur.execute("ALTER TABLE chunk ADD COLUMN image_id VARCHAR(80) DEFAULT ''")
            except Exception:
                pass
            # 身份档案:app_user + org_unit(钉钉授权模块,app/identity_store.py)
            from app.identity_store import ensure_tables_mysql
            ensure_tables_mysql(self)
            conn.commit()
            cur.close()
        finally:
            self._mysql_pool.release(conn)

    def _bm25_load_from_mysql(self):
        """启动时从真相源加载 active 版本 chunk 进 BM25 索引(与 Milvus 同源可重建)。"""
        with self._mysql_cursor_ctx() as cur:
            cur.execute("""SELECT c.chunk_id, c.text FROM chunk c
                JOIN doc d ON c.doc_id=d.doc_id
                WHERE d.status='active' AND c.version=d.current_version""")
            rows = cur.fetchall()
        with self._bm25_lock:
            for cid, text in rows:
                self._bm25.add(cid, text or "")

    # ---------------- 线程安全 MySQL 访问 ----------------
    # FastAPI sync 端点跑线程池：多线程共用一条 pymysql 连接会导致
    # "Packet sequence number wrong" → 连接报废 → 全站 500（真实故障复现过）。
    # 修复：锁串行化 + 断线 ping 重连 + 事务型操作统一走 mysql_txn。
    def mysql_txn(self, fn):
        """事务型操作统一入口：池借连接 + 提交/回滚 + 归还。
        fn(cursor, conn) 在连接内执行（需事务级多语句时用 conn），异常回滚并重抛。"""
        conn = self._mysql_pool.acquire()
        cur = conn.cursor()
        try:
            result = fn(cur, conn)
            conn.commit()
            return result
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass
            self._mysql_pool.release(conn)

    def _mysql_cursor_ctx(self):
        """线程安全游标上下文：进锁 + ping 重连 + 提交/回滚 + 出锁关闭。

        FastAPI sync 端点跑线程池——多线程共用一条 pymysql 连接会
        "Packet sequence number wrong" → 连接报废 → 全站 500（已复现）。
        """
        return MySQLMilvusStore._SafeCursor(self)

    class _SafeCursor:
        """池化游标上下文:借连接 -> 用 -> 事务收尾 -> 还连接。"""

        def __init__(self, store, conn=None):
            self.store = store
            self._preborrowed = conn   # 事务复用:外部已借出的连接,退出时只还游标不还连接
        def __enter__(self):
            self.conn = self._preborrowed or self.store._mysql_pool.acquire()
            self.cur = self.conn.cursor()
            return self.cur
        def __exit__(self, exc_type, exc, tb):
            try:
                if exc_type is None:
                    self.conn.commit()
                else:
                    try:
                        self.conn.rollback()
                    except Exception:
                        pass
                self.cur.close()
            finally:
                if not self._preborrowed:
                    self.store._mysql_pool.release(self.conn)
            return False

    def save_document(self, doc_id, title, dept, file_hash, version, chunker_ver,
                      embed_model_ver, chunks):
        with self._mysql_cursor_ctx() as cur:
            now = datetime.now()
            cur.execute("""INSERT IGNORE INTO doc
                (doc_id,current_version,status,title,dept,file_hash,created_at)
                VALUES (%s,0,'building',%s,%s,%s,%s)""",
                (doc_id, title, json.dumps(dept, ensure_ascii=False), file_hash, now))
            cur.execute("""INSERT INTO doc_version
                (doc_id,version,chunker_ver,embed_model_ver,file_hash,status,created_at)
                VALUES (%s,%s,%s,%s,%s,'building',%s)
                ON DUPLICATE KEY UPDATE status='building'""",
                (doc_id, version, chunker_ver, embed_model_ver, file_hash, now))
            for ch in chunks:
                cur.execute("""INSERT INTO chunk
                    (chunk_id,doc_id,version,seq,chunk_hash,text,page,section,dept,parent_id,image_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE chunk_hash=VALUES(chunk_hash),text=VALUES(text),
                    image_id=VALUES(image_id)""",
                    (ch["chunk_id"], doc_id, version, ch["seq"], ch["chunk_hash"],
                     ch["text"], ch.get("page", 0), ch.get("section", ""),
                     json.dumps(dept, ensure_ascii=False), ch.get("parent_id", ""),
                     ch.get("image_id", "")))
            # outbox：DB 提交后由 worker 投递到 Milvus，幂等 upsert
            self.enqueue(f"{doc_id}:v{version}:index", "index_document",
                         {"doc_id": doc_id, "version": version})
    
    def append_image_chunk(self, doc_id: str, version: int, ch: dict) -> None:
        """图片描述 chunk 异步追加(文字部分已 active,不动版本指针)。

        MySQL upsert(chunk_id 幂等) + Milvus upsert 同 id(向量空间同一 collection)。
        失败只记日志不抛——后台任务,下次重新入库该文档可补。
        """
        import logging
        _log = logging.getLogger("rag")
        try:
            with self._mysql_cursor_ctx() as cur:
                cur.execute("""INSERT INTO chunk
                    (chunk_id,doc_id,version,seq,chunk_hash,text,page,section,dept,parent_id,image_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE chunk_hash=VALUES(chunk_hash),text=VALUES(text),
                    image_id=VALUES(image_id)""",
                    (ch["chunk_id"], doc_id, version, ch["seq"], ch["chunk_hash"],
                     ch["text"], ch.get("page", 0), ch.get("section", ""),
                     json.dumps(ch.get("dept", []), ensure_ascii=False),
                     ch.get("parent_id", ""), ch.get("image_id", "")))
            if hasattr(self, "milvus") and self.milvus is not None:
                self.milvus.upsert(collection_name=self.collection, data=[{
                    "chunk_id": ch["chunk_id"], "doc_id": doc_id,
                    "version": version, "text": ch["text"],
                    "dept": _dept_to_pipe(json.dumps(ch.get("dept", []),
                                                     ensure_ascii=False)),
                    "dense": ch["dense"],
                    "page": ch.get("page", 0), "section": ch.get("section", ""),
                }])
            # BM25 sparse 路同步维护(否则图片描述走 BM25 召不回)
            with self._bm25_lock:
                self._bm25.remove(ch["chunk_id"])
                self._bm25.add(ch["chunk_id"], ch["text"] or "")
            _log.info("image_chunk_appended", extra={"doc_id": doc_id,
                                                     "chunk_id": ch["chunk_id"]})
        except Exception as e:
            _log.error("image_chunk_append_failed", extra={"doc_id": doc_id,
                                                           "reason": str(e)[:200]})

    def sync_chunks_to_milvus(self, doc_id: str, version: int):
        """由 worker 调用：从 MySQL 读 chunk 原文 → embed → upsert Milvus。
        真实项目应异步消费 outbox；P0 同步执行便于验证。

        dept 格式：|d1|d2| 分隔符字符串（Milvus VARCHAR 无数组类型，
        过滤用 like "%|dept_x|%" 实现数组交集语义，见 _access_clause）
        """
        from app.embedding import get_embedder
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT chunk_id,doc_id,version,dept,text,page,section FROM chunk "
                        "WHERE doc_id=%s AND version=%s", (doc_id, version))
            rows = cur.fetchall()
        emb = get_embedder()
        vectors = emb.embed([r[4] for r in rows])
        entities = [{
            "chunk_id": r[0], "doc_id": r[1], "version": r[2],
            "dept": _dept_to_pipe(r[3]),
            "dense": vectors[i], "page": r[5] or 0, "section": r[6] or "",
            "text": r[4],
        } for i, r in enumerate(rows)]
        if entities:
            self.milvus.upsert(collection_name=self.collection, data=entities)
        # BM25 同步维护(方案 A):chunk_id 幂等——先 remove 再 add
        with self._bm25_lock:
            for r in rows:
                self._bm25.remove(r[0])
                self._bm25.add(r[0], r[4] or "")

    def get_current_version(self, doc_id):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT current_version FROM doc WHERE doc_id=%s", (doc_id,))
            row = cur.fetchone()
            return row[0] if row else None

    def set_current_version(self, doc_id, version):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("UPDATE doc SET current_version=%s,status='active' WHERE doc_id=%s",
                        (version, doc_id))
            cur.execute("UPDATE doc_version SET status='archived' WHERE doc_id=%s AND version<%s",
                        (doc_id, version))
            cur.execute("UPDATE doc_version SET status='active' WHERE doc_id=%s AND version=%s",
                        (doc_id, version))
    
    def search(self, query_vec, top_k, user, trace_id):
        user_depts = set(user.dept)
        user_acl = set(user.acl)   # 文档级授权按 doc_id 匹配，与部门是两个维度
        # 部门交集 或 文档 ACL 命中（Milvus expr；dept 为 |d1|d2| 格式，like 实现交集）
        access_clause = ""
        if user_depts or user_acl:
            parts = []
            if user_depts:
                # 任一部门命中即可见：or 连接多个 like
                likes = " or ".join(
                    f'dept like "%|{d}|%"' for d in user_depts)
                parts.append(f"({likes})")
            if user_acl:
                aids = ",".join(json.dumps(a, ensure_ascii=False) for a in user_acl)
                parts.append(f"(doc_id in [{aids}])")
            access_clause = " && (" + " or ".join(parts) + ")"
        # 版本过滤用 current 指针：先取所有 active 文档的 current_version
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT doc_id,current_version FROM doc WHERE status='active'")
            version_map = {r[0]: r[1] for r in cur.fetchall()}
        if not version_map:
            return []
        ver_clause = " or ".join(
            f"(doc_id == {json.dumps(d)} && version == {v})" for d, v in version_map.items())
        expr = f"({ver_clause}){access_clause}"
        res = self.milvus.search(
            collection_name=self.collection, data=[query_vec], filter=expr,
            limit=top_k, output_fields=["chunk_id", "doc_id", "text", "page", "section", "dept"],
            search_params={"metric_type": "COSINE", "params": {"nprobe": 16}},
        )
        hits = []
        # image_id 不入 Milvus(collection schema 固定),命中后批量从 MySQL 补
        cid_map = {}
        if res[0]:
            with self._mysql_cursor_ctx() as cur:
                fmt = ",".join(["%s"] * len(res[0]))
                cur.execute(f"SELECT chunk_id,image_id FROM chunk "
                            f"WHERE chunk_id IN ({fmt})",
                            [row["entity"]["chunk_id"] for row in res[0]])
                cid_map = {r[0]: r[1] or "" for r in cur.fetchall()}
        for row in res[0]:
            ent = row["entity"]
            hits.append(ChunkHit(
                chunk_id=ent["chunk_id"], doc_id=ent["doc_id"], text=ent["text"],
                score=round(float(row["distance"]), 4), page=ent.get("page", 0),
                section=ent.get("section", ""), source_doc=ent["doc_id"],
                 image_id=cid_map.get(ent["chunk_id"], "")))
        return hits

    def search_hybrid(self, query: str, query_vec, top_k, user, trace_id,
                      dense_k: int = 20, sparse_k: int = 20) -> dict:
        """真双路召回(方案 A):Milvus dense 语义 + 内存 BM25 关键词 → RRF 融合。

        BM25 索引:启动时从真相源 MySQL 加载 active 版本,写删增量维护,
        与 Milvus 同源可重建;百万级按方案切换阈值升级 Milvus SPARSE。
        """
        from app.retrieval import rrf_fuse
        dense_hits = self.search(query_vec, dense_k, user, trace_id)
        with self._bm25_lock:
            bm_cands = self._bm25.search(query, max(sparse_k * 3, 60), allowed_ids=None)
        sparse_hits = self._bm25_access_filter(bm_cands, user, top_n=sparse_k)
        fused = rrf_fuse(dense_hits, sparse_hits, top_k)
        return {"hits": fused, "dense": dense_hits, "sparse": sparse_hits}

    def _bm25_access_filter(self, bm_cands, user, top_n: int):
        """BM25 候选按权限/版本过滤(与 Milvus expr 同语义),批量查原文,取 top_n。"""
        if not bm_cands:
            return []
        ids = [cid for cid, _ in bm_cands]
        fmt = ",".join(["%s"] * len(ids))
        with self._mysql_cursor_ctx() as cur:
            cur.execute(f"""SELECT c.chunk_id, c.dept, c.doc_id, c.text, c.page, c.section, c.image_id
                FROM chunk c JOIN doc d ON c.doc_id=d.doc_id
                WHERE c.chunk_id IN ({fmt})
                  AND d.status='active' AND c.version=d.current_version""", ids)
            rows = cur.fetchall()
        from app.schemas import ChunkHit
        acl = set(user.acl)
        depts = set(user.dept)
        out = []
        for cid, dept_json, doc_id, text, page, section, image_id in rows:
            cdepts = set(json.loads(dept_json or "[]"))
            doc_acl_hit = any(a in (f"doc:{doc_id}", doc_id, cid) for a in acl)
            if (depts & cdepts) or doc_acl_hit:
                score = next(s for c, s in bm_cands if c == cid)
                out.append((score, cid, doc_id, text, page, section, image_id or ""))
        out.sort(key=lambda x: -x[0])
        return [ChunkHit(chunk_id=cid, doc_id=doc_id, text=text,
                         score=round(float(s), 4), page=page or 0,
                         section=section or "", source_doc=doc_id, image_id=image_id)
                for s, cid, doc_id, text, page, section, image_id in out[:top_n]]

    def save_trace(self, trace):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("""INSERT INTO qa_trace
                (trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,latency_breakdown,cost)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE stages=VALUES(stages),answer=VALUES(answer),
                    feedback=VALUES(feedback),cost=VALUES(cost)""", (
                trace.trace_id, trace.user_id, json.dumps(trace.dept, ensure_ascii=False),
                trace.query, trace.ts, json.dumps(trace.stages, ensure_ascii=False),
                trace.answer, trace.feedback, trace.comment,
                json.dumps(trace.latency_breakdown), json.dumps(trace.cost)))
    
    def get_trace(self, trace_id):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT * FROM qa_trace WHERE trace_id=%s", (trace_id,))
            row = cur.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cur.description]
            d = dict(zip(cols, row))
        return TraceRecord(
            trace_id=d["trace_id"], user_id=d["user_id"], dept=json.loads(d["dept"]),
            query=d["query"], ts=d["ts"], stages=json.loads(d["stages"]),
            answer=d["answer"], feedback=d["feedback"], comment=d.get("comment") or "",
            latency_breakdown=json.loads(d["latency_breakdown"] or "{}"),
            cost=json.loads(d["cost"] or "{}"))

    def enqueue(self, event_id, event_type, payload):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("INSERT IGNORE INTO outbox VALUES (%s,%s,%s,'pending',0,%s)",
                        (event_id, event_type, json.dumps(payload, ensure_ascii=False),
                         datetime.now()))
        # 注意：不单独 commit，由调用方事务统一提交

    def list_docs(self):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT doc_id,current_version,status,title,dept FROM doc")
            rows = cur.fetchall()
        return [{"doc_id": r[0], "current_version": r[1], "status": r[2],
                 "title": r[3], "dept": json.loads(r[4] or "[]")} for r in rows]

    def delete_doc(self, doc_id: str):
        """删除文档:软删先行(消灭可见性窗口) → 事务硬删 → BM25/Milvus 清理。

        可见性窗口治理(P1):检索 ver_clause 每请求由 `WHERE status='active'`
        现查构建——先把 status 置 'deleted' 并提交,新请求的版本映射立即失去
        该 doc,Milvus 物理删除的最终一致窗口(标记删除+后台 compaction)不再
        可观测。软删后任一步失败,文档停留在 deleted 态:同样不可见,残留向量
        由 scripts/gc_vectors.py 例行清理(自愈,不阻断删除语义——以真相源为准)。
        """
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT title FROM doc WHERE doc_id=%s", (doc_id,))
            row = cur.fetchone()
            if not row:
                return None
            # ① 软删先行+提交:此后任何新请求都查不到该文档
            cur.execute("UPDATE doc SET status='deleted' "
                        "WHERE doc_id=%s AND status='active'", (doc_id,))
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT COUNT(*) FROM chunk WHERE doc_id=%s", (doc_id,))
            n = cur.fetchone()[0]
            # 先取 chunk_id 再删——删后查永远为空,BM25 会留幽灵词条
            cur.execute("SELECT chunk_id FROM chunk WHERE doc_id=%s", (doc_id,))
            del_cids = [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM chunk WHERE doc_id=%s", (doc_id,))
            cur.execute("DELETE FROM doc_version WHERE doc_id=%s", (doc_id,))
            cur.execute("DELETE FROM doc WHERE doc_id=%s", (doc_id,))
            self.enqueue(f"{doc_id}:delete", "delete_document", {"doc_id": doc_id})
        with self._bm25_lock:
            for cid in del_cids:
                self._bm25.remove(cid)
        # 派生索引清理失败不阻断（软删已保证不可见，gc_vectors/重建兜底）；如实记录
        try:
            self.milvus.delete(collection_name=self.collection,
                               filter=f"doc_id == '{doc_id}'")
        except Exception:
            import logging
            logging.getLogger("rag").warning(
                "milvus_delete_failed", extra={"doc_id": doc_id})
        return {"doc_id": doc_id, "title": row[0], "chunks_removed": n}

    def update_doc_dept(self, doc_id: str, dept: list[str]) -> bool:
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT 1 FROM doc WHERE doc_id=%s", (doc_id,))
            if not cur.fetchone():
                return False
            dept_json = json.dumps(dept, ensure_ascii=False)
            cur.execute("UPDATE doc SET dept=%s WHERE doc_id=%s", (dept_json, doc_id))
            cur.execute("UPDATE chunk SET dept=%s WHERE doc_id=%s", (dept_json, doc_id))
            # Milvus 里 dept 冗余副本已过期——落重建事件，对账/重建时以 MySQL 覆盖
            self.enqueue(f"{doc_id}:dept_repair", "index_document",
                         {"doc_id": doc_id, "reason": "dept_changed"})
        return True

    def set_feedback(self, trace_id, feedback, comment=""):
        with self._mysql_cursor_ctx() as cur:
            # comment 只在传入非空时覆盖，避免点赞/重复点踩把已有纠错文本冲掉
            if comment:
                cur.execute("UPDATE qa_trace SET feedback=%s, comment=%s WHERE trace_id=%s",
                            (feedback, comment, trace_id))
            else:
                cur.execute("UPDATE qa_trace SET feedback=%s WHERE trace_id=%s",
                            (feedback, trace_id))
            affected = cur.rowcount
        return affected > 0

    def list_bad_cases(self, limit=100):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("""SELECT trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,cost
                FROM qa_trace WHERE feedback IN ('bad','wrong','irrelevant')
                ORDER BY ts DESC LIMIT %s""", (limit,))
            rows = cur.fetchall()
        return [{"trace_id": r[0], "user_id": r[1], "dept": json.loads(r[2] or "[]"),
                 "query": r[3], "ts": str(r[4]), "stages": json.loads(r[5] or "{}"),
                 "answer": r[6], "feedback": r[7], "comment": r[8] or "",
                 "cost": json.loads(r[9] or "{}")}
                for r in rows]

    def metrics_aggregate(self) -> dict:
        """SQL 聚合代替全表扫描:计数/点踩/tokens 主表一次算;
        阶段分位数取最近 5000 条(ts 索引截断扫描,P99 反映近期)。"""
        with self._mysql_cursor_ctx() as cur:
            cur.execute("""SELECT COUNT(*),
                                  SUM(CASE WHEN feedback IN ('bad','wrong','irrelevant')
                                       THEN 1 ELSE 0 END),
                                  COALESCE(SUM(CAST(JSON_EXTRACT(cost, '$.total_tokens')
                                            AS UNSIGNED)), 0)
                           FROM qa_trace""")
            total, bad, tokens = cur.fetchone()
            if not total:
                return {"total": 0, "bad_cases": 0, "total_tokens": 0, "stages_ms": {}}
            cur.execute("""SELECT latency_breakdown FROM qa_trace
                           WHERE latency_breakdown IS NOT NULL
                           ORDER BY ts DESC LIMIT 5000""")
            rows = cur.fetchall()
        stages_ms = {}
        for r in rows:
            try:
                lat = json.loads(r[0] or "{}")
            except Exception:
                continue
            for k, v in lat.items():
                try:
                    stages_ms.setdefault(k, []).append(float(v))
                except (TypeError, ValueError):
                    continue
        stages = {}
        for k, vals in stages_ms.items():
            vals.sort()
            stages[k] = {"p50": round(vals[len(vals) // 2], 2),
                         "p99": round(vals[min(len(vals) - 1, int(len(vals) * 0.99))], 2),
                         "samples": len(vals)}
        return {"total": total, "bad_cases": bad or 0,
                "total_tokens": int(tokens or 0), "stages_ms": stages}

    def mark_doc_failed(self, doc_id: str, version: int, reason: str = "") -> None:
        """失败态落库(MySQL):version/doc 置 failed + 取消该版本 pending outbox。

        同一事务内完成;已 active 的文档不回置 failed(只影响本次构建)。
        """
        import json as _json
        with self._mysql_cursor_ctx() as cur:
            cur.execute(
                "UPDATE doc_version SET status='failed' WHERE doc_id=%s AND version=%s",
                (doc_id, version))
            cur.execute("SELECT status FROM doc WHERE doc_id=%s", (doc_id,))
            row = cur.fetchone()
            if row and (row[0] if isinstance(row, (tuple, list)) else row.get("status")) != "active":
                cur.execute("UPDATE doc SET status='failed' WHERE doc_id=%s", (doc_id,))
            cur.execute(
                """UPDATE outbox SET status='cancelled' WHERE status='pending'
                   AND JSON_UNQUOTE(JSON_EXTRACT(payload, '$.doc_id'))=%s
                   AND JSON_UNQUOTE(JSON_EXTRACT(payload, '$.version'))=%s""",
                (doc_id, str(version)))
            cur.execute(
                "INSERT IGNORE INTO outbox(event_id,payload,status,retry_count,created_at)"
                " VALUES (%s,%s,'pending',0,NOW())",
                ("fail-" + doc_id + "-" + str(version),
                 _json.dumps({"type": "doc_failed", "doc_id": doc_id,
                              "version": version, "reason": reason[:500]})))
        log = __import__("logging").getLogger("rag")
        log.warning("doc_marked_failed", extra={"doc_id": doc_id, "version": version,
                                                "reason": reason[:200]})

    def archive_traces(self, days: int) -> int:
        """超期 trace 先搬 qa_trace_archive 再删(同事务,可回溯不丢数据)。"""
        with self._mysql_cursor_ctx() as cur:
            cur.execute(
                """INSERT IGNORE INTO qa_trace_archive
                   (trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,
                    latency_breakdown,cost)
                   SELECT trace_id,user_id,dept,query,ts,stages,answer,feedback,comment,
                          latency_breakdown,cost
                   FROM qa_trace WHERE ts < DATE_SUB(NOW(), INTERVAL %s DAY)""", (days,))
            cur.execute("DELETE FROM qa_trace WHERE ts < DATE_SUB(NOW(), INTERVAL %s DAY)",
                        (days,))
            affected = cur.rowcount
        return affected

    def append_chat_message(self, session_id, user_id, role, query="", answer="", trace_id=""):
        with self._mysql_cursor_ctx() as cur:
            cur.execute(
                """INSERT INTO chat_message
                   (session_id,user_id,role,query,answer,trace_id) VALUES (%s,%s,%s,%s,%s,%s)""",
                (session_id, user_id, role, query, answer, trace_id))

    def get_chat_history(self, session_id, user_id, limit=6):
        with self._mysql_cursor_ctx() as cur:
            cur.execute(
                """SELECT role,query,answer,trace_id,ts FROM chat_message
                   WHERE session_id=%s AND user_id=%s ORDER BY id DESC LIMIT %s""",
                (session_id, user_id, limit))
            rows = cur.fetchall()
        rows = list(rows)
        rows.reverse()   # 取最近 N 条后反转为旧→新，供改写器按时间序读
        return [{"role": r[0], "query": r[1], "answer": r[2], "trace_id": r[3],
                 "ts": str(r[4])} for r in rows]

    def list_sessions(self, user_id, limit=50, q="", page=1, page_size=20):
        """历史会话列表：最后活跃倒序 + 内容搜索 + 服务端分页（语义同 memory 版）。"""
        with self._mysql_cursor_ctx() as cur:
            cur.execute(
                """SELECT session_id, MIN(ts) AS started, MAX(ts) AS last_active,
                          COUNT(*) AS msgs,
                          (SELECT query FROM chat_message m2
                           WHERE m2.session_id = m.session_id AND m2.user_id = m.user_id
                             AND m2.query != '' ORDER BY m2.id LIMIT 1) AS title
                   FROM chat_message m WHERE user_id=%s
                   GROUP BY session_id ORDER BY MAX(ts) DESC""", (user_id,))
            rows = cur.fetchall()
        all_rows = [{"session_id": r[0], "title": (r[4] or "(无文字)")[:40],
                     "started": str(r[1]), "last_active": str(r[2]), "msgs": r[3]}
                    for r in rows]
        if q:
            with self._mysql_cursor_ctx() as cur:
                cur.execute(
                    """SELECT DISTINCT session_id FROM chat_message
                       WHERE user_id=%s AND (query LIKE %s OR answer LIKE %s)""",
                    (user_id, f"%{q}%", f"%{q}%"))
                hit_sids = {r[0] for r in cur.fetchall()}
            all_rows = [x for x in all_rows
                        if x["session_id"] in hit_sids or q.lower() in x["title"].lower()]
        total = len(all_rows)
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))
        start = (page - 1) * page_size
        return {"sessions": all_rows[start:start + page_size],
                "total": total, "page": page, "page_size": page_size}

    def get_session_messages(self, session_id, user_id, limit=200):
        """恢复会话：按消息序返回（LEFT JOIN qa_trace 带回 feedback/成本/延迟）。"""
        with self._mysql_cursor_ctx() as cur:
            cur.execute(
                """SELECT m.role, m.query, m.answer, m.trace_id, m.ts,
                          t.feedback, t.comment, t.latency_breakdown, t.cost
                   FROM chat_message m LEFT JOIN qa_trace t ON m.trace_id = t.trace_id
                   WHERE m.session_id=%s AND m.user_id=%s ORDER BY m.id ASC LIMIT %s""",
                (session_id, user_id, limit))
            rows = cur.fetchall()
        out = []
        for r in rows:
            out.append({
                "role": r[0], "query": r[1], "answer": r[2], "trace_id": r[3],
                "ts": str(r[4]),
                "feedback": r[5], "comment": r[6],
                "latency_ms": json.loads(r[7] or "{}"),
                "cost": json.loads(r[8] or "{}"),
            })
        return out


_store: BaseStore | None = None


def get_store() -> BaseStore:
    global _store
    if _store is None:
        s = get_settings()
        if s.is_production_storage:
            store = MySQLMilvusStore(s)
            # P0：入库时同步把已落库的 chunk 灌进 Milvus（后续 P2 改为 outbox worker 异步）
            _store = store
        else:
            _store = MemoryStore(s.sqlite_path, s.embed_dim)
    return _store
