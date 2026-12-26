#!/usr/bin/env bash
# 每日运维任务（由 compose 的 cron 容器循环调用，工作目录 /app；本机形态可由
# Windows 计划任务调 Git Bash 执行同款脚本）
# 1. MySQL 逻辑备份  2. trace 归档  3. 一致性对账  4. 向量 GC 自愈
set -uo pipefail
cd /app 2>/dev/null || cd "$(dirname "$0")/.."

# ---- 告警通道：钉钉机器人 webhook 可配（ALERT_WEBHOOK），未配时降级写 alerts.log ----
# 约定：所有失败必须可感知——echo 进 stdout 会随容器日志消失，alert 落文件/推送才作数。
ALERT_LOG="${ALERT_LOG:-./backups/alerts.log}"

alert() {
  local msg="[cron] $(date '+%F %T') $1"
  echo "$msg"
  echo "$msg" >> "$ALERT_LOG"
  if [ -n "${ALERT_WEBHOOK:-}" ] && command -v curl >/dev/null 2>&1; then
    # --max-time 10：webhook 卡死不能拖垮整条 cron
    curl -fsS --max-time 10 -X POST "$ALERT_WEBHOOK" \
      -H 'Content-Type: application/json' \
      -d "{\"msgtype\":\"text\",\"text\":{\"content\":\"RAG 运维告警: $1\"}}" \
      >/dev/null 2>&1 || echo "[alert] webhook 推送失败（已落 alerts.log）"
  fi
}

echo "[cron] $(date '+%F %T') 开始"

# 1. MySQL 备份（脚本内含完整性校验，失败退出码非 0）
RAG_API="${RAG_API:-http://app:8000}"
if [ -f ./scripts/backup.sh ]; then
  bash ./scripts/backup.sh ./backups || alert "MySQL 备份失败（详见 backups/dump 输出）"
else
  bash /app/scripts/backup.sh /app/backups || alert "MySQL 备份失败（详见 backups/dump 输出）"
fi

# 2. 令牌获取（服务身份优先；curl 全部 --max-time 防无声卡死）
TOKEN=""
if [ -n "${SERVICE_SHARED_SECRET:-}" ]; then
  TOKEN=$(curl -fsS --max-time 15 -X POST "$RAG_API/auth/service/login" \
    -H 'Content-Type: application/json' \
    -H "X-Service-Secret: $SERVICE_SHARED_SECRET" \
    -d '{"actor":"ops-cron"}' \
    | python -c 'import sys,json;print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null || true)
fi
if [ -z "$TOKEN" ]; then
  echo "[cron] 服务身份不可用（未配置 SERVICE_SHARED_SECRET 或登录失败），降级 dev 登录（仅本地/降级模式有效）"
  TOKEN=$(curl -fsS --max-time 15 -X POST "$RAG_API/auth/dev/login" \
    -H 'Content-Type: application/json' -d '{}' \
    | python -c 'import sys,json;print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null || true)
fi

# 3. trace 归档
if [ -n "$TOKEN" ]; then
  curl -fsS --max-time 60 -X POST "$RAG_API/admin/archive-traces" \
    -H "Authorization: Bearer $TOKEN" || alert "trace 归档失败"
else
  alert "无法获取 token，trace 归档跳过"
fi

# 4. 一致性对账（退出码非 0 即偏差 → 告警）
python ./scripts/consistency_check.py --json > "backups/consistency_$(date +%F).json" 2>/dev/null \
  || python /app/scripts/consistency_check.py --json > "/app/backups/consistency_$(date +%F).json" 2>/dev/null \
  || alert "一致性对账执行失败（脚本异常）"
# 对账 JSON 有偏差字段也告警（脚本退出码恒 0 的形态兜底）
if [ -f backups/consistency_$(date +%F).json ]; then
  python - <<'PY' 2>/dev/null || true
import json, glob, os, sys
files = sorted(glob.glob("backups/consistency_*.json") + glob.glob("/app/backups/consistency_*.json"))
if files:
    d = json.load(open(files[-1]))
    bad = (d.get("missing_in_milvus", 0) or d.get("orphan_in_milvus", 0))
    if bad:
        print(f"[cron] 对账偏差: missing={d.get('missing_in_milvus')} orphan={d.get('orphan_in_milvus')}")
        sys.exit(1)
PY
  [ $? -ne 0 ] && alert "MySQL↔Milvus 对账有偏差（详见 backups/consistency_*.json）"
fi

# 5. 向量 GC 自愈（护栏:orphan>50% 拒绝；退出码 1=仍有偏差，2=护栏拒绝）
python ./scripts/gc_vectors.py --apply --json > "backups/gc_$(date +%F).json" 2>/dev/null \
  || python /app/scripts/gc_vectors.py --apply --json > "/app/backups/gc_$(date +%F).json" 2>/dev/null
GC_RC=$?
[ "$GC_RC" = "1" ] && alert "向量 GC 未完全收敛（missing 需重投 outbox/rebuild）"
[ "$GC_RC" = "2" ] && alert "向量 GC 被护栏拒绝（orphan>50%，需人工评估 rebuild）"

echo "[cron] $(date '+%F %T') 完成"
