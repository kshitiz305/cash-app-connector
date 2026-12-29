FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src:/app \
    METRICS_HOST=0.0.0.0 \
    METRICS_PORT=9090

WORKDIR /app

COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr
RUN pip install --no-cache-dir -r requirements.txt

COPY adapter.py ./
COPY src ./src
COPY mock_netsuite ./mock_netsuite
COPY config ./config
COPY evals/fixtures ./evals/fixtures

# Non-root runtime user. /state holds SQLite, reports and the mock ERP store.
RUN useradd --create-home --uid 10001 adapter \
    && mkdir -p /state/reports /data \
    && chown -R adapter:adapter /state /app
USER adapter

VOLUME ["/state"]

EXPOSE 9090
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-m", "cash_adapter.healthcheck"]

ENTRYPOINT ["python", "adapter.py"]
CMD ["daemon", "--customer", "customer-a"]
