FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

RUN apt-get update && apt-get install --no-install-recommends -y \
        libreoffice \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.8 /uv /uvx /usr/local/bin/

WORKDIR /app
RUN mkdir /scrapped-data

COPY pyproject.toml uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project --extra cleaning

# unstructured >= 0.24 tokenizes with spaCy and downloads en_core_web_sm from
# GitHub on first use. Install it at build time (version and SHA-256 match
# unstructured 0.24.1's nlp/tokenize.py) so cleaning needs no runtime download.
ADD --checksum=sha256:1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85 \
    https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl \
    /tmp/en_core_web_sm-3.8.0-py3-none-any.whl
RUN uv pip install --python /opt/venv/bin/python /tmp/en_core_web_sm-3.8.0-py3-none-any.whl \
    && rm /tmp/en_core_web_sm-3.8.0-py3-none-any.whl

COPY cleaning/ /app/

EXPOSE 8123

CMD ["uvicorn", "api.app:app", "--port", "8123", "--host", "0.0.0.0"]
