# Tasks

## 1. Vertical Slices

- [x] S1 — Episode-aware stale-admission detection (`suspicion_kind`, shadowing, 24h grace, and no-transition two-census absence coverage); verify with `uv run pytest -q tests/unit/test_stale_admission_detection.py tests/integration/test_stale_admission_detection.py` and `./scripts/test-in-container.sh quality-gate`.
      Contract: slices/slice-001-episode-aware-stale-detection.md

- [x] S2 — Source outcome classification (`missing_from_source` vs `conclusive_no_exit` via structural `matched_admission_ids`), reconciliation review UI/CSV labels, and `pipeline_health.py` visibility; verify with `uv run pytest -q tests/unit/test_ingestion_pipeline_health.py tests/integration/test_reconciliation_review_http.py tests/integration/test_reconciliation_health_commands.py` and `./scripts/test-in-container.sh quality-gate`.
      Contract: slices/slice-002-source-outcome-classification-and-review-ui.md

- [x] S3 — Deterministic `pending_items` census `data_internacao` disambiguation for `multiple_open` admissions, `no_open_admission` split, and distinct Portuguese notices; verify with `uv run pytest -q tests/unit/test_pending_items_queries.py tests/unit/test_pending_items_services.py tests/integration/test_pending_items_http.py tests/integration/test_pending_items_portal.py` and `./scripts/test-in-container.sh quality-gate`.
      Contract: slices/slice-003-pending-items-census-date-disambiguation.md

- [x] S4 — `COHORT_MIRROR_EXITS` open-twin guard in `backfill.py`, bounded reversible `resolve_ambiguous_duplicate_discharges` management command (Variants A & B), and legacy cleanup runbook; verify with `uv run pytest -q tests/unit/test_backfill_mirror_exit.py tests/unit/test_admission_reconciliation_backfill.py tests/integration/test_admission_reconciliation_backfill_commands.py` and `./scripts/test-in-container.sh integration`.
      Contract: slices/slice-004-mirror-exit-guard-and-operator-resolution-command.md

## Workflow follow-up

- Run full containerized `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` before human review.
- Archive the change after implementation and human review are accepted.
