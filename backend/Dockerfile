# Production image for the API and the worker (same image, different command).
# Base images are pinned by version and by multi-arch index digest (amd64 and arm64 hosts).
# To update: docker pull <image:tag> && docker inspect --format '{{index .RepoDigests 0}}' <image:tag>
FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS build
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Runtime dependencies only: no pytest, ruff, mypy (dev group), no uv in the final image.
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN useradd --system --uid 1001 --no-create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
# Code owned by root and read-only for the app user. No tests, no .env, no robots.yaml
# (docker-compose.real.yml mounts it read-only).
COPY alembic.ini ./
COPY migrations migrations
COPY config/robots.example.yaml config/robots.example.yaml
COPY app app
RUN python -m compileall -q app migrations
USER app

EXPOSE 8000
# The worker overrides it in compose (python -m app.workers.healthcheck).
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/v1/health', timeout=2)"]
# The API container owns migrations; the worker container overrides the command. One uvicorn
# process: SSE fan-out and LISTEN live in it (D3, D9).
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --timeout-graceful-shutdown 5"]
