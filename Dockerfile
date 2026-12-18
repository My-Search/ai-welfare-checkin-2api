# syntax=docker/dockerfile:1.7
# ── 阶段 1：构建前端（Vue 3 + TypeScript + Vite）─────────────────────────────
# 前端产物（frontend/dist）在后端镜像里由 FastAPI 的 /app-assets 托管、页面路由返回
# 同一份 index.html（注入 window.__BOOT__），因此部署只需要这一个容器。
# 前端产物与目标架构无关：在构建机原生平台跑 Node 构建，避免多架构发布时走 QEMU 慢速执行
FROM --platform=$BUILDPLATFORM node:20-bookworm-slim AS frontend

WORKDIR /web

# 可选 npm 镜像源：在 .env 写 NPM_REGISTRY=https://registry.npmmirror.com
ARG NPM_REGISTRY=""

# 先装依赖（利用层缓存），再复制源码构建
COPY frontend/package.json frontend/package-lock.json* ./
RUN if [ -n "$NPM_REGISTRY" ]; then \
        npm config set registry "$NPM_REGISTRY"; \
    fi \
    && if [ -f package-lock.json ]; then \
           npm ci --no-audit --no-fund; \
       else \
           npm install --no-audit --no-fund; \
       fi

COPY frontend/ ./
RUN npm run build


# ── 阶段 2：运行时镜像（Python + Node + Chromium，单容器）────────────────────
FROM python:3.12-slim

# 应用版本号：发布流水线传入 `--build-arg APP_VERSION=<tag 去掉 v>`；不传则
# 使用 app/version.py 里的 DEFAULT_VERSION（本地自建镜像也能正常显示/检查更新）。
ARG APP_VERSION=""
ENV APP_VERSION=${APP_VERSION}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/app/data \
    AUTHS_DIR=/app/auths \
    LOG_DIR=/app/logs \
    SPA_DIST_DIR=/app/frontend/dist \
    ZCODE_CHROMIUM_PATH=/usr/bin/chromium

WORKDIR /app

# Node.js + Chromium：ZCode 活动套餐领取的阿里云无痕验证需要真浏览器
# （captcha_node/solver.js 用 puppeteer-core 驱动系统 Chromium 跑官方 SDK），
# 同时 Node 也是 Magpie 插件 sidecar 的运行时。
# 不需要自动过码时，可去掉 nodejs / chromium 两处安装以显著缩小镜像。
# APT_MIRROR：可选 Debian 镜像源（compose 从 .env 读，如 APT_MIRROR=mirrors.aliyun.com），
# 须选同时提供 /debian 与 /debian-security 的完整镜像。
ARG APT_MIRROR=""

# Acquire::Retries：apt 拉包遇瞬时网络失败自动重试，避免一次抖动就构建失败
# apt-get clean + 清 lists：装 chromium 前先腾掉首装缓存（~150MB），避免磁盘紧的
# 服务器在 247MB 下载 + 978MB 解包这一步爆掉；结尾再清一次，旧写法只删 lists，
# ~250MB 的 .deb 会留在 /var/cache/apt/archives 白白进镜像
RUN printf 'Acquire::Retries "5";\n' > /etc/apt/apt.conf.d/80-retries \
    && if [ -n "$APT_MIRROR" ]; then \
           for f in /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list; do \
               [ ! -f "$f" ] || sed -i "s|deb.debian.org|$APT_MIRROR|g" "$f"; \
           done; \
       fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        tzdata ca-certificates curl gnupg \
    && ln -sf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 5 --retry-connrefused --retry-delay 2 https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs chromium \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# ── 面板一键更新所需：只装 docker CLI + compose 插件（不装 Docker 守护进程）──
# 运行时由 docker-compose.yml 挂载 /var/run/docker.sock 与部署目录 /deploy；
# 面板更新时拉取新镜像、原地改写 compose 的 image 标签，再用一次性容器执行
# `docker compose up -d --no-build` 重建服务（容器本身仍是单容器）。
# 国内构建可用 --build-arg DOCKER_MIRROR=https://mirrors.aliyun.com/docker-ce 等镜像加速。
ARG DOCKER_VERSION=27.3.1
ARG COMPOSE_VERSION=2.29.7
ARG DOCKER_MIRROR=https://download.docker.com
ARG COMPOSE_MIRROR=https://github.com/docker/compose/releases/download
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) darch=x86_64; carch=x86_64 ;; \
      arm64) darch=aarch64; carch=aarch64 ;; \
      *) echo "unsupported arch: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --retry 5 --retry-delay 2 \
      "$DOCKER_MIRROR/linux/static/stable/$darch/docker-$DOCKER_VERSION.tgz" -o /tmp/docker.tgz; \
    tar -xzf /tmp/docker.tgz -C /tmp; \
    install -m 0755 /tmp/docker/docker /usr/local/bin/docker; \
    rm -rf /tmp/docker /tmp/docker.tgz; \
    mkdir -p /usr/local/lib/docker/cli-plugins; \
    curl -fsSL --retry 5 --retry-delay 2 \
      "$COMPOSE_MIRROR/v$COMPOSE_VERSION/docker-compose-linux-$carch" \
      -o /usr/local/lib/docker/cli-plugins/docker-compose; \
    chmod +x /usr/local/lib/docker/cli-plugins/docker-compose; \
    docker --version; docker compose version

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 验证码求解器依赖（puppeteer-core；浏览器用系统 chromium，不下载自带浏览器）
COPY captcha_node/package.json ./captcha_node/
COPY captcha_node/package-lock.json* ./captcha_node/
RUN cd captcha_node && npm install --omit=dev --no-audit --no-fund \
    && npm cache clean --force

COPY app ./app
COPY static ./static
COPY captcha_node ./captcha_node

# 前端构建产物：/app-assets 挂载目录（index.html + assets/）
COPY --from=frontend /web/dist ./frontend/dist

# 数据目录挂载点
VOLUME ["/app/data"]

EXPOSE 8765 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]