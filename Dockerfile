FROM python:3.12-slim-bookworm

# 运行期环境变量：不写字节码、日志直出、pip 不缓存
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MUSEUM_DB=/data/museum.db \
    MUSEUM_SEED=1

WORKDIR /app

# 先装依赖（利用 Docker 层缓存）
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# 拷贝应用代码
COPY app ./app

# SQLite 数据目录（Compose 会把 named volume 挂载到 /data）
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=6s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); sys.exit(0 if r.status==200 else 1)"

# 与本地实测一致的启动命令（本地用 /tmp/py312 的 uvicorn 验证过同一命令）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
