FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1

# A user of its own; /data is where the database lives (mount a volume there).
RUN useradd --create-home --uid 10001 app && mkdir /data /app && chown app /data /app
USER app
WORKDIR /app

# Dependencies first, so editing code doesn't reinstall them.
COPY --chown=app pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY --chown=app src ./src
COPY --chown=app config ./config
COPY --chown=app prompts ./prompts
COPY --chown=app seed ./seed
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH" FRONTIER_DB=/data/frontier.db
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/', timeout=4)"

# A new volume starts from the seed database; an existing one is left alone.
# One process serves the board and runs the daily job, so run a single container.
CMD ["sh", "-c", "[ -f /data/frontier.db ] || cp /app/seed/frontier.db /data/frontier.db; exec frontier serve --host 0.0.0.0 --port 8000"]
