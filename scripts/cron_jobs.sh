#!/usr/bin/env bash
# 每日运维任务（由 compose 的 cron 容器循环调用，工作目录 /app）
# 1. MySQL 逻辑备份  2. trace 归档  3. 一致性对账
set -uo pipefail
cd /app

echo "[cron] $(date '+%F %T') 开始"
bash /app/scripts/backup.sh /app/backups || echo "[cron] 备份失败"

RAG_API="${RAG_API:-http://app:8000}"
# 令牌获取（P0 修复：原实现只走 dev 假登录，生产 dingtalk 模式下 403，归档静默失败）
# 优先服务身份：SERVICE_SHARED_SECRET 换短时效服务令牌（ops 自动化的正规通道）
TOKEN=""
if [ -n "${SERVICE_SHARED_SECRET:-}" ]; then
  TOKEN=$(curl -fsS -X POST "$RAG_API/auth/service/login" \
    -H 'Content-Type: application/json' \
    -H "X-Service-Secret: $SERVICE_SHARED_SECRET" \
    -d '{"actor":"ops-cron"}' \
    | python -c 'import sys,json;print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null || true)
fi
if [ -z "$TOKEN" ]; then
  echo "[cron] 服务身份不可用（未配置 SERVICE_SHARED_SECRET 或登录失败），降级 dev 登录（仅本地/降级模式有效）"
  TOKEN=$(curl -fsS -X POST "$RAG_API/auth/dev/login" \
    -H 'Content-Type: application/json' -d '{}' \
    | python -c 'import sys,json;print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null || true)
fi
if [ -n "$TOKEN" ]; then
  curl -fsS -X POST "$RAG_API/admin/archive-traces" \
    -H "Authorization: Bearer $TOKEN" || echo "[cron] trace 归档失败"
else
  echo "[cron] 无法获取 token，跳过归档"
fi

python /app/scripts/consistency_check.py --json > "/app/backups/consistency_$(date +%F).json" || \
  echo "[cron] ⚠ 一致性对账发现偏差"

# 向量 GC:清理旧版本/幽灵向量(对账的自动自愈闭环;护栏:orphan 占比>50% 拒绝并提示走 rebuild)
# 退出码: 0=干净或清理完成, 1=仍有偏差(missing 漏投递/最终一致残留), 2=护栏拒绝
python /app/scripts/gc_vectors.py --apply --json > "/app/backups/gc_$(date +%F).json" || \
  echo "[cron] ⚠ 向量 GC 未完全收敛(详见 backups/gc_*.json;missing 需重投 outbox/rebuild)"
echo "[cron] 完成"
