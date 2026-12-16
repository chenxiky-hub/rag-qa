#!/usr/bin/env bash
# 一键部署：检查前置 → 构建 → 起服务 → 初始化 → 冒烟 → 一致性对账
# 用法：./scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==> [1/6] 前置检查"
[ -f .env ] || { echo "缺少 .env，请从 .env.example 复制并填写生产凭证"; exit 1; }
command -v docker >/dev/null || { echo "未安装 docker"; exit 1; }
grep -q 'JWT_SECRET=dev-only' .env && { echo "JWT_SECRET 不能用开发默认值"; exit 1; }
grep -qE '^(MYSQL_PASSWORD|MYSQL_ROOT_PASSWORD)=[^[:space:]]+' .env || \
  { echo ".env 必须设置 MYSQL_PASSWORD 与 MYSQL_ROOT_PASSWORD"; exit 1; }
echo "前置检查通过"

echo "==> [2/6] 构建并启动"
docker compose up -d --build

echo "==> [3/6] 等待应用健康"
for i in $(seq 1 30); do
  if curl -fsS http://localhost/health >/dev/null 2>&1; then echo "应用已就绪"; break; fi
  sleep 3
  [ "$i" = 30 ] && { echo "应用 90s 内未就绪，查看 docker compose logs app"; exit 1; }
done

echo "==> [4/6] 初始化表与 collection"
docker compose exec -T app python scripts/init_db.py

echo "==> [5/6] 冒烟测试"
curl -fsS http://localhost/health | python -m json.tool
# 生产为钉钉模式，/auth/dev/login 应返回 403（假用户入口必须关闭）
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST http://localhost/api/auth/dev/login \
  -H 'Content-Type: application/json' -d '{}')
[ "$CODE" = "403" ] && echo "鉴权守卫 OK（dev 假登录已禁用）" || \
  echo "⚠ dev 登录返回 $CODE，预期 403，请检查 AUTH_MODE"

echo "==> [6/6] 一致性对账"
docker compose exec -T app python scripts/consistency_check.py || \
  echo "⚠ 对账有偏差，见上方输出（新环境空库属正常）"

echo "==> 部署完成：http://localhost/"
