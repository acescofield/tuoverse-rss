#!/bin/sh
# 沱书 RSS 桥容器启动脚本: 确保 curl 可用后启动服务
set -e

if ! command -v curl >/dev/null 2>&1; then
    apt-get update
    apt-get install -y --no-install-recommends curl
    rm -rf /var/lib/apt/lists/*
fi

exec python3 /app/server.py --host 0.0.0.0 --port 7100
