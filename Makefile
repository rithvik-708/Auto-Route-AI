# Unix/macOS/Git-Bash task runner. On Windows PowerShell use: .\tasks.ps1 <target>
PY ?= python3
VENV := gateway/.venv
ifeq ($(OS),Windows_NT)
	BIN := $(VENV)/Scripts
else
	BIN := $(VENV)/bin
endif

.PHONY: install dev test lint docker-up docker-down nim-test benchmark demo

install:
	$(PY) -m venv $(VENV)
	$(BIN)/python -m pip install --upgrade pip
	$(BIN)/python -m pip install -r gateway/requirements-dev.txt

dev:
	cd gateway && ../$(BIN)/python -m uvicorn app.main:app_factory --factory --reload --host 127.0.0.1 --port 8000 --no-access-log

# REQUIRE_SERVICES=1: tests needing Redis/Postgres fail (instead of skip) if those are down.
test:
	cd gateway && REQUIRE_SERVICES=1 ../$(BIN)/python -m pytest -q

lint:
	cd gateway && ../$(BIN)/python -m ruff check app tests ../scripts ../benchmarks && ../$(BIN)/python -m ruff format --check app tests ../scripts ../benchmarks

docker-up:
	docker compose up -d redis postgres
	docker compose ps

docker-down:
	docker compose down

nim-test:
	$(BIN)/python scripts/test_nim.py

benchmark:
	$(BIN)/python scripts/benchmark.py

demo:
	$(BIN)/python scripts/demo_traffic.py
