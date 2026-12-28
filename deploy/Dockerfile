# hybrid-rag-wiki: one image, five commands (serve, worker main, worker cpu, watch, db migrate).
FROM python:3.13-slim-trixie

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git openssh-client curl \
 && rm -rf /var/lib/apt/lists/*

ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ZARA_DATA_DIR=/var/lib/zara \
    ZARA_MODELS_DIR=/opt/models \
    ZARA_CONFIG=/etc/zara/zara.yaml

WORKDIR /app
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir -r /app/requirements.lock

# Pre-cache the default ONNX embedding model (~70 MB) so container cold starts
# never depend on HuggingFace availability at runtime.
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/opt/models')" \
 && chmod -R a+rX /opt/models

COPY pyproject.toml README.md /app/
COPY zara /app/zara
RUN pip install --no-cache-dir --no-deps /app

RUN useradd --system --uid 10001 --create-home --home-dir /home/zara --shell /usr/sbin/nologin zara \
 && install -d -o zara -g zara /var/lib/zara /var/lib/zara/site /var/lib/zara/sources
USER zara
EXPOSE 8080
CMD ["zara", "serve"]
