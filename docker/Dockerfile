# Build context: repository root (docker-compose `build.context: ..`).
ARG PYTHON_VERSION=3.14
FROM python:${PYTHON_VERSION}-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Moscow

WORKDIR /srv/app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz-subset0 \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Dependencies first for better layer caching
COPY requirements.txt ./
# An operator can supply a trusted build-only PEM for private certificate authorities.
RUN --mount=type=secret,id=test_vps_build_ca,required=false \
    if [ -s /run/secrets/test_vps_build_ca ]; then \
        PIP_CERT=/run/secrets/test_vps_build_ca pip install --no-cache-dir -r requirements.txt; \
    else \
        pip install --no-cache-dir -r requirements.txt; \
    fi

# Application code (migrations and alembic.ini are required for `alembic upgrade head`)
COPY alembic.ini ./
COPY app ./app
COPY cli ./cli
COPY migrations ./migrations
COPY scripts ./scripts
COPY pyproject.toml ./

RUN useradd --create-home appuser \
    && chown -R appuser:appuser /srv/app
USER appuser

EXPOSE 8000

# Default entrypoint: API (the agent runtime is started via
# `python -m app.runtime`, the worker via `python -m app.worker`)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws", "websockets-sansio", "--ws-max-size", "65536", "--ws-max-queue", "1", "--ws-per-message-deflate", "false"]

