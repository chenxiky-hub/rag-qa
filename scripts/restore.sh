#!/usr/bin/env bash
# 从逻辑备份恢复 MySQL，随后必须重建 Milvus（派生索引）。
# 用法：./scripts/restore.sh ./backups/rag_qa_20261216_030000.sql.gz
set -euo pipefail
FILE="${1:?用法: restore.sh <备份文件.sql.gz>}"
[ -f "$FILE" ] || { echo "备份文件不存在：$FILE"; exit 1; }

echo "⚠️  恢复会覆盖 ${MYSQL_DB:-rag_qa} 现有数据。10 秒后开始，Ctrl+C 取消。"
sleep 10

if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -q '^rag-mysql$'; then
  gunzip -c "$FILE" | docker exec -i rag-mysql sh -c \
    'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"'
else
  : "${MYSQL_PASSWORD:?需设置 MYSQL_PASSWORD}"
  gunzip -c "$FILE" | mysql -h"${MYSQL_HOST:-127.0.0.1}" -u"${MYSQL_USER:-rag}" \
    -p"$MYSQL_PASSWORD" "${MYSQL_DB:-rag_qa}"
fi

echo "MySQL 恢复完成。下一步必须执行：python scripts/rebuild_milvus.py"
echo "（Milvus 是可重建的派生索引，MySQL 才是真相源）"
