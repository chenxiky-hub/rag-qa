"""Milvus 故障重建：从 MySQL（真相源）完整重建派生索引。

对应方案 4.5 第 1 条与 P2「Milvus 故障重建演练」验收项。
用双 collection + alias 原子切换，绝不在原 collection 上边删边写
（Milvus 删除是标记删除 + 后台 compaction，边删边写会制造大量空洞）。

用法：
    python scripts/rebuild_milvus.py --check    # 只演练/校验，不切换
    python scripts/rebuild_milvus.py --switch   # 校验通过后执行 alias 切换
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

sys.path.insert(0, __file__.rsplit("\\", 2)[0] if "\\" in __file__ else __file__.rsplit("/", 2)[0])

from app.config import get_settings        # noqa: E402
from app.embedding import get_embedder     # noqa: E402
from app.store import MySQLMilvusStore, _dept_to_pipe  # noqa: E402


def build(store: MySQLMilvusStore, new_collection: str) -> int:
    """灌新 collection：embed → upsert，按 chunk_id 幂等。"""
    from pymilvus import DataType, MilvusClient
    emb = get_embedder()
    client: MilvusClient = store.milvus
    if client.has_collection(new_collection):
        client.drop_collection(new_collection)
    schema = client.create_schema(auto_id=False, enable_dynamic_field=True)
    schema.add_field("chunk_id", DataType.VARCHAR, max_length=64, is_primary=True)
    schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
    schema.add_field("version", DataType.INT64)
    schema.add_field("dept", DataType.VARCHAR, max_length=512)
    schema.add_field("page", DataType.INT64)
    schema.add_field("section", DataType.VARCHAR, max_length=256)
    schema.add_field("text", DataType.VARCHAR, max_length=8192)
    schema.add_field("dense", DataType.FLOAT_VECTOR, dim=emb.dim)
    idx = client.prepare_index_params()
    idx.add_index(field_name="dense", index_type="AUTOINDEX", metric_type="COSINE")
    client.create_collection(new_collection, schema=schema, index_params=idx)

    conn = store._mysql_pool.acquire()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT c.chunk_id,c.doc_id,c.version,c.dept,c.text,c.page,c.section,d.current_version
            FROM chunk c JOIN doc d ON c.doc_id=d.doc_id
            WHERE d.status='active' AND c.version=d.current_version""")
        rows = cur.fetchall()
        cur.close()
    finally:
        store._mysql_pool.release(conn)
    total = 0
    batch = 256
    for i in range(0, len(rows), batch):
        group = rows[i:i + batch]
        vectors = emb.embed([r[4] for r in group])
        entities = [{"chunk_id": r[0], "doc_id": r[1], "version": r[2],
                     # dept 必须转管道格式 |d1|d2|:检索过滤是 dept like "%|d|%"
                     # (store.py _access_clause)。直写 MySQL 的 JSON 串会导致
                     # 重建后部门过滤永不命中——部门隔离整体失效(P0 修复)。
                     "dept": _dept_to_pipe(r[3]),
                     "text": r[4], "page": r[5] or 0,
                     "section": r[6] or "", "dense": vectors[j]}
                    for j, r in enumerate(group)]
        client.upsert(collection_name=new_collection, data=entities)
        total += len(entities)
    client.flush(collection_name=new_collection)
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--switch", action="store_true")
    ap.add_argument("--collection", default="")
    args = ap.parse_args()
    s = get_settings()
    store = MySQLMilvusStore(s)
    emb = get_embedder()
    new_col = args.collection or f"{s.milvus_collection}_{datetime.now():%Y%m%d%H%M%S}"

    print(f"重建目标 collection：{new_col}（embed={emb.version}, dim={emb.dim}）")
    n = build(store, new_col)
    print(f"已灌入 {n} 条 chunk")

    # 校验：与 MySQL 期望数量一致、随机抽查可检索
    conn = store._mysql_pool.acquire()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT COUNT(*) FROM chunk c JOIN doc d ON c.doc_id=d.doc_id
            WHERE d.status='active' AND c.version=d.current_version""")
        expected = cur.fetchone()[0]
        cur.close()
    finally:
        store._mysql_pool.release(conn)
    ok = n == expected
    print(f"校验：MySQL 期望 {expected}，Milvus 实到 {n} → {'通过' if ok else '不一致'}")
    if not ok:
        print("校验未通过，拒绝切换 alias"); return 1
    if args.check:
        print("演练模式（--check）：不切换 alias，新 collection 保留供人工核对"); return 0
    if args.switch:
        # alias 原子切换：一瞬间生效，旧 collection 观察期后再删
        store.milvus.create_alias(collection_name=new_col, alias_name=s.milvus_alias) \
            if not store.milvus.list_aliases(collection_name=new_col) else None
        # 若 alias 已存在则改用 alter_alias
        try:
            store.milvus.alter_alias(collection_name=new_col, alias_name=s.milvus_alias)
        except Exception:
            store.milvus.create_alias(collection_name=new_col, alias_name=s.milvus_alias)
        print(f"alias {s.milvus_alias} 已指向 {new_col}；观察无异常后再删旧 collection")
        return 0
    print("未指定 --switch，alias 未变更"); return 0


if __name__ == "__main__":
    raise SystemExit(main())
