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

Releases are automated via `.github/workflows/release.yml` (backed by `scripts/bump_version.py`):

1. When changes under `custom_components/mymeter/`, `hacs.json`, or `pyproject.toml` are pushed to `main`/`master`, the Release workflow runs `ruff`, `mypy`, and `pytest`.
2. If no `v*` tag exists yet, it publishes the initial `v0.1.0` release. On subsequent pushes, it automatically increments the version based on Conventional Commits (`feat:` → minor, `BREAKING CHANGE:` / `!:` → major, everything else → patch), commits the updated `manifest.json` and `pyproject.toml`, pushes tag `vX.Y.Z`, and publishes a GitHub Release with categorized release notes.
3. You can also trigger the **Release** workflow manually via **Actions → Release → Run workflow** to pick `patch`/`minor`/`major`, specify an explicit version, or publish a pre-release. Add `[skip release]` to a commit message to skip an automatic release.
4. To preview a version bump and release notes locally before pushing:

   ```bash
   python scripts/bump_version.py --dry-run
   ```
