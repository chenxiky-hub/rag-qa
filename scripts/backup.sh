#!/usr/bin/env bash
# MySQL 逻辑备份（真相源）。Milvus 是派生索引，不备份，靠 rebuild_milvus.py 从 MySQL 重建。
# 用法：./scripts/backup.sh [输出目录]   cron 每日调用。
set -euo pipefail
OUT="${1:-./backups}"
TS=$(date +%Y%m%d_%H%M%S)
mkdir -p "$OUT"
FILE="$OUT/rag_qa_${TS}.sql.gz"

if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -q '^rag-mysql$'; then
  docker exec rag-mysql sh -c \
    'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers \
     --default-character-set=utf8mb4 "$MYSQL_DATABASE"' | gzip > "$FILE"
else
  : "${MYSQL_PASSWORD:?需设置 MYSQL_PASSWORD}"
  mysqldump -h"${MYSQL_HOST:-127.0.0.1}" -u"${MYSQL_USER:-rag}" -p"$MYSQL_PASSWORD" \
    --single-transaction --routines --triggers --default-character-set=utf8mb4 \
    "${MYSQL_DB:-rag_qa}" | gzip > "$FILE"
fi

echo "备份完成：$FILE ($(du -h "$FILE" | cut -f1))"
# 保留最近 14 天
find "$OUT" -name 'rag_qa_*.sql.gz' -mtime +14 -delete
echo "已清理 14 天前备份；保留 $(find "$OUT" -name 'rag_qa_*.sql.gz' | wc -l) 份"
