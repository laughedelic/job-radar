# Contributing to Job Radar

Contributions are welcome. Keep changes focused, tested, and aligned with the project scope.

## Scope

- **In scope**: freehire vacancy discovery, multi-user FastAPI/Jinja2/SQLite dashboard, configurable criteria/weights, encrypted per-account BYOK Anthropic/Telegram credentials, budgeted AI evaluation, plain notes, manual application tracking, and optional email/Telegram digests.
- **Out of scope**: automatic job applications, web crawlers or company web research, company-level AI scoring, external CDNs, or a frontend build pipeline.

## Local setup & tests

```bash
uv sync --frozen
uv run --offline --frozen pytest -q -n auto --dist worksteal -m 'not browser'
uv run --frozen python scripts/schema_inventory.py --check
uv build
# Optional Playwright browser checks:
RUN_BROWSER=1 uv run --frozen pytest -q -n 3 --dist worksteal -m 'browser and not benchmark'
```

- All automated tests use mocked HTTP transports—never spend real API credits or send live messages in tests.
- Schema changes must add a new forward-only SQL file in `src/job_radar/storage/migrations/` and regenerate `docs/schema-inventory.md` via `uv run python scripts/schema_inventory.py`.

## Pull requests

1. Branch off `main` with a descriptive name.
2. Include tests for new behavior or bug fixes and verify locally before pushing.
3. Update relevant guides in `docs/` (and add an ADR in `docs/adr/` for architectural changes).

## CI/CD & releases

- **PR checks (`.github/workflows/checks.yml`)**: Runs offline tests, schema inventory verification, two balanced Playwright browser shards, an isolated rendering benchmark, `uv build`, and Docker Compose validation. Docs-only PRs take a fast path.
- **Releases**: Job Radar follows [Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH` in `pyproject.toml`) with Git tags (`vX.Y.Z`) and GitHub Releases. `.github/workflows/deploy.yml` is the maintainer's automated production release hook; self-hosters update by pulling `main` (or a release tag) and running `docker compose up --build -d`.

For detailed engineering invariants and subsystem contracts, see [AGENTS.md](AGENTS.md).
