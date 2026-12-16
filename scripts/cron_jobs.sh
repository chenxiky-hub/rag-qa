#!/usr/bin/env bash
# 每日运维任务（由 compose 的 cron 容器循环调用，工作目录 /app）
# 1. MySQL 逻辑备份  2. trace 归档  3. 一致性对账
set -uo pipefail
cd /app

echo "[cron] $(date '+%F %T') 开始"
bash /app/scripts/backup.sh /app/backups || echo "[cron] 备份失败"

RAG_API="${RAG_API:-http://app:8000}"
TOKEN=$(curl -fsS -X POST "$RAG_API/auth/dev/login" \
  -H 'Content-Type: application/json' -d '{}' | python -c 'import sys,json;print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null || true)
if [ -n "$TOKEN" ]; then
  curl -fsS -X POST "$RAG_API/admin/archive-traces" \
    -H "Authorization: Bearer $TOKEN" || echo "[cron] trace 归档失败"
else
  echo "[cron] 无法获取 token，跳过归档"
fi

python /app/scripts/consistency_check.py --json > "/app/backups/consistency_$(date +%F).json" || \
  echo "[cron] ⚠ 一致性对账发现偏差"
echo "[cron] 完成"
