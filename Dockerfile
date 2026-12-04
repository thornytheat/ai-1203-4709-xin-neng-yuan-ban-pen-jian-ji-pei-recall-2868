FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    ABPR_HOST=0.0.0.0 \
    ABPR_PORT=8000 \
    ABPR_CONFIG_DIR=/app/configs \
    ABPR_SEED_DIR=/app/sample_data \
    ABPR_RUNTIME_DIR=/app/runtime

WORKDIR /app

COPY requirements.txt ./
COPY pyproject.toml ./
COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/runtime

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1

CMD ["python", "-m", "auto_body_part_recall.main_cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
