# Design

## Context

See `proposal.md` for motivation and production measurements (2026-12-20). Key existing constraints:

- Phase-1 modular Django monolith with PostgreSQL (no Celery/Redis, per `ADR-0001`).
- `apply_discharge_exit()` and `ReconciliationEvent` (`apps/patients/reconciliation.py`) are the sole authoritative exit writers; absence or shadowing must never write `Admission.discharge_date`.
- `StaleAdmissionCase` (`apps/patients/models.py`) is observed by `observe_accepted_census_run()` and evaluated by `evaluate_and_enqueue_stale_admission_cases()` (`apps/census/stale_admissions.py`).
- `apps/pending_items/queries.py` (`classify_patient()`, `resolve_patient_detail()`, `resolve_current_cut()`) and `apps/pending_items/eligibility.py` (`check_write_eligibility()`) share one conservative classification core.
- `apps/patients/backfill.py` plans/applies bounded cohorts with `backfill_batch_payload()` and `rollback_admission_reconciliation`.

## Goals / Non-Goals

**Goals:**

- Make `StaleAdmissionCase` episode-aware (`suspicion_kind`: `census_absence` | `superseded_by_newer_open_admission`) and cover open admissions absent across two accepted censuses without requiring a prior present-to-absent transition.
- Distinguish `conclusive_no_exit` (admission still open in AGHU) from `missing_from_source` (admission absent from a complete `admissions_only` capture) using structural `matched_admission_ids` (internal PKs only, zero PHI) in `IngestionRunStageMetric`.
- Disambiguate `pending_items` when `data_internacao` (`DD/MM/AAAA`) in the latest census uniquely matches one canonical open admission's `America/Bahia` local `admission_date`, and split `no_open_admission` from `ambiguous`.
- Guard `COHORT_MIRROR_EXITS` against same-day open twins and formalize `resolve_ambiguous_duplicate_discharges` + an operational cleanup runbook.

**Non-Goals:**

- `patient_flow_findings.py` `> 48h` escalation for census-without-admission (deferred to Change 2).
- Automatic closure of admissions without authoritative exit evidence or source-confirmed pair merge.
- Running production cleanup during code implementation.

## Decisions

### 1. Episode-aware shadowing in `StaleAdmissionCase` and `observe_accepted_census_run()`

- **Model change (additive migration on `apps/patients/`):** Add `suspicion_kind` (`CharField(max_length=40, choices=SuspicionKind.choices, default="census_absence")`) to `StaleAdmissionCase`, and add `MISSING_FROM_SOURCE = "missing_from_source"` to `EnqueueOutcome`.
- **Shadowing rule:** For each patient with canonical open admissions (`discharge_date__isnull=True`), consider admissions with non-null `admission_date` ordered by `(admission_date, pk)`. If `len >= 2`, the last element is the newest open admission `N`. Any other open admission `O` is shadowed once `moment - N.admission_date >= timedelta(hours=24)`.
  - Shadowed admissions NEVER resolve as `REAPPEARED` when the patient is present in `accepted.occupied_keys`.
  - On an accepted census run, if `O` has no open case, create one with `suspicion_kind=SUPERSEDED_BY_NEWER_OPEN_ADMISSION` (`first_absence_run=accepted.run_id`, `last_absence_run=accepted.run_id`); on subsequent accepted runs, advance `last_absence_run` / `last_absence_at`. Confirmation enqueue still requires 2 accepted observations (`first_absence_run_id != last_absence_run_id`) + 30 min idle.
  - **Alternative considered:** Immediately enqueueing on the first census when shadowed. Rejected to preserve the two-observation + 24h grace invariant and avoid noise on rapid readmissions.
- **No-transition absence coverage:** When `O` is not shadowed, the patient is absent in `accepted.occupied_keys`, `O.admission_date` is known and `moment - O.admission_date >= timedelta(hours=24)`, and `preceding` exists with the patient also absent in `preceding.occupied_keys`, open a `census_absence` case anchored on `accepted.run_id` (`first_absence_run=accepted.run_id`, `last_absence_run=accepted.run_id`). It still waits for one more accepted census + 30 min before enqueuing, preserving two-step confirmation while catching admissions that skipped a present-to-absent transition and bootstrapping the pre-Sept 2026 legacy stock under the `MAX_ENQUEUES_PER_CYCLE=100` cap.

### 2. Scraping & `missing_from_source` classification

