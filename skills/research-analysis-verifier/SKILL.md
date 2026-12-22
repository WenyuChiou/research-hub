---
name: research-analysis-verifier
description: Run deterministic Stage 4-6 checks for data/split leakage, impossible statistics, run provenance, and figure-to-result consistency before drafting manuscripts. Use when asked to "verify my experiments", "check for split leakage", "audit data and stats before writing", or "validate results and figures". NOT for extracting .paper/claims.yml (`paper-memory-builder`) or editing prose (`academic-writing-skills`).
---

# research-analysis-verifier

Stage 4–6 empirical gatekeeper. Runs `research-hub context check-analysis` first, then applies targeted domain checks so split leakage, impossible bounds, broken artifacts, or contradicting numbers are caught before drafting.

## Scope & Handoff

| Task | Use This Skill | Not Here |
|---|---|---|
| Verify datasets, splits, stats, runs & figure numbers | `research-analysis-verifier` | — |
| Extract manuscript `.paper/claims.yml` / `.paper/figures.yml` | — | `paper-memory-builder` |
| Draft, revise, or polish manuscript sections | — | `academic-writing-skills` |
| Verify NotebookLM source brief against papers | — | `notebooklm-brief-verifier` |

## 3-Step Workflow (Two-Pass Ordering with `paper-memory-builder`)

1. **Pass 1 (Stage 5, before `paper-memory-builder`):** Run `DATA`/`STATS`/`RUNS` checks first so empirical outputs are clean before writing `.paper/claims.yml` and `.paper/figures.yml`.
2. **Pass 2 (Stage 6/7, after `paper-memory-builder` and before drafting/submission):** Run the full deterministic CLI gate (including `FIGURES`) and write the snapshot report:
   ```bash
   research-hub context check-analysis --project .
   # Or standalone entry point / strict JSON report:
   research-hub-check-analysis --project . --strict --write-report .research/analysis_audit.json
   ```
3. **Apply the domain sanity pack** from `references/domain-packs.md` (`ML/AI`, `Econometrics/Causal`, `Biostatistics/Clinical`, `Psychometrics/Survey`, or `Qualitative/Mixed-Methods/Conceptual`) for checks the CLI flags or cannot see in code. For qualitative/conceptual studies without quantitative `results/`, hand off `manuscript_check.py --analysis-waiver "not-applicable: qualitative study"` once the qualitative pack passes.
4. **Emit a 1-screen verdict** showing the 4 gate statuses (`DATA`, `STATS`, `RUNS`, `FIGURES`), exact failing files/metrics, and one next action.

## What Each Gate Verifies

| Gate | Deterministic Checks | Typical `FAIL` |
|---|---|---|
| `DATA` | Manifest existence, 0-row tables, duplicate IDs, train/val/test ID overlap, `NaN`/`Inf` | Shared subject IDs across train & test |
| `STATS` | `p`/AUC/acc/`R²` bounds, `CI_low <= est <= CI_high`, `SD/SE >= 0`, `N` match | `ci_low > estimate` or reported `N > dataset rows` |
| `RUNS` | `.research/experiment_matrix.yml`, run receipts, `claims.yml` artifact paths, seeds | Missing/empty output or workspace path escape |
| `FIGURES` | `.paper/figures.yml` asset existence/size, duplicate IDs, `supports_claims`, `key_numbers`, `supp_file` hash (warns `FIGURES.UNHASHED_SUPP_SENTINEL` on bare `embedded-in-supporting-information`) | `key_numbers` metric disagrees with `results/*.json` |

## Strict Rules

- **Do not invent** missing metrics, p-values, confidence intervals, sample sizes, or artifacts.
- Report unrun checks or absent files as `SKIP` or `FAIL`, never as passed.
- Keep default reports concise (`<= 20` lines summary + exact failing paths/codes); write `.research/analysis_audit.json` only when asked or via `--write-report`.

## References

- `references/domain-packs.md` — compact Stage 4–6 checklists by research domain
- `references/analysis-audit.schema.json` — JSON Schema for `--json` and `--write-report`
