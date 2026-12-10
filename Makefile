.PHONY: help install dev api test lint cleanup demo deploy-hosting https mcp-e2e d1-migrations d1-export d1-migrate

PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip
UVICORN ?= .venv/bin/uvicorn
PYTEST ?= .venv/bin/pytest
RUFF ?= .venv/bin/ruff
FIREBASE_PROJECT ?= sandbox-commander-9f3a

help:
	@echo "AgentMesh Makefile"
	@echo "  make install     Install Python virtualenv"
	@echo "  make dev         Start FastAPI in development mode"
	@echo "  make api         Start FastAPI alone"
	@echo "  make test        Run Python unit and integration tests"
	@echo "  make lint        Run Ruff against app, tests and scripts"
	@echo "  make cleanup     Purge expired dropzone files manually"
	@echo "  make https       Expose the real API over a free public HTTPS tunnel"
	@echo "  make mcp-e2e     Run the live production MCP artifact E2E (Tigris)"
	@echo "  make d1-migrations  Apply worker/migrations/*.sql to remote D1"
	@echo "  make d1-export   Export Postgres metadata to build/d1-export.sql"
	@echo "  make d1-migrate  Export Postgres metadata and apply it to remote D1"
	@echo "  make demo        Export the static Firebase Hosting demo"
	@echo "  make deploy-hosting  Build and deploy the static demo to Firebase Hosting"

install:
	python3 -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements-dev.txt

dev:
	bash scripts/dev.sh

api:
	$(UVICORN) app.main:app --host 127.0.0.1 --port 8000 --reload

test:
	$(PYTEST) -v

lint:
	$(RUFF) check app tests scripts

cleanup:
	$(PYTHON) scripts/cleanup.py

https:
	bash scripts/serve_https.sh

mcp-e2e:
	$(PYTHON) scripts/production_mcp_e2e.py

d1-migrations:
	npx --yes wrangler@4 d1 migrations apply agentmesh-db --remote \
		--config worker/wrangler.toml

d1-export:
	$(PYTHON) scripts/migrate_supabase_to_d1.py --out build/d1-export.sql

d1-migrate:
	$(PYTHON) scripts/migrate_supabase_to_d1.py --apply --remote

demo:
	$(PYTHON) scripts/export_static.py

deploy-hosting: demo
	firebase deploy --only hosting --project $(FIREBASE_PROJECT)
