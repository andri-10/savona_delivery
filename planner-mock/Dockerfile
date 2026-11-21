# Build from the repository root (it copies the backend's planner code):
#   docker compose --profile planner-mock build planner-mock
# Development stand-in for the PhD student's planner; not part of docker-compose.prod.yml.
FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS build
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /srv
COPY planner-mock/pyproject.toml planner-mock/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12.16-slim-trixie@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN useradd --system --uid 1001 --no-create-home --shell /usr/sbin/nologin planner
WORKDIR /srv
COPY --from=build /opt/venv /opt/venv
# One copy of the planner: the backend's contract models and reference planner.
COPY backend/app/__init__.py app/__init__.py
COPY backend/app/adapters/__init__.py app/adapters/__init__.py
COPY backend/app/adapters/planner/__init__.py backend/app/adapters/planner/schemas.py \
     backend/app/adapters/planner/reference.py app/adapters/planner/
COPY planner-mock/planner_mock planner_mock
RUN python -m compileall -q app planner_mock
USER planner

EXPOSE 8100
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8100/health', timeout=2)"]
CMD ["uvicorn", "planner_mock.main:app", "--host", "0.0.0.0", "--port", "8100"]
