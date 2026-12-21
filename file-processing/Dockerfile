# Pinned by digest (python:3.12.16-slim) so rebuilds are reproducible; bump the digest
# deliberately to pick up Debian security updates. (The app runs on the uv-managed CPython
# that matches requires-python / .python-version, not on this image's Python.)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    LOG_FILE_PATH=/tmp/app.log \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /usr/local/bin/

WORKDIR /app

# Run as a fixed non-root UID. Pods can match it with fsGroup so mounted
# volumes stay writable.
ARG APP_UID=10001
RUN groupadd --system --gid "${APP_UID}" app \
    && useradd --system --uid "${APP_UID}" --gid app --no-create-home app \
    && install -d -o app -g app /scrapped-data /app/data /source

COPY pyproject.toml uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project --extra file-processing

COPY file-processing/ /app/

USER app

# No uvicorn auto-reload in the image: it watches the code folder and restarts on
# any change. debug.py keeps it for local development.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--log-config", "log_conf.yaml", "--port", "8888"]
