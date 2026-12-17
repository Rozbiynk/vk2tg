FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    VK2TG_ENV=/data/vk2tg.env \
    DB_PATH=/data/vk2tg.db \
    MAX_DIR=/data/max

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

RUN useradd -u 1000 -d /data -s /usr/sbin/nologin vk2tg \
    && install -d -o vk2tg -g vk2tg -m 700 /data

USER vk2tg
VOLUME ["/data"]

ENTRYPOINT ["python", "-m", "app.main"]
