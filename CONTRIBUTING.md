# Contributing to `hass-mymeter`

Contributions, bug reports, and improvements are welcome!

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

If you want to run live verification against your own MyMeter portal:

```bash
cp secrets.json.example secrets.json
# Edit secrets.json with your portal URL, credentials, and timezone
```

`secrets.json` is listed in `.gitignore` — **never commit credentials, personal addresses, account numbers, or utility-specific data**.

## Running Checks

Before opening a pull request, ensure all checks pass:

```bash
pytest
ruff check .
ruff format --check .
mypy
```

To verify against a live portal without Home Assistant:

```bash
python scripts/verify_portal.py --secrets secrets.json
pytest -m live
```

## Coding Standards

- Keep `custom_components/mymeter/api.py`, `const.py`, `exceptions.py`, `models.py`, and `statistics.py` free of Home Assistant imports.
- All new test fixtures must be synthetic and PII-free.
- Any new sensor or config flow key must be added to both `custom_components/mymeter/strings.json` and `custom_components/mymeter/translations/en.json`.
- Follow the protocol and anti-double-counting invariants documented in [AGENTS.md](AGENTS.md).

## Release & Marketplace Deployment Process

1. Bump the version in `custom_components/mymeter/manifest.json` and `pyproject.toml`.
2. Verify CI passes on `main` (tests, `ruff`, `mypy`, `hassfest`, and Marketplace/HACS validation).
3. Publish a GitHub Release with a matching semantic version tag (e.g., `v0.1.0`). The Home Assistant Marketplace reads `hacs.json` and automatically surfaces new GitHub releases under **Settings → Updates**.
