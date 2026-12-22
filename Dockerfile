# The ASTRAEA API and dashboard (neo-api) for Google Cloud Run, or any container host (docs/deploy.md).
# Sign-in is mandatory in this image: AUTH_REQUIRED=true refuses to start without the Google sign-in settings.
#
# Reproducible: both base images are pinned by digest (Dependabot proposes updates), and the dependencies are
# exactly the hash-checked versions in uv.lock, the ones CI tested.

# Stage 1: turn uv.lock into a hash-pinned requirements file (uv itself stays out of the final image).
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS lock
WORKDIR /src
COPY pyproject.toml uv.lock ./
# The telemetry extra is included but inactive unless TELEMETRY_ENABLED=true (ADR 0009, e.g. to Grafana Cloud).
RUN ["/uv", "export", "--frozen", "--no-emit-project", "--extra", "telemetry", "--format", "requirements-txt", \
     "-o", "/requirements.txt"]

FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AUTH_REQUIRED=true \
    FORWARDED_HOPS=1 \
    PORT=8080

# Debian's security fixes (e.g. openssl) usually land before the official image is rebuilt with them.
RUN apt-get update && apt-get upgrade --yes --no-install-recommends && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# Dependencies first, in their own layer: a code-only change rebuilds in seconds.
COPY --from=lock /requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY pyproject.toml README.md openapi.yaml ./
COPY src ./src
# pip is only needed to build: removing it drops its vendored libraries (old urllib3, msgpack, ...), which image
# scanners rightly flag, and leaves nothing that can install packages at runtime.
RUN pip install --no-deps . && python -m pip uninstall --yes pip && useradd --create-home --uid 10001 astraea
USER astraea

EXPOSE 8080
# Cloud Run sets PORT. FORWARDED_HOPS=1: the client is the last X-Forwarded-For entry, the one Cloud Run's
# front end adds; earlier entries are whatever the client sent (src/planetary_defense/api/edge.py).
CMD ["sh", "-c", "exec neo-api --host 0.0.0.0 --port \"${PORT}\""]
