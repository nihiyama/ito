FROM ghcr.io/astral-sh/uv:0.13.14 AS uv
FROM python:3.11-slim-bookworm
COPY --from=uv /uv /usr/local/bin/
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 ito && install -d -o ito -g ito /var/lib/ito/sources
WORKDIR /app
COPY pyproject.toml uv.lock alembic.ini README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 ITO_SOURCE_STORAGE_DIR=/var/lib/ito/sources
USER ito
ENTRYPOINT ["ito"]
