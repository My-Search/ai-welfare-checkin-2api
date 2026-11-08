#!/usr/bin/env bash

set -Eeuo pipefail

BRANCH="master"
REMOTE="origin"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "${SCRIPT_DIR}"

echo "======================================"
echo "开始更新项目：${SCRIPT_DIR}"
echo "分支：${REMOTE}/${BRANCH}"
echo "======================================"

echo ""
echo "1. 静默清理 Docker 无用资源..."
docker system prune -af 2>/dev/null || echo "  (清理完成或 Docker 暂不可用)"

echo ""
echo "2. 检查 Git 仓库状态..."
if [ ! -d ".git" ]; then
  echo "错误：当前目录不是 Git 仓库：${SCRIPT_DIR}"
  exit 1
fi

echo ""
echo "3. 获取远程最新代码..."
git fetch "${REMOTE}" "${BRANCH}"

echo ""
echo "4. 强制同步远程代码..."
git reset --hard "${REMOTE}/${BRANCH}"

# 默认不清理未跟踪文件，避免误删 data/、auths/、logs/ 等挂载目录
# 如需删除未跟踪文件，取消下面这行注释
# git clean -fd

echo ""
echo "5. 检测 Docker Compose 命令..."

if docker compose version >/dev/null 2>&1; then
  COMPOSE_CMD="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_CMD="docker-compose"
else
  echo "错误：未找到 docker compose 或 docker-compose"
  exit 1
fi

echo "使用命令：${COMPOSE_CMD}"

# 构建前先停服：旧容器运行时其镜像被引用，prune 删不掉，磁盘紧的服务器上
# 构建必因空间不足失败（chromium 镜像 1.5GB+，腾出来才有构建空间）。
# 代价：若构建失败服务会保持停止；旧顺序「先构建后停服」在磁盘不足时同样构建不出来。
echo ""
echo "6. 停止旧容器..."
${COMPOSE_CMD} down

echo ""
echo "7. 清理 Docker 无用资源（旧镜像此时才真正可删，释放 ~1.5GB+）..."
docker system prune -af 2>/dev/null || echo "  (清理完成或 Docker 暂不可用)"

echo ""
echo "8. 重新构建镜像..."
${COMPOSE_CMD} build --no-cache

echo ""
echo "9. 启动新容器..."
${COMPOSE_CMD} up -d

echo ""
echo "10. 查看容器状态..."
${COMPOSE_CMD} ps

echo ""
echo "======================================"
echo "更新完成，访问 http://127.0.0.1:8765 查看面板"
echo "======================================"