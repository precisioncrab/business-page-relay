FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RELAY_CONFIG_PATH=/data/relay.yaml \
    RELAY_DB_PATH=/data/relay.db

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 relay \
    && mkdir -p /data \
    && chown relay:relay /data
USER relay

VOLUME ["/data"]

ENTRYPOINT ["business-page-relay"]
CMD ["run"]
