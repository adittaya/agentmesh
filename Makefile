.PHONY: help install dev bridge api test lint cleanup demo deploy-hosting e2e prod-test https

PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip
UVICORN ?= .venv/bin/uvicorn
PYTEST ?= .venv/bin/pytest
RUFF ?= .venv/bin/ruff
FIREBASE_PROJECT ?= sandbox-commander-9f3a

help:
	@echo "Sandbox Commander Makefile"
	@echo "  make install     Install Python virtualenv and Node dependencies"
	@echo "  make dev         Start both bridge and FastAPI in development mode"
	@echo "  make bridge      Start Node bridge alone"
	@echo "  make api         Start FastAPI alone"
	@echo "  make test        Run Python unit and integration tests"
	@echo "  make lint        Run Ruff against app, tests and scripts"
	@echo "  make cleanup     Purge expired dropzone files manually"
	@echo "  make e2e         Run the Node bridge in mock mode and exercise the API"
	@echo "  make prod-test   Run scripts/production_test.py against a live bridge"
	@echo "  make https       Expose the real API over a free public HTTPS tunnel"
	@echo "  make demo        Export the static Firebase Hosting demo"
	@echo "  make deploy-hosting  Build and deploy the static demo to Firebase Hosting"

install:
	python3 -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements-dev.txt
	cd bridge && npm install

dev:
	bash scripts/dev.sh

bridge:
	cd bridge && npm start

api:
	$(UVICORN) app.main:app --host 127.0.0.1 --port 8000 --reload

test:
	$(PYTEST) -v

lint:
	$(RUFF) check app tests scripts

cleanup:
	$(PYTHON) scripts/cleanup.py

e2e:
	$(PYTHON) scripts/e2e_smoke.py

prod-test:
	$(PYTHON) scripts/production_test.py

https:
	bash scripts/serve_https.sh

demo:
	$(PYTHON) scripts/export_static.py

deploy-hosting: demo
	firebase deploy --only hosting --project $(FIREBASE_PROJECT)
