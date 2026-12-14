# Contributing to Taparash

Thanks for contributing to Taparash.

## Development setup

```bash
pip install -e .[dev]
```

Optional extras for broader local coverage:

```bash
pip install -e .[all,dev]
```

## Repository layout

- `src/taparash/` — package source
- `tests/` — maintained automated test suite
- `tests/legacy/` — migration-era coverage
- `examples/` — runnable examples
- `scripts/` — utility scripts
- `docs/` — specialized operational docs

## Local checks

Run before opening a PR:

```bash
pytest tests/ -q
python scripts/test_installation.py
python -m build
black src/taparash/ tests/
isort src/taparash/ tests/
flake8 src/taparash/ tests/ --max-line-length=100
mypy src/taparash --ignore-missing-imports --no-strict-optional
bandit -r src/taparash/ -c pyproject.toml
```

## Contribution rules

1. Add production code under `src/taparash/`.
2. Add or update tests under `tests/`.
3. Keep public exports deliberate in `src/taparash/__init__.py`.
4. Prefer package-relative imports inside package code.
5. Keep README as the canonical general project document.
6. Use `docs/` only for specialized operational material.

## Pull requests

Please keep pull requests focused. If a change mixes packaging, refactoring, and feature work, split it when practical.

Include:
- what changed
- why it changed
- how it was verified

## Security

Do not commit secrets, real tokens, customer data, or sensitive DLQ exports. Use synthetic examples and local test data only.
