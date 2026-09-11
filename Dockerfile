FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/app/data \
    AUTHS_DIR=/app/auths \
    LOG_DIR=/app/logs

WORKDIR /app

# 时区数据
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && ln -sf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY templates ./templates
COPY static ./static

# 数据目录挂载点
VOLUME ["/app/data"]

EXPOSE 8765 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
