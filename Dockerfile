FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv

# 先装依赖，利用镜像层缓存
COPY requirements.txt .
# psycopg 只在连 Postgres 时需要，本地 SQLite 跑不需要
RUN pip install --no-cache-dir -r requirements.txt "psycopg[binary]>=3.1"

# 非 root 运行：容器逃逸后不会直接拿到宿主机 root
RUN useradd --create-home --uid 10001 app

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini .

RUN chown -R app:app /srv
USER app

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
