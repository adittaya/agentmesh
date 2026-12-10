FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# FastAPI control plane only. Sandboxes run on Google Colab (the CodeSandbox
# Node bridge was retired in Dec 2026), so this image is Python-only.
RUN python3 -m venv /opt/venv
COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY scripts/serve_prod.sh ./scripts/serve_prod.sh
COPY AGENT.md README.md ./
RUN chmod +x scripts/serve_prod.sh \
    && mkdir -p data storage/drops \
    && useradd --create-home appuser \
    && chown -R appuser:appuser /app

USER appuser
EXPOSE 8000

CMD ["./scripts/serve_prod.sh"]
