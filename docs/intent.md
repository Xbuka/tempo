---
type: Intent
id: TEM-INT-001
title: "Repo Intent — tempo (Data, Evals & Intelligence)"
description: "Scope, sole-Python rule, Medallion data contract, measured-before-gating discipline, non-goals, and invariants for tempo (mefisto, saci, palavras)."
repo: tempo
pause: false
rag_index: true
tags: [boiuna, tempo, intent, python, medallion, evals, laya, rag]
related:
  - docs/vision/VISION.md
  - https://github.com/Xbuka/quilombo/blob/main/docs/intent.md
created: 2026-12-28
updated: 2026-12-28
---

# Repo Intent — `tempo`

> Local intent for **`tempo`**, governed by the global Boiuna direction in
> `Xbuka/quilombo` (`docs/intent.md`).

## 1. Purpose

Serve as Boiuna's **sole Python repository** (`uv`, DuckDB, Parquet): turn raw multi-repo
telemetry and sessions into trustworthy Gold datasets (**`mefisto`**), calibrate data
verifiers and the qualitative LLM Judge (**`saci`**), and power the lower tiers of the
Decision Ladder with local classifiers, `Laya`, SLMs, and grounded RAG (**`palavras`**).

## 2. Core Outcomes

1. **Medallion as a universal data contract:** Bronze (READ-ONLY from any repo) -> Silver
   (normalized, redacted, exact conservation) -> Gold (queryable DuckDB/Parquet serving
   cost metrics, rule scores, JIT context, and eval/training sets).
2. **Real guardrail calibration:** measure every rule in `chapeleira/capi` (`fire`,
   `false_block`, `cost`) so noisy checks are tuned or pruned instead of hurting velocity.
3. **Measured-before-gating intelligence:** never allow an LLM Judge, classifier, or `Laya`
   model to gate or route critical work without measured agreement on a real labeled gold
   set and fail-closed fallback.

## 3. Non-Goals

- **Sole Python repo:** non-data repos (`quilombo`, `chapeleira`, `escarlate`, `capoeira`,
  `paje`) do not adopt Python dependencies.
- Never acts as the neutral benchmark arena (that belongs to **`paje`**, Bun/TS + `mise`).
- Never runs an agent runtime loop (that belongs to `escarlate`).
- Never reimplements deterministic code gates owned by `chapeleira`.
- Never trains ML/classifiers without real labeled outcomes from `mefisto`.
- Never commits `.storage/` probe outputs or raw session data to git.

## 4. Non-Negotiable Invariants

1. **Bronze is strictly READ-ONLY:** enforce OS write-deny jail (macOS `sandbox-exec`) on
   `mefisto` ingestion runs; open SQLite sources with `?mode=ro`.
2. **Zero secret/PII leakage:** mandatory redaction before Silver, Gold, Quarantine, or
   optional external OTLP export (Datadog Student Pack).
3. **Exact conservation & idempotency:** 2x Medallion runs produce identical digests; missing
   coverage below threshold emits `insufficient_data` (fail closed), never silent pass.
4. **Judge safety:** `under_classification == 0` on risk paths; qualitative Judge evaluates
   only non-deterministic dimensions (architecture, clarity, cohesion, trade-offs).
5. **Kill switch:** respect `pause: true` in global or local intent.
