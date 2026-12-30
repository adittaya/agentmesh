.PHONY: help install dev api test node-test lint cleanup https mcp-e2e d1-migrations d1-export d1-migrate db-parity db-cleanup db-cleanup-apply

PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip
UVICORN ?= .venv/bin/uvicorn
PYTEST ?= .venv/bin/pytest
RUFF ?= .venv/bin/ruff


help:
	@echo "AgentMesh Makefile"
	@echo "  make install     Install Python virtualenv"
	@echo "  make dev         Start FastAPI in development mode"
	@echo "  make api         Start FastAPI alone"
	@echo "  make test        Run Python unit and integration tests"
	@echo "  make node-test   Run Cloudflare edge worker tests"
	@echo "  make lint        Run Ruff against app, tests and scripts"
	@echo "  make cleanup     Purge expired dropzone files manually"
	@echo "  make https       Expose the real API over a free public HTTPS tunnel"
	@echo "  make mcp-e2e     Run the live production MCP artifact E2E (Tigris)"
	@echo "  make d1-migrations  Apply worker/migrations/*.sql to remote D1"
	@echo "  make d1-export   Export Postgres metadata to build/d1-export.sql"
	@echo "  make d1-migrate  Export Postgres metadata and apply it to remote D1"
	@echo "  make db-parity   Verify Supabase/Postgres schema matches ORM models"
	@echo "  make db-cleanup  Preview expired telemetry rows (dry run)"
	@echo "  make db-cleanup-apply  Delete expired telemetry rows in bounded batches"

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

node-test:
	node --check cloudflare/pages/_worker.js
	node --test cloudflare/pages/test/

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

db-parity:
	$(PYTHON) scripts/verify_schema_parity.py

db-cleanup:
	$(PYTHON) scripts/cleanup_database.py

db-cleanup-apply:
	$(PYTHON) scripts/cleanup_database.py --apply
