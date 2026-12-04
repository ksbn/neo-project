# The ASTRAEA API and dashboard (neo-api) for Google Cloud Run, or any container host (docs/deploy.md).
# The login is mandatory in this image: AUTH_REQUIRED=true refuses to start without AUTH_PASSWORD_HASH.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AUTH_REQUIRED=true \
    FORWARDED_ALLOW_IPS=* \
    PORT=8080

WORKDIR /app
COPY pyproject.toml README.md openapi.yaml ./
COPY src ./src
# The telemetry extra is included but inactive unless TELEMETRY_ENABLED=true (ADR 0009, e.g. to Grafana Cloud).
RUN pip install ".[telemetry]" && useradd --create-home --uid 10001 astraea
USER astraea

EXPOSE 8080
# Cloud Run sets PORT; X-Forwarded-For from its front end is trusted for the per-client limits.
CMD ["sh", "-c", "exec neo-api --host 0.0.0.0 --port \"${PORT}\""]
