---
type: Vision
id: TEM-VIS-001
title: "Repo Vision — tempo (mefisto, saci & palavras)"
description: "Medallion data contract architecture, Decision Ladder tiers, qualitative Judge calibration, and real consumers across the Boiuna ecosystem."
repo: tempo
rag_index: true
tags: [boiuna, tempo, vision, mefisto, saci, palavras, medallion, decision-ladder]
related:
  - docs/intent.md
  - https://github.com/Xbuka/quilombo/blob/main/docs/vision/VISION.md
created: 2026-12-28
updated: 2026-12-28
---

# Repo Vision — `tempo`

> *O Dono do Tempo* (Book 3): *"time is relentless"* and *"words have power"*. Data flows
> across time from raw Bronze to trustworthy Gold; intelligence only acts on measured truth.
> **`tempo` is the sole Python repo in Boiuna.**

## 1. Internal Apps

| App | Responsibility | Key Outputs |
| --- | --- | --- |
| **`mefisto`** | Medallion ETL as a **data contract** (not rigid folders): ingests `agentsview`, `run_record/1`, OTLP JSONL, CI/git events, and `paje` outputs; redacts PII/secrets; computes `verified_changes / USD`, `defect_recurrence_rate`, per-rule score (`fire`, `false_block`, `cost`), and JIT session index | Silver/Gold Parquet + DuckDB views + optional OTLP/Datadog export |
| **`saci`** | Specialized data/ETL/API/UI verifiers + **qualitative Judge calibration** (rubric as data, human gold set, agreement per dimension, false block, false pass, `under_classification == 0`) + converts real friction traces into regression tests | Calibration matrix + regression fixtures + `verify/2` reports |
| **`palavras`** | **Decision Ladder intelligence:** local classifiers and `Laya` (risk class, model tier, route/profile, human-in-loop trigger), SLMs via `capoeira`, doc-grounded RAG/knowledge packs with provenance/version, and scoped OKF memory (session/project/user) | Versioned weights, route predictions, cited guidance, memory bundles |

## 2. Medallion Data Contract & Consumer Flow

```mermaid
flowchart LR
    subgraph BR["Bronze (READ-ONLY, multi-repo)"]
        B1["agentsview (80+ agents)"]
        B2["run_record/1 (chapeleira / paje)"]
        B3["OTLP JSONL (traces and spans)"]
        B4["CI / Git / Benchmark outputs"]
    end

    subgraph SI["Silver (Normalized and Redacted)"]
        S1["mefisto: schema check + secret/PII redaction + exact conservation"]
    end

    subgraph GO["Gold (DuckDB / Parquet Contracts)"]
        G1["North-star metrics (USD/verified change, recurrence)"]
        G2["Rule scores (fire, false_block, cost)"]
        G3["JIT context (past sessions + cited docs)"]
        G4["Labeled datasets (evals + ML training)"]
    end

    subgraph OUT["Real Consumers"]
        O1["chapeleira/viny (JIT context)"]
        O2["chapeleira/capi (tune/prune rules)"]
        O3["tempo/palavras (Laya, SLMs, classifiers, RAG)"]
        O4["tempo/saci (gold-set Judge + regressions)"]
        O5["Optional OTLP exporter (Datadog / Grafana / Jaeger)"]
    end

    BR --> SI --> GO
    G1 --> O5
    G2 --> O2
    G3 --> O1
    G4 --> O3
    G4 --> O4
```

## 3. Decision Ladder (Cheapest Sufficient Intelligence)

1. **Tier 0 — Deterministic (`chapeleira`):** compilers, types, linters, schemas, contracts.
2. **Tier 1 — Local Classifiers / `Laya` / SLMs (`palavras`):** fast, cheap routing for
   repeated decisions with observable labels; low confidence falls through (fail-closed).
3. **Tier 2 — Calibrated Judge (`saci` — JEV/Cleff):** qualitative triage and review
   (architecture, clarity, cohesion, trade-offs) with confidence and System-2 escalation.
4. **Tier 3 — Frontier LLM:** open reasoning, design, hard coding, and escalations.

## 4. Storage Evolution & Student Pack Portability

- Default storage: local `.storage/` Parquet/DuckDB + append-only JSONL.
- Optional exporter: **Datadog** (Student Pack) via standard OTLP without coupling core.
- Future scale trigger (~1M records or multi-writer): plug **Postgres** or **MongoDB Atlas**
  (Student Pack) behind a Storage Port; schemas stay unchanged.

## 5. Pruning Direction (from Existing Code)

- Remove tracked `.storage/judge/eval_probe.json` from git immediately and enforce `.gitignore`.
- Replace duplicated local `schemas/` copies with canonical references to `quilombo`.
- Separate live `mefisto`/`saci`/`palavras` modules from retired experiments (`dream`,
  `harness2`, unverified mocks), keeping only code backed by real tests and measured value.
