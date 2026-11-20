# Build from the repository root (it copies the backend's planner code):
#   docker compose --profile planner-mock build planner-mock
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /srv
COPY planner-mock/pyproject.toml planner-mock/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# One copy of the planner: the backend's contract models and reference planner.
COPY backend/app/__init__.py app/__init__.py
COPY backend/app/adapters/__init__.py app/adapters/__init__.py
COPY backend/app/adapters/planner/__init__.py backend/app/adapters/planner/schemas.py \
     backend/app/adapters/planner/reference.py app/adapters/planner/
COPY planner-mock/planner_mock planner_mock

RUN useradd --system --uid 1001 planner
USER planner

EXPOSE 8100
CMD ["uvicorn", "planner_mock.main:app", "--host", "0.0.0.0", "--port", "8100"]
