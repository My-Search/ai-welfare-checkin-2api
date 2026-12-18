# syntax=docker/dockerfile:1.7
# ── 阶段 1：构建前端（Vue 3 + TypeScript + Vite）─────────────────────────────
# 前端产物（frontend/dist）在后端镜像里由 FastAPI 的 /app-assets 托管、页面路由返回
# 同一份 index.html（注入 window.__BOOT__），因此部署只需要这一个容器。
FROM node:20-bookworm-slim AS frontend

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