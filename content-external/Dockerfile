# Pinned by digest (python:3.12.16-slim) so rebuilds are reproducible; bump the digest
# deliberately to pick up Debian security updates. (The app runs on the uv-managed CPython
# that matches requires-python / .python-version, not on this image's Python.)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /usr/local/bin/

RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --create-home app

WORKDIR /app

# CONTENT_WORK_DIR: the run lock, the deferred-deletion journal and the last-run
# and dead-letter records. Never under /scrapped-data, which is zipped into the
# Global Classifier's payload (rule 1).
RUN install -d -o app -g app /var/lib/content-external

COPY pyproject.toml uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project --extra content-external
# Fail the build if the Azure SDK packages or their native cryptography binding cannot load.
RUN python -c "import azure.storage.blob; import azure.identity; import cryptography.hazmat.bindings._rust"

COPY content-external/ /app/
USER 10001:10001

EXPOSE 8125

CMD ["uvicorn", "exporter.api.app:app", "--port", "8125", "--host", "0.0.0.0"]
