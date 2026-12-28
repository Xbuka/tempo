# tempo — Agent Entrypoint (< 1 page)

- **Brain:** `Xbuka/lago` (`ref: main`) — read `AGENTS.md`, `STATUS.md`, `REVIEW.md`, `docs/glossary.yaml` (matched terms only), and `docs/adr/ADR-004-alpha-snapshot-and-beta-backlog.md`.
- **Role:** **Sole Python repository** (`uv`, DuckDB, Parquet) — Medallion ETL (`mefisto`), verifiers & measured Judge (`saci`), SLMs/`Laya`/RAG (`palavras`).

## Commands
- Format & lint: `uv run ruff format --check . && uv run ruff check .`
- Tests: `uv run pytest -q` (expect all green)
- Secret scan: `gitleaks detect --no-git --source . --config .gitleaks.toml --no-banner --redact`

## Conventions & Guardrails
- PR-only into `main` with Option A PR Artifacts (`Contract` + mandatory HEAD-pinned `Proof`, `Review`, `Decisions`).
- **Bronze RO invariant:** never mutate raw sessions/traces/corpora and never weaken `DEFAULT_PROTECTED_PATHS` guards silently.
- Never commit `.storage/`, `__pycache__/`, or `*.pyc`; keep exact canary fingerprints in `.gitleaksignore`.
- **2-mistake rule:** add a line here only after an agent repeats the same mistake twice.

## Things Agents Get Wrong
- `tests/{test_evidence,test_skills_mcp,test_surface}.py` assert directly against `DEFAULT_PROTECTED_PATHS` in `src/tempo_data/evidence.py`; migrate both together in `beta` via `TEMPO_PROTECTED_PATHS`.
- Do not put neutral benchmark arena code here — it belongs in `paje` (zero Python).
