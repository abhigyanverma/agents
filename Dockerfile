# syntax=docker/dockerfile:1.7
# Multi-arch (amd64 laptop, arm64 Raspberry Pi). Pure-Python deps + wheels that
# ship for both, so no compiler is needed in the final image.
ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /src
COPY requirements.lock ./
RUN python -m venv /venv && /venv/bin/pip install --require-hashes -r requirements.lock
COPY pyproject.toml README.md ./
COPY src ./src
RUN /venv/bin/pip install --no-deps .

FROM python:${PYTHON_VERSION}-slim AS runtime
ARG VERSION=dev
LABEL org.opencontainers.image.title="agentplat" \
      org.opencontainers.image.description="Personal AI agent platform" \
      org.opencontainers.image.version="${VERSION}"
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    CONFIG_DIR=/app/config DATA_DIR=/app/data PLUGINS_DIR=/app/plugins \
    DATABASE_URL=sqlite:////app/data/agentplat.db HTTP_HOST=0.0.0.0 HTTP_PORT=8080 TZ=Asia/Kolkata
RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app --home /app app \
    && mkdir -p /app/data /app/config /app/plugins && chown -R app:app /app
COPY --from=build /venv /venv
COPY --chown=app:app config /app/config
WORKDIR /app
USER app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"
CMD ["agentplat", "serve", "--migrate"]
