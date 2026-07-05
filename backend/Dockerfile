# Build Medic demo server image.
# Built per run and tagged with the commit SHA (see gha-build.md / image-ci.yaml).
# Home cluster (sc-k8s) is amd64, so production builds target linux/amd64; locally
# k3d imports the host-arch image.
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install runtime deps from the project metadata first for layer caching.
COPY pyproject.toml ./
RUN pip install --no-cache-dir \
        "fastapi>=0.115,<1.0" \
        "uvicorn[standard]>=0.34,<1.0" \
        "sqlalchemy[asyncio]>=2.0,<3.0" \
        "asyncpg>=0.30,<1.0" \
        "pydantic>=2.10,<3.0" \
        "pydantic-settings>=2.7,<3.0"

COPY app ./app

EXPOSE 8000

# A non-root user — least privilege for the workload pod.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser
USER 10001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
