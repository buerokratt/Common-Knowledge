# Pinned by digest (python:3.12.16-bookworm) so rebuilds are reproducible; bump the digest
# deliberately to pick up Debian security updates. (The app runs on the uv-managed CPython
# that matches requires-python / .python-version, not on this image's Python.)
FROM python:3.12-bookworm@sha256:d1f53c761efb83cc3c238a8ee02e85384c7482f2b282fcbc817e5a38e3d55cd7 AS build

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
RUN install -d -o app -g app /scrapped-data

COPY pyproject.toml uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project --extra scrapper

COPY scrapper/ /app/
# Shared outbound-request guard (also used by cleaning). Outside /app, because
# docker-compose mounts ./scrapper over it.
COPY netguard/ /opt/shared/netguard/
ENV PYTHONPATH=/opt/shared

FROM build AS server
USER 10001:10001

EXPOSE 8080
CMD ["uvicorn", "api.app:app", "--port", "8080", "--host", "0.0.0.0"]

FROM build AS celery

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN playwright install-deps
RUN playwright install
USER 10001:10001

CMD ["celery", "-A", "worker.tasks", "worker", "--loglevel=INFO", "-E"]
