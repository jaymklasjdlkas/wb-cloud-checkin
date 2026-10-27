# WorkBuddy 云端签到机器人 · Docker 镜像
# 构建：docker build -t wb-cloud-checkin .
# 运行：docker compose up -d   （或见 docker-compose.yml / README）
FROM python:3.12-alpine

# tzdata：保证容器内 TZ=Asia/Shanghai 生效（--loop 调度按本地时区计算）
RUN apk add --no-cache tzdata

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    WB_CONFIG_PATH=/app/config/config.json

WORKDIR /app

COPY wb_checkin_bot.py push_message.py ./

# 配置与数据目录通过卷挂载：
#   /app/config/config.json  配置文件（必挂，见 config.example.json）
#   /app/state/              令牌轮换库 + 运行状态（建议挂载持久化）
#   /app/logs/               运行日志（建议挂载持久化）
CMD ["python", "wb_checkin_bot.py", "--loop"]
