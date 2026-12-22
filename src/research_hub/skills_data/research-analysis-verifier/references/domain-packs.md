# Stage 4-6 Domain Verification Packs

Load only the section matching the active study after running `research-hub context check-analysis`.

## 1. ML / AI Evaluation
- Preprocessing (scalers, imputers, PCA, target encoders) fit on train fold only.
- Time-series / grouped data uses blocked or group-aware splits (`DATA.SPLIT_LEAKAGE` catches shared IDs).
- Tuned hyperparameters selected on validation, never test; seed sensitivity (`>= 3` seeds for stochastic claims) noted.
- Baselines use matched compute, budgets, and prompt/eval templates.

## 2. Econometrics / Causal Panel
- Standard errors clustered at treatment/assignment level (not default homoskedastic OLS when clustered).
- Fixed effects match the identification claim; pre-trend event-study leads shown before claiming DiD parallel trends.
- Sample attrition (`N` drop across regression specs) explained explicitly in notes.
- Weights (`survey` / `IPW`) match target estimand.

## 3. Biostatistics / Clinical
- Primary vs secondary endpoints separated cleanly; multiplicity correction applied when testing `>= 2` endpoints (`STATS.UNADJUSTED_MULTIPLICITY`).
- Intention-to-treat (ITT) vs per-protocol counts match CONSORT / study flow.
- Hazard/odds/risk ratios always pair point estimates with 95% CIs (`STATS.CI_BOUNDS`).
- Missingness handling (complete-case vs MI) matches pre-specified protocol.

## 4. Psychometrics / Survey
- CFA/SEM fit indices (`CFI`, `TLI`, `RMSEA`, `SRMR`) checked on full sample without undisclosed parceling/post-hoc MI overfitting.
- Composite reliability (`alpha` / `omega`) reported per multi-item factor; reverse-coded items verified before scoring.
- Common-method bias and measurement invariance tested before cross-group comparisons.

## 5. Qualitative, Mixed-Methods & Conceptual Studies
- Codebook version and revision log locked before finalizing thematic claims.
- Inter-coder agreement, audit trail, or reflexivity/memo trail documented for qualitative coding claims.
- Every direct participant or primary-text quote traces back to an exact interview/document locator without altering meaning.
- For purely qualitative or conceptual manuscripts lacking quantitative `results/`, do not fabricate empty CSV/JSON files to satisfy numeric gates; pass `manuscript_check.py --analysis-waiver "not-applicable: qualitative study"` (or `"not-applicable: conceptual synthesis"`) after completing this pack.
