FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    RUN_BOT_IN_APP=true \
    CLOUD_MODE=true

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY dashboard ./dashboard
COPY web/public ./web/public
COPY run_cloud.py ./run_cloud.py
COPY data/fundamentals.csv ./data/fundamentals.csv

RUN pip install --no-cache-dir . && mkdir -p /data /app/data/downloads

EXPOSE 8000

CMD ["sh", "-c", "uvicorn dashboard.app:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
