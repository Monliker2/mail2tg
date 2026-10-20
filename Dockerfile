# mail2tg — Telegram → IMAP mail relay bot + web-admin.
# Multi-stage: deps install in a scratch stage, runtime image stays lean.
FROM python:3.12-slim AS deps
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ---- runtime ----
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

WORKDIR /app

# Copy site-packages + scripts from the deps stage.
COPY --from=deps /install /usr/local

# Non-root runtime user + data dir (SQLite + keys live here).
RUN groupadd --system m2tg \
    && useradd --system --gid m2tg --home-dir /data --shell /usr/sbin/nologin m2tg \
    && mkdir -p /data \
    && chown m2tg:m2tg /data

COPY --chown=m2tg:m2tg app/ ./app/

USER m2tg
ENV DB_PATH=/data/mail2tg.db
VOLUME ["/data"]
EXPOSE 8080

# python:slim has no curl — healthcheck goes through stdlib urllib.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz'%os.environ.get('PORT','8080'),timeout=4)" || exit 1

CMD ["python", "-m", "app.main"]
