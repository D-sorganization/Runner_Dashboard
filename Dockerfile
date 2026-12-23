# Dockerfile for runner-dashboard
# Provides a reproducible, hardened container environment.
#
# Base image: python:3.13-slim
# Keep the image on the newest runtime allowed by pyproject.toml
# (requires-python = ">=3.11,<3.14") so locked native wheels are used instead
# of slow CPython 3.14 source builds.
# To regenerate requirements.lock.txt:  uv export --no-dev -o requirements.lock.txt

FROM node:22-bookworm-slim@sha256:4b150b48b4116e2a22f2c39cc27025fbf4f153e2078fd3b14d159fdb5c7279da AS frontend-build

WORKDIR /build
COPY package.json package-lock.json vite.config.ts tsconfig.json tsconfig.app.json tsconfig.node.json ./
COPY frontend ./frontend
# frontend/src/design/rams.ts imports the design tokens from docs/ (#5237).
COPY docs/design/rams-editorial/tokens.json ./docs/design/rams-editorial/tokens.json
RUN npm ci && npm run build

FROM python:3.13-slim@sha256:09a17cad02668ae61ece136b4fd36ac3849e14f670ebedb637ea3e15580525bc

WORKDIR /app

# Install system dependencies (curl needed for HEALTHCHECK). Keep the Debian
# OpenSSL and curl package sets exact and non-overridable so resolution fails
# closed if Debian's fixed security versions are unavailable. Pin expat as well.
RUN OPENSSL_DEBIAN_SECURITY_VERSION='3.5.10-1~deb13u1' \
    && CURL_DEBIAN_SECURITY_VERSION='8.14.1-2+deb13u7' \
    && LIBC_DEBIAN_SECURITY_VERSION='2.41-12+deb13u6' \
    && SHADOW_DEBIAN_SECURITY_VERSION='1:4.17.5-0+deb13u1' \
    && apt-get update && apt-get install -y --no-install-recommends \
    curl="${CURL_DEBIAN_SECURITY_VERSION}" \
    git \
    gzip='1.13-1+deb13u1' \
    libc-bin="${LIBC_DEBIAN_SECURITY_VERSION}" \
    libc6="${LIBC_DEBIAN_SECURITY_VERSION}" \
    libcurl3t64-gnutls="${CURL_DEBIAN_SECURITY_VERSION}" \
    libcurl4t64="${CURL_DEBIAN_SECURITY_VERSION}" \
    libexpat1='2.9.0-1~deb13u1' \
    libpcre2-8-0='10.46-1~deb13u3' \
    libsqlite3-0='3.46.1-7+deb13u2' \
    libssl3t64="${OPENSSL_DEBIAN_SECURITY_VERSION}" \
    login.defs="${SHADOW_DEBIAN_SECURITY_VERSION}" \
    openssl="${OPENSSL_DEBIAN_SECURITY_VERSION}" \
    openssl-provider-legacy="${OPENSSL_DEBIAN_SECURITY_VERSION}" \
    passwd="${SHADOW_DEBIAN_SECURITY_VERSION}" \
    zlib1g='1:1.3.dfsg+really1.3.1-1+deb13u1' \
    libzstd1='1.5.7+dfsg-1+deb13u1' \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user and group. appuser needs a writable home: dashboard_config
# persists SESSION_SECRET to ~/.config/runner-dashboard at import when SESSION_SECRET
# is unset (Docker smoke test and default container startup).
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/appuser --shell /sbin/nologin appuser \
    && install -d -o appuser -g appuser -m 700 /home/appuser/.config/runner-dashboard

# Copy requirements first for layer caching; install with hash verification.
COPY requirements.lock.txt .
RUN pip install --no-cache-dir --upgrade \
        pip==26.1.2 \
        setuptools==82.0.1 \
        wheel==0.47.0 \
        jaraco.context==6.1.2 && \
    pip install --no-cache-dir --require-hashes -r requirements.lock.txt && \
    rm -rf /usr/local/lib/python3.13/site-packages/wheel-0.45.1.dist-info \
           /usr/local/lib/python3.13/site-packages/jaraco.context-5.3.0.dist-info \
           /usr/local/lib/python3.13/site-packages/jaraco_context-5.3.0.dist-info \
           /usr/local/lib/python3.13/site-packages/pip-25.0.1.dist-info \
           /usr/local/lib/python3.13/site-packages/setuptools-79.0.1.dist-info \
           /usr/local/lib/python3.13/site-packages/setuptools/_vendor/jaraco.context-5.3.0.dist-info \
           /usr/local/lib/python3.13/site-packages/setuptools/_vendor/wheel-0.45.1.dist-info \
           /root/.cache \
           /tmp/* \
           /var/tmp/*


# Copy application code and set ownership
COPY --from=frontend-build --chown=appuser:appuser /build/dist ./dist/
COPY --chown=appuser:appuser backend/ ./backend/
COPY --chown=appuser:appuser config/ ./config/
COPY --chown=appuser:appuser frontend/ ./frontend/
COPY --chown=appuser:appuser scripts/ ./scripts/
COPY --chown=appuser:appuser shared_scripts/ ./shared_scripts/

# Environment defaults
ENV PYTHONPATH=/app
ENV DASHBOARD_PORT=8321

# Drop privileges — run as non-root (UID 10001)
USER 10001

EXPOSE 8321

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:8321/livez || exit 1

CMD ["python", "-m", "backend.server"]
