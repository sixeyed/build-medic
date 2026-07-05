# build-medic agent image. Single long-lived farm-wide workload.
# The Claude Agent SDK shells out to the Claude Code CLI, so Node is installed
# alongside Python.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Node.js for the Claude Agent SDK's bundled CLI.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --no-cache-dir \
        "claude-agent-sdk>=0.1.0" \
        "kubernetes>=31.0.0" \
        "httpx>=0.28,<1.0" \
        "pydantic>=2.10,<3.0"

COPY build_medic ./build_medic

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin medic
USER 10001

ENTRYPOINT ["python", "-m", "build_medic.main"]
