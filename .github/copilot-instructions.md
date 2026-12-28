# Copilot Code Review Instructions — `tempo`

Follow the shared policy in `Xbuka/lago/REVIEW.md` (`ref: main`). Humans remain accountable for merge approval; automated findings are advisory.

## Repository Role & Invariants
- **`tempo` is the sole Python repository** (`uv`, DuckDB, Parquet) housing `mefisto` (Medallion ETL), `saci` (verifiers & measured Judge), and `palavras` (SLMs, `Laya`, classifiers, RAG).
- **Bronze RO is non-negotiable:** never mutate raw sessions, traces, or corpora, and never weaken `DEFAULT_PROTECTED_PATHS` / `TEMPO_PROTECTED_PATHS` / `bronze_jail.py` guards.
- **No benchmark arena code here:** neutral paired benchmarks belong in `paje` (zero Python).
- **Zero secrets, PII, or local home paths** in code, tests, docs, or fixtures.

## Passes (Tag Every Finding)
- **Bugs:** logic errors, broken edge cases, delimiter/parsing regressions, missing fail-closed exits.
- **Security:** secret/PII leakage, unredacted text crossing Silver/Gold, Bronze RO bypasses, hardcoded home paths, `eval`/unsafe deserialization, workflow permission widening.
- **Compliance:** diff matches `Contract` (Intent, Spec, ACs, AST anchors, `verify_layers`), `lago/REVIEW.md`, and `lago/docs/glossary.yaml` terminology.

## Severity & Noise Cap
- Distinguish **Important** (breaks behavior, weakens Bronze RO/tests, leaks data/paths, violates invariants) vs **Nit** (minor polish).
- Report at most **5 nits** per pull request; summarize extras as a count.
- Do **not** report formatting/lint issues already enforced by `ruff`, generated files, lockfiles, `.storage/`, or legacy debt listed in `ADR-004` unless touched by the diff.
