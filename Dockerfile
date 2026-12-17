FROM python:3.12-slim

# No .pyc files, logs straight to stdout (Fly / docker logs).
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY core ./core
COPY adapters ./adapters
COPY packs ./packs
RUN pip install --no-cache-dir . \
 && useradd --create-home --uid 10001 azhai
USER azhai

EXPOSE 8000
# On a deploy or restart, wait up to 100 s for calls in progress to finish (fly.toml kill_timeout = 120).
CMD ["uvicorn", "core.app:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "100"]
