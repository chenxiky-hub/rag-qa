#!/usr/bin/env bash
# MySQL 逻辑备份（真相源）。Milvus 是派生索引，不备份，靠 rebuild_milvus.py 从 MySQL 重建。
# 用法：./scripts/backup.sh [输出目录]   cron 每日调用。
#
# 三种环境自适应：
#   1) rag-mysql 容器在跑          → docker exec mysqldump
#   2) 宿主机 PATH 有 mysqldump    → 直连
#   3) 宿主机有 MySQL 安装目录（Windows 常见：PATH 没有但 bin 目录在）→ 探测常见安装路径
# 产物完整性：dump 后校验非空、含表结构标记、gzip 头；失败删残品并退出非 0（cron 告警）。
set -uo pipefail
OUT="${1:-./backups}"
TS=$(date +%Y%m%d_%H%M%S)
mkdir -p "$OUT"
FILE="$OUT/rag_qa_${TS}.sql.gz"

have() { command -v "$1" >/dev/null 2>&1; }

# ---- 定位 mysqldump（容器 → PATH → 常见安装路径探测）----
DUMP=""
if have docker && docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^rag-mysql$'; then
  MODE="container"
else
  MODE="host"
  if have mysqldump; then
    DUMP="mysqldump"
  else
    for cand in \
      "/c/Program Files/MySQL/MySQL Server 8.0/bin/mysqldump.exe" \
      "/c/Program Files/MySQL/MySQL Server 8.4/bin/mysqldump.exe" \
      "/c/Program Files/MySQL/bin/mysqldump.exe" \
      "/d/Program Files/MySQL/MySQL Server 8.0/bin/mysqldump.exe"; do
      [ -f "$cand" ] && DUMP="$cand" && break
    done
    if [ -z "$DUMP" ] && [ -n "${MYSQLDUMP_PATH:-}" ]; then
      [ -f "$MYSQLDUMP_PATH" ] && DUMP="$MYSQLDUMP_PATH"
    fi
  fi
  [ -n "$DUMP" ] || { echo "[backup] FAIL: 找不到 mysqldump（容器未起且宿主机无 MySQL 客户端）"; exit 1; }
fi

# ---- 压缩器：gzip 优先，无则 tar -cz（Windows 自带 tar，gzip 常缺失）----
if have gzip; then
  COMPRESS=gzip
elif have tar; then
  COMPRESS=tar
else
  echo "[backup] FAIL: 无 gzip 也无 tar，无法压缩"; exit 1
fi

: "${MYSQL_PASSWORD:?需设置 MYSQL_PASSWORD}"
HOST_ARG=(-h"${MYSQL_HOST:-127.0.0.1}" -u"${MYSQL_USER:-rag}")
DB="${MYSQL_DB:-rag_qa}"

# ---- 执行备份 ----
DUMP_OK=1
if [ "$MODE" = "container" ]; then
  docker exec rag-mysql sh -c \
    'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers \
     --default-character-set=utf8mb4 "$MYSQL_DATABASE"' \
    | $COMPRESS -c > "$FILE" 2>"$OUT/dump_err.log" || DUMP_OK=0
else
  # mysqldump 密码走环境变量 MYSQL_PWD（命令行 -p 会在进程列表泄漏）
  # --no-tablespaces：rag 用户无 PROCESS 权限（8.0 dump tablespaces 需要），表空间定义恢复非必需
  export MYSQL_PWD="$MYSQL_PASSWORD"
  "$DUMP" "${HOST_ARG[@]}" --single-transaction --routines --triggers --no-tablespaces \
    --default-character-set=utf8mb4 "$DB" \
    | $COMPRESS -c > "$FILE" 2>"$OUT/dump_err.log" || DUMP_OK=0
fi

# ---- 产物完整性校验（非空 + gzip 头 + 含建表语句）----
# 注意：set -o pipefail 下 "gunzip | head -c N | grep" 会因 head 截断使 gunzip 收
# SIGPIPE(141) 而整条管道判负（实测撞出）——校验段局部关闭 pipefail。
set +o pipefail
if [ "$DUMP_OK" = "1" ] && [ -s "$FILE" ] && head -c 2 "$FILE" | grep -q $'\x1f\x8b'; then
  if [ "$COMPRESS" = "gzip" ]; then
    gunzip -c "$FILE" 2>/dev/null | head -c 65536 | grep -Eq "CREATE TABLE|Table structure" && GOOD=1 || GOOD=0
  else
    tar -xzOf "$FILE" 2>/dev/null | head -c 65536 | grep -Eq "CREATE TABLE|Table structure" && GOOD=1 || GOOD=0
  fi
else
  GOOD=0
fi
set -o pipefail

if [ "$GOOD" = "1" ]; then
  SIZE=$(du -h "$FILE" | cut -f1)
  echo "[backup] OK: $FILE ($SIZE, mode=$MODE)"
else
  echo "[backup] FAIL: 产物异常（空/损坏/无建表语句），已删除残品"
  [ -f "$OUT/dump_err.log" ] && tail -5 "$OUT/dump_err.log"
  rm -f "$FILE"
  exit 1
fi
rm -f "$OUT/dump_err.log"

# ---- 保留最近 14 天 ----
find "$OUT" -name 'rag_qa_*.sql.gz' -mtime +14 -delete 2>/dev/null
N=$(find "$OUT" -name 'rag_qa_*.sql.gz' 2>/dev/null | wc -l)
echo "[backup] 保留策略: 清理 14 天前备份，现有 $N 份"
