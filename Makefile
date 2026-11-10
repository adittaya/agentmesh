.PHONY: help install dev bridge api test lint cleanup docker-build

PYTHON ?= .venv/bin/python
PIP ?= .venv/bin/pip
UVICORN ?= .venv/bin/uvicorn
PYTEST ?= .venv/bin/pytest

help:
	@echo "Sandbox Commander Makefile"
	@echo "  make install     Install Python virtualenv and Node dependencies"
	@echo "  make dev         Start both bridge and FastAPI in development mode"
	@echo "  make bridge      Start Node bridge alone"
	@echo "  make api         Start FastAPI alone"
	@echo "  make test        Run Python unit and integration tests"
	@echo "  make cleanup     Purge expired dropzone files manually"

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

cleanup:
	$(PYTHON) scripts/cleanup.py
