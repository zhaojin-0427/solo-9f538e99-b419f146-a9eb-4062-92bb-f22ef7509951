FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BOOTH_DB_PATH=/data/booth.db

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 拷贝应用代码
COPY app /app/app

# SQLite 数据目录（Compose 中挂载命名卷到 /data）
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=6s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); sys.exit(0 if r.status==200 else 1)"

# 单进程即可：报板入账在进程内用锁 + SQLite BEGIN IMMEDIATE 串行化；
# 横向扩多副本时 SQLite 仍由 busy_timeout + 立即事务保证一致性。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
