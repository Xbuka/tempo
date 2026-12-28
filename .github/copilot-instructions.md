# Copilot Code Review Instructions — `tempo`

Follow `Xbuka/lago/REVIEW.md` and `Xbuka/lago/docs/standards/APP_PRACTICES.md` (`LAG-STD-001`). Humans remain accountable for merge approval; automated findings are advisory.

## Repository Role & Per-App Practices
- **`tempo` is the sole Python repository** (`uv`, DuckDB, Parquet) housing three distinct apps:
  - **`mefisto` (Medallion ETL):** Bronze strictly READ-ONLY (`DEFAULT_PROTECTED_PATHS` / `bronze_jail.py`); redact at Silver; enforce `ingested == silver + quarantine`; stdlib `OTLP/HTTP` (zero vendor SDKs).
  - **`saci` (Verifiers & Judge):** Vertical Slice + Hexagonal Port & Adapter under `src/tempo_data/saci/` (`port.py` pure `DecisionPort` + swappable `adapters/` selected via `--provider`). Never add vendor-coupled root modules. Judge stays fail-closed `advisory` until `judge_under_classification == 0` and `human_signed_off == true`.
  - **`palavras` (SLMs, `Laya`, RAG):** reproducible ML reading strictly from redacted **Gold** datasets with pinned seeds and schemas.
- **No Ollama** (local `$0` engine is Boiuna's `llm-homelab`/`capoeira`), **no vendor SDK lock-in**, **`<= 750` lines/file**, and **no benchmark arena code** (belongs in `paje`, zero Python).
- **HITL surfaces strictly in PR Artifacts** (`Review`, `Proof`, `Decisions`), never dumped into PR descriptions.
- **Zero secrets, PII, or local home paths** in code, tests, docs, or fixtures.

## Passes (Tag Every Finding)
- **Bugs:** logic errors, broken edge cases, delimiter/parsing regressions, missing fail-closed exits.
- **Security:** secret/PII leakage, unredacted text crossing Silver/Gold, Bronze RO bypasses, hardcoded home paths, `eval`/unsafe deserialization, workflow permission widening.
- **Compliance:** diff matches `Contract` (Intent, Spec, ACs, AST anchors, `verify_layers`), `lago/REVIEW.md`, `APP_PRACTICES.md`, and `lago/docs/glossary.yaml` terminology.

## Severity & Noise Cap
- Distinguish **Important** (breaks behavior, weakens Bronze RO/tests, leaks data/paths, violates invariants) vs **Nit** (minor polish).
- Report at most **5 nits** per pull request; summarize extras as a count.
- Do **not** report formatting/lint issues already enforced by `ruff`, generated files, lockfiles, `.storage/`, or legacy debt listed in `ADR-004` unless touched by the diff.
