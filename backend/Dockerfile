# RoadWatch backend: FastAPI + YOLO, CPU only. Works on x86-64 and ARM (e.g. Oracle Cloud Ampere).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # One PyTorch thread per server process; scale with WEB_CONCURRENCY instead.
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    # Data that must survive rebuilds lives in /data (mounted volume).
    ROADWATCH_UPLOADS=/data/uploads \
    ROADWATCH_BACKUPS=/data/backups \
    YOLO_CONFIG_DIR=/tmp/ultralytics

# OpenCV (used by ultralytics) needs these system libraries; pg_dump makes the backup before a migration.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 curl postgresql-client \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# CPU-only PyTorch (much smaller than the CUDA build), then the rest.
COPY requirements.txt .
RUN pip install --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision \
 && pip install -r requirements.txt

COPY . .

# The non-road filter model (vehicles/people) is downloaded once at build time, not on the first request.
RUN python -c "from ultralytics import YOLO; YOLO('yolov8n.pt')" \
 && mkdir -p /data/uploads

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
  CMD curl -fsS http://localhost:8000/ || exit 1

# WEB_CONCURRENCY = number of server processes (each loads the models, about 1 GB RAM each).
# --proxy-headers: behind Caddy, photo links are built with https:// and the real host name.
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY:-2} --proxy-headers --forwarded-allow-ips='*' --timeout-keep-alive 30"]
