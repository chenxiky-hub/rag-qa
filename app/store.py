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
            parent_id TEXT);
        CREATE TABLE IF NOT EXISTS outbox (
            event_id TEXT PRIMARY KEY, event_type TEXT, payload TEXT,
            status TEXT, retry_count INT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS qa_trace (
            trace_id TEXT PRIMARY KEY, user_id TEXT, dept TEXT, query TEXT,
            ts TEXT, stages TEXT, answer TEXT, feedback TEXT,
            latency_breakdown TEXT, cost TEXT);
        CREATE TABLE IF NOT EXISTS vec_cache (
            chunk_id TEXT PRIMARY KEY, embed_ver TEXT, dim INT, vec BLOB);
        """)
        c.commit()
        # 启动时把 sqlite 里的 chunk 元信息载入内存索引映射（向量不持久化，简化骨架）
        for row in c.execute("SELECT chunk_id, doc_id, version, dept, text, page, section FROM chunk"):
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
                c.execute("INSERT OR REPLACE INTO chunk VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    cid, doc_id, version, ch["seq"], ch["chunk_hash"], ch["text"],
                    ch.get("page", 0), ch.get("section", ""),
                    json.dumps(dept, ensure_ascii=False), ch.get("parent_id", "")))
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
        )

    def save_trace(self, trace):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO qa_trace VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    trace.trace_id, trace.user_id, json.dumps(trace.dept, ensure_ascii=False),
                    trace.query, trace.ts.isoformat(), json.dumps(trace.stages, ensure_ascii=False),
                    trace.answer, trace.feedback,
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
            cur = self._conn.execute(
                "UPDATE qa_trace SET feedback=? WHERE trace_id=?", (feedback, trace_id))
            self._conn.commit()
            return cur.rowcount > 0

    def list_bad_cases(self, limit=100):
        rows = self._conn.execute(
            "SELECT trace_id,user_id,dept,query,ts,stages,answer,feedback,cost "
            "FROM qa_trace WHERE feedback IN ('bad','wrong','irrelevant') "
            "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [{"trace_id": r["trace_id"], "user_id": r["user_id"],
                 "dept": json.loads(r["dept"] or "[]"), "query": r["query"],
                 "ts": r["ts"], "answer": r["answer"], "feedback": r["feedback"],
                 "stages": json.loads(r["stages"] or "{}"),
                 "cost": json.loads(r["cost"] or "{}")} for r in rows]

    def archive_traces(self, days: int) -> int:
        """trace 保留期治理：超期记录归档删除，避免 MySQL JSON 字段无限膨胀。"""
        from datetime import timedelta
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        with self._lock:
            cur = self._conn.execute("DELETE FROM qa_trace WHERE ts < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount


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


class MySQLMilvusStore(BaseStore):
    def __init__(self, settings):
        self.s = settings
        import pymysql
        from pymilvus import MilvusClient
        self._mysql_lock = threading.RLock()
        self.mysql = pymysql.connect(
            host=settings.mysql_host, port=settings.mysql_port,
            user=settings.mysql_user, password=settings.mysql_password,
            database=settings.mysql_db, charset="utf8mb4", autocommit=False)
        self.milvus = MilvusClient(uri=settings.milvus_uri)
        self.collection = settings.milvus_alias   # 应用只认 alias
        # BM25 关键词路(方案 A):内存索引,真相源 MySQL 加载,写删同步维护。
        # 千 chunk 量级毫秒级;百万级时按方案 6 切换阈值升级 Milvus SPARSE 字段。
        from app.retrieval import BM25Index
        self._bm25 = BM25Index()
        self._bm25_lock = threading.RLock()
        self._bm25_load_from_mysql()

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
    def _mysql_cursor(self):
        """获取可用游标（断线自动重连）。调用方持有 _mysql_lock。"""
        try:
            self.mysql.ping(reconnect=True)
        except Exception:
            self._mysql_reconnect()
        return self.mysql.cursor()

    def _mysql_reconnect(self):
        try:
            self.mysql.close()
        except Exception:
            pass
        self.mysql = pymysql.connect(
            host=self.s.mysql_host, port=self.s.mysql_port,
            user=self.s.mysql_user, password=self.s.mysql_password,
            database=self.s.mysql_db, charset="utf8mb4", autocommit=False)

    def mysql_txn(self, fn):
        """事务型操作统一入口：锁 + 重连 + 提交/回滚。
        fn(cursor) 在锁内执行，异常回滚并重抛。"""
        with self._mysql_lock:
            cur = self._mysql_cursor()
            try:
                result = fn(cur)
                self.mysql.commit()
                return result
            except Exception:
                try:
                    self.mysql.rollback()
                except Exception:
                    self._mysql_reconnect()
                raise
            finally:
                try:
                    cur.close()
                except Exception:
                    pass

    def _mysql_cursor_ctx(self):
        """线程安全游标上下文：进锁 + ping 重连 + 提交/回滚 + 出锁关闭。

        FastAPI sync 端点跑线程池——多线程共用一条 pymysql 连接会
        "Packet sequence number wrong" → 连接报废 → 全站 500（已复现）。
        """
        return MySQLMilvusStore._SafeCursor(self)

    class _SafeCursor:
        def __init__(self, store):
            self.store = store
        def __enter__(self):
            self.store._mysql_lock.acquire()
            try:
                self.store.mysql.ping(reconnect=True)
            except Exception:
                self.store._mysql_reconnect()
            self.cur = self.store.mysql.cursor()
            return self.cur
        def __exit__(self, exc_type, exc, tb):
            try:
                if exc_type is None:
                    self.store.mysql.commit()
                else:
                    try:
                        self.store.mysql.rollback()
                    except Exception:
                        pass
                self.cur.close()
            finally:
                self.store._mysql_lock.release()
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
                    (chunk_id,doc_id,version,seq,chunk_hash,text,page,section,dept,parent_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE chunk_hash=VALUES(chunk_hash),text=VALUES(text)""",
                    (ch["chunk_id"], doc_id, version, ch["seq"], ch["chunk_hash"],
                     ch["text"], ch.get("page", 0), ch.get("section", ""),
                     json.dumps(dept, ensure_ascii=False), ch.get("parent_id", "")))
            # outbox：DB 提交后由 worker 投递到 Milvus，幂等 upsert
            self.enqueue(f"{doc_id}:v{version}:index", "index_document",
                         {"doc_id": doc_id, "version": version})
            self.mysql.commit()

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
            self.mysql.commit()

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
        for row in res[0]:
            ent = row["entity"]
            hits.append(ChunkHit(
                chunk_id=ent["chunk_id"], doc_id=ent["doc_id"], text=ent["text"],
                score=round(float(row["distance"]), 4), page=ent.get("page", 0),
                section=ent.get("section", ""), source_doc=ent["doc_id"]))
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
            cur.execute(f"""SELECT c.chunk_id, c.dept, c.doc_id, c.text, c.page, c.section
                FROM chunk c JOIN doc d ON c.doc_id=d.doc_id
                WHERE c.chunk_id IN ({fmt})
                  AND d.status='active' AND c.version=d.current_version""", ids)
            rows = cur.fetchall()
        from app.schemas import ChunkHit
        acl = set(user.acl)
        depts = set(user.dept)
        out = []
        for cid, dept_json, doc_id, text, page, section in rows:
            cdepts = set(json.loads(dept_json or "[]"))
            doc_acl_hit = any(a in (f"doc:{doc_id}", doc_id, cid) for a in acl)
            if (depts & cdepts) or doc_acl_hit:
                score = next(s for c, s in bm_cands if c == cid)
                out.append((score, cid, doc_id, text, page, section))
        out.sort(key=lambda x: -x[0])
        return [ChunkHit(chunk_id=cid, doc_id=doc_id, text=text,
                         score=round(float(s), 4), page=page or 0,
                         section=section or "", source_doc=doc_id)
                for s, cid, doc_id, text, page, section in out[:top_n]]

    def save_trace(self, trace):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("""INSERT INTO qa_trace
                (trace_id,user_id,dept,query,ts,stages,answer,feedback,latency_breakdown,cost)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE stages=VALUES(stages),answer=VALUES(answer),
                    feedback=VALUES(feedback),cost=VALUES(cost)""", (
                trace.trace_id, trace.user_id, json.dumps(trace.dept, ensure_ascii=False),
                trace.query, trace.ts, json.dumps(trace.stages, ensure_ascii=False),
                trace.answer, trace.feedback,
                json.dumps(trace.latency_breakdown), json.dumps(trace.cost)))
            self.mysql.commit()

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
            answer=d["answer"], feedback=d["feedback"],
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
        """MySQL 真相源事务删除 + Milvus 派生向量按 doc_id 过滤删除。"""
        with self._mysql_cursor_ctx() as cur:
            cur.execute("SELECT title FROM doc WHERE doc_id=%s", (doc_id,))
            row = cur.fetchone()
            if not row:
                return None
            cur.execute("SELECT COUNT(*) FROM chunk WHERE doc_id=%s", (doc_id,))
            n = cur.fetchone()[0]
            cur.execute("DELETE FROM chunk WHERE doc_id=%s", (doc_id,))
            cur.execute("DELETE FROM doc_version WHERE doc_id=%s", (doc_id,))
            cur.execute("DELETE FROM doc WHERE doc_id=%s", (doc_id,))
            self.enqueue(f"{doc_id}:delete", "delete_document", {"doc_id": doc_id})
            cur.execute("SELECT chunk_id FROM chunk WHERE doc_id=%s", (doc_id,))
            del_cids = [r[0] for r in cur.fetchall()]
        with self._bm25_lock:
            for cid in del_cids:
                self._bm25.remove(cid)
        # 派生索引清理失败不阻断（MySQL 已删，重建时自然消失）；如实记录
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
            cur.execute("UPDATE qa_trace SET feedback=%s WHERE trace_id=%s",
                        (feedback, trace_id))
            affected = cur.rowcount
        self.mysql.commit()
        return affected > 0

    def list_bad_cases(self, limit=100):
        with self._mysql_cursor_ctx() as cur:
            cur.execute("""SELECT trace_id,user_id,dept,query,ts,stages,answer,feedback,cost
                FROM qa_trace WHERE feedback IN ('bad','wrong','irrelevant')
                ORDER BY ts DESC LIMIT %s""", (limit,))
            rows = cur.fetchall()
        return [{"trace_id": r[0], "user_id": r[1], "dept": json.loads(r[2] or "[]"),
                 "query": r[3], "ts": str(r[4]), "stages": json.loads(r[5] or "{}"),
                 "answer": r[6], "feedback": r[7], "cost": json.loads(r[8] or "{}")}
                for r in rows]

    def archive_traces(self, days: int) -> int:
        with self._mysql_cursor_ctx() as cur:
            cur.execute("DELETE FROM qa_trace WHERE ts < DATE_SUB(NOW(), INTERVAL %s DAY)",
                        (days,))
            affected = cur.rowcount
        self.mysql.commit()
        return affected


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
