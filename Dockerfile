FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv/eduflow
RUN groupadd --gid 10001 eduflow && useradd --uid 10001 --gid eduflow --create-home eduflow
# Keep the dependency layers independent of lecture code, assets and migrations.
COPY pyproject.toml ./
RUN python - <<'PY'
import tomllib
from pathlib import Path
project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
Path("/tmp/api.txt").write_text("\n".join(project["dependencies"]))
Path("/tmp/worker.txt").write_text("\n".join(project["optional-dependencies"]["worker"]))
PY
RUN python -m pip install -r /tmp/api.txt
RUN mkdir -p /srv/eduflow/uploads && chown eduflow:eduflow /srv/eduflow/uploads

FROM base AS api
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
USER eduflow
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS worker
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libgomp1 tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install -r /tmp/worker.txt
ENV HF_HOME=/home/eduflow/.cache/huggingface
RUN mkdir -p /home/eduflow/.cache/huggingface \
    && chown -R eduflow:eduflow /home/eduflow/.cache
COPY app ./app
USER eduflow
CMD ["celery", "-A", "app.worker:celery_app", "worker", "--loglevel=INFO", "--concurrency=1"]
