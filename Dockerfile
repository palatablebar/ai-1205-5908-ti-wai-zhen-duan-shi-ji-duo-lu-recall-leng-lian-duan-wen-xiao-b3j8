FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    IVD_DB_PATH=/app/var/ivd_recall.db \
    PORT=8000

WORKDIR /app

RUN mkdir -p /app/var

COPY src/ /app/src/
COPY tests /app/tests
COPY configs/ /app/configs/
COPY sample_data/ /app/sample_data/
COPY docs/ /app/docs/
COPY README.md pyproject.toml requirements.txt /app/

EXPOSE 8000

CMD ["python3", "-m", "ivd_kit_recall.server", "--host", "0.0.0.0", "--port", "8000"]