- `upsert_admission_snapshot()` and `persist_admissions_snapshot()` (`apps/ingestion/services.py`) return `matched_admission_ids: list[int]` (sorted unique canonical `Admission.pk` values matched or created during that non-empty snapshot, zero PHI).
- In `process_ingestion_runs_persistent_session.py` (`_process_admissions_only`, and `process_ingestion_runs.py` for parity if present), when `admissions_capture` succeeds, record `details_json={"matched_admission_ids": adm_metrics["matched_admission_ids"]}` on the `IngestionRunStageMetric` (`stage_name="admissions_capture"`).
- In `evaluate_and_enqueue_stale_admission_cases()` (`apps/census/stale_admissions.py`), when classifying a `succeeded` `last_enqueued_run`:
  - Read `admissions_capture` `details_json.get("matched_admission_ids")`.
  - If `matched_admission_ids` is a `list` and `case.admission_id not in matched_admission_ids`, set `last_enqueue_outcome = MISSING_FROM_SOURCE` (24h cooldown, same as `CONCLUSIVE_NO_EXIT`).
  - Otherwise (admission present in `matched_admission_ids` or legacy run without `matched_admission_ids`), keep `CONCLUSIVE_NO_EXIT`.
- **Review UI, CSV & Pipeline Health:** Update `apps/services_portal/views.py` (`_reconciliation_queue_rows`, filters, CSV export), the reconciliation review template, and `apps/ingestion/pipeline_health.py` to expose `suspicion_kind` and distinct Portuguese sentence-case labels (`"Aberta na fonte (AGHU)"` vs `"Ausente na fonte (possível estorno)"`).

### 3. Deterministic `pending_items` disambiguation & distinct notices

- In `apps/pending_items/queries.py`:
  - Add `CUT_NO_OPEN_ADMISSION = "no_open_admission"`.
  - Extend `classify_patient(..., census_admission_date: date | None = None, open_admission_dates: dict[int, date | None] | None = None)` with optional defaults so existing callers/tests remain compatible:
    - If `len(open_ids) == 0`: return `CUT_NO_OPEN_ADMISSION`.
    - If `len(open_ids) > 1`: if `census_admission_date is not None` and `open_admission_dates` maps **exacty one** `aid in open_ids` to `census_admission_date`, return `CUT_OK` with that `aid`; otherwise return `CUT_MULTIPLE_OPEN`.
  - `resolve_patient_detail()` and `resolve_current_cut()` parse `CensusSnapshot.data_internacao` (`%d/%m/%Y`, returning `None` if empty/malformed/conflicting across cells of the same patient) and pass `open_admission_dates` (`admission_date.astimezone(TZ_ADMISSION_IDENTITY).date()`).
- In `apps/pending_items/eligibility.py` and `models.py`:
  - Map `CUT_NO_OPEN_ADMISSION` -> `REASON_NO_OPEN_ADMISSION` with distinct Portuguese sentence-case notice; keep `REASON_ABSENT` and `REASON_AMBIGUOUS` distinct in `reason_message()`.

### 4. `mirror_exits` guard & `resolve_ambiguous_duplicate_discharges`

- In `apps/patients/backfill.py` (`_mirror_exit_candidates()`), before accepting a `MirrorExitItem`, check whether the patient has any canonical open admission (`discharge_date__isnull=True`) whose `America/Bahia` local `admission_date` equals `_parse_admission_date(record.data_internacao)`. If yes, exclude from `COHORT_MIRROR_EXITS` and increment `REVIEW_MIRROR_AMBIGUOUS`.
- New management command `apps/patients/management/commands/resolve_ambiguous_duplicate_discharges.py`:
  - Dry-run by default; `--apply` requires `--limit`, `--label`, and `--backup-ref`.
  - Selects open canonical admissions `O` that have a same-day closed twin `C` and a `DischargeRecord` with valid `saida_em` either `pending` (Variant A) or `reconciled` linked to `C` via `mirror_exit` (Variant B).
  - Revalidates invariants under `select_for_update()` before calling `apply_discharge_exit(..., reason_code="operator_resolved_ambiguous")` inside `backfill_batch_payload()`, so the batch is atomic per item and reversible via `rollback_admission_reconciliation`.
  - Outputs aggregate counts only (zero PHI).

## Risks / Trade-offs

- [24h grace on `superseded_by_newer_open_admission`] → Delays detection by 1 day on readmissions, but prevents false-positive suspicion during normal same-day transfers/readmissions.
- [No-transition bootstrap creates cases for ~358 legacy absent admissions] → `MAX_ENQUEUES_PER_CYCLE=100` and 24h cooldowns bound worker load to ~100 extra `admissions_only` runs per cycle (~5–10 min at 10 persistent workers).
- [Disambiguating `pending_items` by `data_internacao`] → Strict fail-closed on missing/malformed/duplicate dates ensures zero wrong-episode writes; shadowed episodes still remain visible in `StaleAdmissionCase`.

## Migration Plan

1. Single additive Django migration in `apps/patients/migrations/` (`suspicion_kind` with default `"census_absence"`, updated `last_enqueue_outcome` choices). Zero table rewrites or downtime.
2. Deploy code + run migration; existing orchestrator and `persistent_worker` pick up new fields automatically.
3. Operator executes legacy cleanup separately following `docs/operations/reconcile-legacy-open-admissions.md` (dry-run -> bounded canary -> batches of `remediate_stale_admission_pairs` and `resolve_ambiguous_duplicate_discharges`).
