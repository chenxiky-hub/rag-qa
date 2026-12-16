# 后端生产镜像：多阶段构建，非 root 运行，含健康检查
FROM python:3.11-slim AS builder
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Shanghai
# mysqldump：cron 容器复用本镜像执行每日逻辑备份
RUN apt-get update && apt-get install -y --no-install-recommends default-mysql-client \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

COPY --from=builder /install /usr/local
COPY app ./app
COPY scripts ./scripts
COPY eval ./eval

# 非 root 运行；数据目录可写
RUN useradd -m -u 10001 raguser && mkdir -p /app/data && chown -R raguser:raguser /app
USER raguser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", \
     "--access-log", "false", "--no-server-header"]
