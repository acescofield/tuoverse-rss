# 沱书·文存 RSS 订阅桥
# 需要 curl: server.py 依赖 curl 抓取 tuoverse.com (可过 Cloudflare 防护)
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py ./

EXPOSE 7100
VOLUME ["/app/cache"]

HEALTHCHECK --interval=5m --timeout=10s --start-period=10s \
    CMD curl -sf http://127.0.0.1:7100/ > /dev/null || exit 1

CMD ["python3", "server.py", "--host", "0.0.0.0", "--port", "7100"]
