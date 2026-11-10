FROM node:22-bookworm-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Python is only used for the FastAPI control plane. The bridge stays on Node.
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv curl \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY bridge/package.json bridge/package-lock.json ./bridge/
RUN cd bridge && npm ci --omit=dev

COPY app ./app
COPY bridge/src ./bridge/src
COPY scripts/serve_prod.sh ./scripts/serve_prod.sh
COPY AGENT.md README.md ./
RUN chmod +x scripts/serve_prod.sh \
    && mkdir -p data storage/drops \
    && chown -R node:node /app

USER node
EXPOSE 8000

CMD ["./scripts/serve_prod.sh"]
