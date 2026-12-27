FROM python:3.10@sha256:864d7d6dacfb7ae2aceca675d1210d03e19a8ffae95a1782069af29f15ecb2b9

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg libsm6 libxext6 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

ENV PYTHONUNBUFFERED=1

COPY . .
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV YOLO_CONFIG_DIR=/tmp/yolo_config
RUN mkdir -p /tmp/yolo_config/Ultralytics && chmod -R 777 /tmp/yolo_config

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
