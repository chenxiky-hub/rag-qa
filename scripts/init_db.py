"""初始化存储：SQLite（memory 模式）/ MySQL 8 + Milvus（生产模式）。

用法：
    python scripts/init_db.py            # 按 .env 的 STORAGE_BACKEND 初始化
    python scripts/init_db.py --backend mysql_milvus

MySQL 表结构严格对应方案 4.4；Milvus collection 可从 MySQL 全量重建。
"""
from __future__ import annotations
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import get_settings

# ---------------- MySQL DDL ----------------
MYSQL_DDL = [
    """
    CREATE TABLE IF NOT EXISTS doc (
        doc_id          VARCHAR(64) PRIMARY KEY,
        current_version INT NOT NULL DEFAULT 0,
        status          VARCHAR(20) NOT NULL DEFAULT 'uploaded',
        title           VARCHAR(255),
        dept            JSON,                       -- 多部门（P1 修正：数组，非单值）
        file_hash       CHAR(64),                   -- 整文件 SHA256，判重
        created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS doc_version (
        doc_id          VARCHAR(64) NOT NULL,
        version         INT NOT NULL,
        chunker_ver     VARCHAR(20) NOT NULL,
        embed_model_ver VARCHAR(64) NOT NULL,
        file_hash       CHAR(64),
        status          VARCHAR(20) NOT NULL DEFAULT 'building',
        created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (doc_id, version)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS chunk (
        chunk_id        VARCHAR(64) PRIMARY KEY,    -- hash(doc_id, version, seq)，幂等 upsert
        doc_id          VARCHAR(64) NOT NULL,
        version         INT NOT NULL,
        seq             INT NOT NULL,
        chunk_hash      CHAR(64) NOT NULL,          -- 归一化正文 hash，增量 diff + 缓存 key
        text            TEXT NOT NULL,
        page            INT DEFAULT 0,
        section         VARCHAR(255) DEFAULT '',
        dept            JSON,                       -- 权限冗余副本，以 user/doc 为准
        parent_id       VARCHAR(64),                -- 父子 chunk：检索小片，生成回退父片
        created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_doc_ver (doc_id, version)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS outbox (
        event_id        VARCHAR(64) PRIMARY KEY,
        event_type      VARCHAR(40),
        payload         JSON,
        status          VARCHAR(20) DEFAULT 'pending',
        retry_count     INT DEFAULT 0,
        created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS qa_trace (
        trace_id        VARCHAR(64) PRIMARY KEY,
        user_id         VARCHAR(64),
        dept            JSON,
        query           TEXT,
        ts              DATETIME DEFAULT CURRENT_TIMESTAMP,
        stages          JSON,                       -- 全链路各阶段证据（五层归因）
        answer          TEXT,
        feedback        VARCHAR(20),
        comment         TEXT,                       -- 点踩/点赞附言（纠错文本，反馈闭环）
        latency_breakdown JSON,
        cost            JSON
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_message (
        id              BIGINT AUTO_INCREMENT PRIMARY KEY,
        session_id      VARCHAR(64) NOT NULL,
        user_id         VARCHAR(64) NOT NULL,
        role            VARCHAR(16),
        query           MEDIUMTEXT,
        answer          MEDIUMTEXT,
        trace_id        VARCHAR(64),
        ts              DATETIME DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_chat_msg_sid (session_id, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

# ---------------- SQLite DDL（memory 模式，字段对齐 MySQL）----------------
SQLITE_DDL = []
SQLITE_INDEX = []
for ddl in MYSQL_DDL:
    # 剥离 MySQL 专属：引擎子句、表内 INDEX 子句（SQLite 要独立 CREATE INDEX）
    import re as _re
    body = _re.sub(r",\s*INDEX\s+\w+\s*\([^)]+\)", "", ddl)
    body = body.replace("ENGINE=InnoDB DEFAULT CHARSET=utf8mb4", "")
    body = body.replace("DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP",
                        "DATETIME DEFAULT CURRENT_TIMESTAMP")
    SQLITE_DDL.append(body)
    m = _re.search(r"INDEX\s+(\w+)\s*\(([^)]+)\)", ddl)
    if m:
        table = _re.search(r"CREATE TABLE IF NOT EXISTS (\w+)", ddl).group(1)
        SQLITE_INDEX.append(f"CREATE INDEX IF NOT EXISTS {m.group(1)} ON {table} ({m.group(2)})")


def init_sqlite(settings):
    import sqlite3
    os.makedirs(os.path.dirname(settings.sqlite_path) or ".", exist_ok=True)
    conn = sqlite3.connect(settings.sqlite_path)
    for ddl in SQLITE_DDL:
        conn.execute(ddl)
    for idx in SQLITE_INDEX:
        conn.execute(idx)
    conn.commit()
    conn.close()
    print(f"[OK] SQLite 初始化完成: {settings.sqlite_path}")


def init_mysql(settings):
    import pymysql
    conn = pymysql.connect(
        host=settings.mysql_host, port=settings.mysql_port,
        user=settings.mysql_user, password=settings.mysql_password,
        charset="utf8mb4",
    )
    with conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{settings.mysql_db}` "
                    f"DEFAULT CHARSET utf8mb4")
        cur.execute(f"USE `{settings.mysql_db}`")
        for ddl in MYSQL_DDL:
            cur.execute(ddl)
    conn.commit()
    conn.close()
    print(f"[OK] MySQL 初始化完成: {settings.mysql_db}")


def init_milvus(settings):
    from pymilvus import MilvusClient, DataType
    dim = 1024 if settings.embed_backend == "local" else settings.embed_dim
    client = MilvusClient(uri=settings.milvus_uri)
    name = settings.milvus_collection
    if client.has_collection(name):
        print(f"[SKIP] Milvus collection 已存在: {name}")
    else:
        schema = client.create_schema(auto_id=False, enable_dynamic_field=True)
        schema.add_field("chunk_id", DataType.VARCHAR, max_length=64, is_primary=True)
        schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
        schema.add_field("version", DataType.INT64)
        schema.add_field("dept", DataType.VARCHAR, max_length=512)   # JSON 数组字符串，in 过滤
        schema.add_field("dense", DataType.FLOAT_VECTOR, dim=dim)
        schema.add_field("page", DataType.INT64)
        schema.add_field("section", DataType.VARCHAR, max_length=255)
        schema.add_field("text", DataType.VARCHAR, max_length=8192)
        index = client.prepare_index_params()
        index.add_index(field_name="dense", index_type="IVF_FLAT", metric_type="COSINE",
                        params={"nlist": 128})
        client.create_collection(name, schema=schema, index_params=index)
        print(f"[OK] Milvus collection 创建: {name} (dim={dim})")
    # alias 切换：应用只认 alias
    try:
        info = client.list_aliases(name)
        existing = info.get("aliases", []) if isinstance(info, dict) else info
        if settings.milvus_alias not in existing:
            client.create_alias(collection_name=name, alias=settings.milvus_alias)
            print(f"[OK] alias {settings.milvus_alias} -> {name}")
        else:
            print(f"[SKIP] alias 已存在: {settings.milvus_alias} -> {name}")
    except Exception as e:
        print(f"[WARN] alias 设置跳过: {e}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=["memory", "mysql_milvus"], default=None)
    args = parser.parse_args()
    s = get_settings()
    backend = args.backend or s.storage_backend

    if backend in ("memory", "mysql_milvus"):
        init_sqlite(s)   # memory 模式的元信息/trace 也落 sqlite，便于回放
    if backend == "mysql_milvus":
        init_mysql(s)
        init_milvus(s)


if __name__ == "__main__":
    main()
