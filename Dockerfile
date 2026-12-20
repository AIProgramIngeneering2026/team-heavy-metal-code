FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md alembic.ini ./
COPY api/ api/
COPY application/ application/
COPY core/ core/
COPY service/ service/
COPY migrations/ migrations/
RUN python -m pip install --no-cache-dir . && useradd --create-home runner

FROM base AS tests
RUN python -m pip install --no-cache-dir ".[dev]"
COPY tests/ tests/
COPY docs/api/openapi.yaml docs/api/openapi.yaml
USER runner
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS runtime
USER runner
CMD ["python", "-m", "uvicorn", "service.runtime:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
