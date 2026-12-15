.PHONY: install lint typecheck test seed db-up eval-golden eval-synthetic eval-all results-table ladder-table trace-numbers

VENV := .venv
BIN := $(VENV)/bin

install:
	uv venv $(VENV) --python 3.12 --allow-existing
	uv pip install --python $(BIN)/python -e ".[dev]"

lint:
	$(BIN)/ruff check .
	$(BIN)/ruff format --check .

typecheck:
	$(BIN)/mypy homeops evals api tests

test:
	$(BIN)/pytest

seed:
	$(BIN)/python -m homeops.seed

db-up:
	docker compose up -d

eval-golden:
	$(BIN)/python -m evals.harness --suite golden --k 5

eval-synthetic:
	$(BIN)/python -m evals.generate --count 200 --seed 12345
	$(BIN)/python -m evals.harness --suite synthetic --k 1

eval-all: eval-golden eval-synthetic

results-table:
	PYTHONPATH=. $(BIN)/python scripts/update_readme_tables.py --target results

ladder-table:
	PYTHONPATH=. $(BIN)/python scripts/update_readme_tables.py --target ladder

trace-numbers:
	PYTHONPATH=. $(BIN)/python scripts/trace_numbers.py
