# tempo — Agent Entrypoint (< 1 page)

- **Brain:** `Xbuka/lago` (`ref: main`) — read `AGENTS.md`, `STATUS.md`, `REVIEW.md`, `docs/standards/APP_PRACTICES.md` (`LAG-STD-001`), and `docs/glossary.yaml` (matched terms only).
- **Role:** **Sole Python repository** (`uv`, DuckDB, Parquet) hosting **3 distinct apps** with distinct styles:

| App | Domain | Architectural Style & Key Practice |
| --- | --- | --- |
| **`mefisto`** | Medallion ETL, telemetry, baselines, rule scoring, `OTLP/HTTP` export | Pipeline / Data Engineering — Bronze strictly **READ-ONLY**, redact at Silver, enforce `ingested == silver + quarantine`, quarantine corrupt inputs |
| **`saci`** | Verifiers, rubrics, gold sets, calibrated Judge & escalation | **Vertical Slice + Hexagonal Port & Adapter** (`src/tempo_data/saci/`) — pure `DecisionPort` + swappable `adapters/` (`gemini-decisions`, `jev`, `local-engine`, `command`) via `--provider` |
| **`palavras`** | SLMs, `Laya`, classifiers, calibration, RAG | Reproducible ML — train/evaluate strictly from redacted **Gold**, pin seeds & schemas |

## Commands
- After cloning, run `mise install` before the first commit: it installs the secret-scan Git hook.
- Format & lint: `uv run ruff format --check . && uv run ruff check .`
- Tests: `uv run pytest -q` (expect all green)
- Secret scan: `gitleaks detect --no-git --source . --config .gitleaks.toml --no-banner --redact`

## Conventions & Guardrails
- PR-only into `main` with Option A PR Artifacts (`Contract` + HEAD-pinned `Proof`, `Review`, `Decisions`). **All HITL review surfaces (`GOLD_REVIEW.md`, checklists) live strictly in PR Artifacts**, never dumped in PR descriptions.
- The `pr-artifacts` status turns green only when the four exist for HEAD and the review says approve; a `needs-owner` PR also waits for the owner's approval (LAG-ADR-016).
- Keep source files **`<= 750` lines**; **zero vendor SDKs** (stdlib HTTP / `OTLP/HTTP`); **zero Ollama** (local `$0` engine is Boiuna's `llm-homelab`/`capoeira`).
- **Bronze RO invariant:** never mutate raw sessions/traces/corpora and never weaken `DEFAULT_PROTECTED_PATHS` guards silently.
- Never commit `.storage/`, `__pycache__/`, or `*.pyc`; keep exact canary fingerprints in `.gitleaksignore`.
- **2-mistake rule:** add a line here only after an agent repeats the same mistake twice.

## Things Agents Get Wrong
- `tests/{test_evidence,test_skills_mcp,test_surface}.py` assert directly against `DEFAULT_PROTECTED_PATHS` in `src/tempo_data/evidence.py`; migrate both together in `beta` via `TEMPO_PROTECTED_PATHS`.
- Do not put neutral benchmark arena code here — it belongs in `paje` (zero Python).
- Do not add vendor-coupled modules (e.g., `gemini_decisions.py`) at `src/tempo_data/` root; implement `DecisionPort` under `src/tempo_data/saci/adapters/`.
