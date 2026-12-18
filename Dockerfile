FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

LABEL org.opencontainers.image.source="https://github.com/jstillwa/dalmuti" \
      org.opencontainers.image.licenses="Hippocratic-3.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --home-dir /home/app --create-home --shell /usr/sbin/nologin app

WORKDIR /app

# Metadata and package sources before sync: hatchling resolves the local
# README and packages at build time, so they must be present.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN uv sync --frozen --no-dev

# HOME must be explicit: Docker leaves it at /root across USER and uv would try
# to write /root/.cache/uv at runtime. /app stays root-owned 755 so the service
# cannot rewrite its own code.
ENV HOME=/home/app
USER app

EXPOSE 8080

# The base image ships no curl or wget, so probe with python.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

# `python -m dalmuti4` is the documented entrypoint; migrations run as an
# explicit release step (e.g. `python -m dalmuti4.migrate`), never lazily.
CMD ["uv", "run", "--no-sync", "python", "-m", "dalmuti4"]
