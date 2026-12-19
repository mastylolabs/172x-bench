.PHONY: install sync format format-check lint type test complexity gate build todo
install sync:
	uv sync --python 3.13 --locked --dev
format:
	uv run ruff format .
format-check:
	uv run ruff format --check .
lint:
	uv run ruff check .
type:
	uv run mypy .
test:
	uv run pytest
complexity:
	uv run python quality_bounds.py
gate:
	$(MAKE) format
	$(MAKE) lint
	$(MAKE) type
	$(MAKE) test
	$(MAKE) complexity
build:
	uv build
todo:
	@cat TODO.md
