#!/usr/bin/env bash
# =============================================================
# ai-welfare-checkin 面板升级脚本（在宿主机执行，作为面板一键更新的等价兜底）
#   ./scripts/update.sh              # 升级到最新版（ghcr.io/my-search/ai-welfare-checkin-2api:latest）
#   ./scripts/update.sh v1.6.0       # 升级到指定版本
# 前提：本目录含 docker-compose.yml（面板部署目录）
#
# 面板「设置 → 版本更新」里的「一键更新」会做同样的事：拉取新版镜像、把
# compose 的 image 固定到具体版本 tag（保留 .bak）、用一次性容器执行
# `docker compose up -d --no-build` 重建单容器；数据卷不受影响，站点短暂中断。
# =============================================================
set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
COMPOSE_FILE="docker-compose.yml"
IMAGE="${UPDATE_IMAGE_REPO:-ghcr.io/my-search/ai-welfare-checkin-2api}"

if [ ! -f "$COMPOSE_FILE" ]; then
  echo "[update] 未找到 docker-compose.yml，请在面板部署目录中执行"
  exit 1
fi

command -v docker >/dev/null 2>&1 || { echo "[update] 未安装 docker"; exit 1; }

VERSION="${1:-latest}"
echo "[update] 目标镜像：${IMAGE}:${VERSION}"

echo "[update] 拉取镜像 ..."
docker pull "${IMAGE}:${VERSION}"

# 将 compose 文件中的镜像替换为具体版本（保持其余配置不变），保留 .bak
cp "$COMPOSE_FILE" "${COMPOSE_FILE}.bak"
if sed --version >/dev/null 2>&1; then
  sed -i "s#image: ${IMAGE}:[^ \"']*#image: ${IMAGE}:${VERSION}#" "$COMPOSE_FILE"
else
  sed -i '' "s#image: ${IMAGE}:[^ \"']*#image: ${IMAGE}:${VERSION}#" "$COMPOSE_FILE"
fi

echo "[update] 重建容器（单容器，--no-build）..."
docker compose -f "$COMPOSE_FILE" up -d --remove-orphans --no-build || docker-compose -f "$COMPOSE_FILE" up -d --remove-orphans --no-build

echo "[update] 完成，等待服务就绪（http://服务器IP:8765）..."
sleep 5
docker compose -f "$COMPOSE_FILE" ps 2>/dev/null || docker-compose -f "$COMPOSE_FILE" ps