# syntax=docker/dockerfile:1.7
# Pinned by digest (python:3.13.18-slim) so rebuilds are reproducible; bump the digest
# deliberately to pick up Debian security updates. (The app runs on the uv-managed CPython
# that matches requires-python / .python-version, not on this image's Python.)
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

RUN apt-get update && apt-get install --no-install-recommends -y \
        libreoffice \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /usr/local/bin/

RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --create-home app

WORKDIR /app
RUN install -d -o app -g app /scrapped-data

COPY pyproject.toml uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project --extra cleaning

# unstructured >= 0.24 tokenizes with spaCy and downloads en_core_web_sm from
# GitHub on first use. Install it at build time (version and SHA-256 match
# unstructured 0.27.37's nlp/tokenize.py) so cleaning needs no runtime download.
# Re-check the version and SHA-256 on every unstructured upgrade.
ADD --checksum=sha256:1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85 \
    https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl \
    /tmp/en_core_web_sm-3.8.0-py3-none-any.whl
RUN uv pip install --python /opt/venv/bin/python /tmp/en_core_web_sm-3.8.0-py3-none-any.whl \
    && rm /tmp/en_core_web_sm-3.8.0-py3-none-any.whl

COPY cleaning/ /app/
# Shared outbound-request guard (also used by the scrapper).
COPY netguard/ /app/netguard/
USER 10001:10001

EXPOSE 8123

CMD ["uvicorn", "api.app:app", "--port", "8123", "--host", "0.0.0.0"]
