<!-- tempo PR template: sole Python repo — Data/Medallion (mefisto), measured Judge/Evals (saci), SLMs/Laya/RAG (palavras). Keep concise; full audit detail lives in PR Artifacts (`Contract` + mandatory `Proof`). -->

## Intent & Spec Traceability
- **Milestone / Spec / Task:** `<TEM-M-... / TEM-S-... / TEM-T-...>` (Issue/Link)
- **Why:** <1–2 sentences on the data, eval, or intelligence problem solved and impact>

## Execution & Routing Summary
- **Agent / Model:** <e.g., Claude / Codex / Antigravity / grio>
- **Cost / Run Record:** <`record_id`, `cache_mode`, USD or `N/A — deterministic/local`>
- **Scope:** <Affected `src/tempo_data/`, `tests/`, or AST symbols — no line numbers>
- **Key Decisions:** <ETL schema, redaction, calibration, or model routing choices>

## Risk & Review Focus (Where to Look)
- **Blast Radius:** <Low / Medium / High — Silver/Gold datasets, downstream rule scores, or Judge calibration>
- **Bronze RO Invariant:** <Confirm raw Bronze inputs remain strictly READ-ONLY and untracked>
- **Security & Auth Impact:** <PII/secret redaction, `gitleaks`, zero hardcoded local home paths>
- **Uncertainties / Trade-offs:** <Gold-set sample size, metric drift, or deferred env/config migrations>

## Verification & Gates

### Core (Required)
- [ ] Format & lint passed (`uv run ruff format --check . && uv run ruff check .`)
- [ ] Test suite passed (`uv run pytest -q`)
- [ ] Spec ACs, ADLC contracts & `gitleaks` passed (`validate_adlc.ts && gitleaks detect`)
- [ ] PR Artifacts published: `Contract` + **mandatory `Proof`** (HEAD SHA)

### Extended Layers (Required only when declared in Spec `verify_layers` — else `N/A`)
| Layer | Status | Command / Proof Artifact |
| --- | --- | --- |
| Contract / Medallion Conservation (Bronze → Silver → Gold) | `PASS` / `N/A` | |
| Judge Calibration (human gold agreement, `under_classification == 0`) | `PASS` / `N/A` | |
| Property / Fuzz (`Hypothesis`) | `PASS` / `N/A` | |
| Mutation (`mutmut`) | `PASS` / `N/A` | |
| Performance / ETL Throughput | `PASS` / `N/A` | |
| Formal / Symbolic (`CrossHair` / `Hypothesis`) | `PASS` / `N/A` | |
| Security / Redaction & Supply Chain (`osv-scanner`) | `PASS` / `N/A` | |
| Release Dry-Run (`milestone_release.ts --dry-run` + `SHA256SUMS`) | `PASS` / `N/A` | |
