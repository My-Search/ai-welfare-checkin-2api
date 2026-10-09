FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/app/data \
    AUTHS_DIR=/app/auths \
    LOG_DIR=/app/logs \
    ZCODE_CHROMIUM_PATH=/usr/bin/chromium

WORKDIR /app

# Node.js + Chromium：ZCode 活动套餐领取的阿里云无痕验证需要真浏览器
# （captcha_node/solver.js 用 puppeteer-core 驱动系统 Chromium 跑官方 SDK）。
# 不需要自动过码时，可去掉 nodejs / chromium 两处安装以显著缩小镜像。
# APT_MIRROR：可选 Debian 镜像源（compose 从 .env 读，如 APT_MIRROR=mirrors.aliyun.com），
# 须选同时提供 /debian 与 /debian-security 的完整镜像。
ARG APT_MIRROR=""

# Acquire::Retries：apt 拉包遇瞬时网络失败自动重试，避免一次抖动就构建失败
RUN printf 'Acquire::Retries "5";\n' > /etc/apt/apt.conf.d/80-retries \
    && if [ -n "$APT_MIRROR" ]; then \
           for f in /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list; do \
               [ ! -f "$f" ] || sed -i "s|deb.debian.org|$APT_MIRROR|g" "$f"; \
           done; \
       fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        tzdata ca-certificates curl gnupg \
    && ln -sf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && curl -fsSL --retry 5 --retry-connrefused --retry-delay 2 https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs chromium \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 验证码求解器依赖（puppeteer-core；浏览器用系统 chromium，不下载自带浏览器）
COPY captcha_node/package.json ./captcha_node/
COPY captcha_node/package-lock.json* ./captcha_node/
RUN cd captcha_node && npm install --omit=dev --no-audit --no-fund \
    && npm cache clean --force

COPY app ./app
COPY templates ./templates
COPY static ./static
COPY captcha_node ./captcha_node

# 数据目录挂载点
VOLUME ["/app/data"]

EXPOSE 8765 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
