# uptime-sentinel developer tasks. `make help` lists them.
VENV    ?= .venv
PY      := $(VENV)/bin/python
BIN     := $(VENV)/bin
COMPOSE ?= docker compose

# Local dev defaults: SQLite + inline checks, no Redis needed.
DEV_ENV := DATABASE_URL=$${DATABASE_URL:-sqlite:///./sentinel.db} SENTINEL_QUEUE_MODE=$${SENTINEL_QUEUE_MODE:-inline}

.DEFAULT_GOAL := help
.PHONY: help venv install dev scheduler worker test cov lint fmt typecheck check migrate \
        seed-demo agent-dry-run up down logs ps compose-migrate compose-seed clean

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

venv: ## Create the project-local virtualenv (.venv) with uv
	test -d $(VENV) || uv venv $(VENV) --python 3.12

install: venv ## Install the package and dev tools into .venv
	uv pip install --python $(PY) -e '.[dev]'

dev: migrate ## Run the API with autoreload on SQLite (http://localhost:8000)
	$(DEV_ENV) $(BIN)/uvicorn uptime_sentinel.main:app --reload --port 8000

scheduler: ## Run the scheduler (inline mode runs checks itself; rq mode needs Redis)
	$(DEV_ENV) $(BIN)/sentinel scheduler

worker: ## Run an RQ worker (needs Redis)
	$(BIN)/sentinel worker

test: ## Run the test suite (SQLite + mocks)
	$(BIN)/pytest

cov: ## Run tests with a coverage report
	$(BIN)/pytest --cov --cov-report=term-missing

lint: ## Ruff lint + format check
	$(BIN)/ruff check .
	$(BIN)/ruff format --check .

fmt: ## Auto-format and fix lint issues
	$(BIN)/ruff format .
	$(BIN)/ruff check --fix .

typecheck: ## mypy (strict)
	$(BIN)/mypy

check: lint typecheck test ## Everything CI runs locally

migrate: ## Apply database migrations (uses DATABASE_URL, default SQLite)
	$(DEV_ENV) $(BIN)/alembic upgrade head

seed-demo: migrate ## Create demo monitors + agent, plus 90 days of SYNTHETIC history
	$(DEV_ENV) $(BIN)/sentinel seed-demo --with-history

agent-dry-run: ## Print the payload the server agent would send from this machine
	$(PY) agent/sentinel_agent.py --dry-run

up: ## Build and start the full stack (postgres, redis, migrate, api, scheduler, worker)
	@test -f .env || (cp .env.example .env && echo "created .env from .env.example - set SENTINEL_API_TOKEN")
	$(COMPOSE) up -d --build

down: ## Stop the stack (keeps volumes)
	$(COMPOSE) down

logs: ## Follow logs from the stack
	$(COMPOSE) logs -f --tail=100

ps: ## Show stack status
	$(COMPOSE) ps

compose-migrate: ## Run migrations inside the stack
	$(COMPOSE) run --rm migrate

compose-seed: ## Seed demo data inside the stack
	$(COMPOSE) run --rm api sentinel seed-demo --with-history

clean: ## Remove tool caches and the local SQLite database
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage sentinel.db
