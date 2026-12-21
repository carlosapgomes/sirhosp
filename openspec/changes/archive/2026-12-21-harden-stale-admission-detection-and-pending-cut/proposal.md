# Proposal

## Why

Hospital teams registering discharge barriers in `pending_items` were blocked with _"Não há registro de internação ativa para o paciente no momento. Entre em contato com o administrador."_ even when the patient was present in the current census, because an older pre-September 2026 episode remained open alongside the current admission. Investigation in production (2026-12-20) confirmed that while current daily discharge reconciliation is healthy (>95% reconciled, 0 `pending`/`ambiguous` in Oct–Dec 2026), three structural gaps keep ~494 absent-patient admissions and shadowed readmission episodes open without converging for administrative resolution or cleanup:

1. `observe_accepted_census_run()` tracks suspicion **per patient** rather than **per episode** (resolving shadowed episodes as `reappeared` on readmission) and requires a `present -> absent` transition against the immediately preceding accepted census (missing patients who never crossed that transition and leaving ~358 legacy open admissions without a `StaleAdmissionCase`).
2. `evaluate_and_enqueue_stale_admission_cases()` conflates "still open in AGHU" with "episode missing/cancelled in AGHU" (`CONCLUSIVE_NO_EXIT`), preventing hospital staff from distinguishing AGHU-open admissions (which require administrative closure in the source system) from source cancellations/missing episodes.
3. `pending_items` (`classify_patient()` / `check_write_eligibility()`) rejects any patient with `>1` open admission even when the census `data_internacao` uniquely identifies the current admission, and `COHORT_MIRROR_EXITS` in `backfill.py` can link a `DischargeRecord` to a closed twin even when a same-day open twin exists (Variant B).

## What Changes

- **Episode-aware stale-admission detection (`stale-admission-detection`):**
  - Add `suspicion_kind` (`census_absence` | `superseded_by_newer_open_admission`) to `StaleAdmissionCase`.
  - Treat any canonical open admission older than the patient's newest canonical open admission (ordered by `(admission_date, pk)`) as shadowed; never resolve its case as `reappeared` on census presence, and open/advance its case after a 24h grace period from the newer admission's start.
  - Allow `observe_accepted_census_run()` to open a `census_absence` case when an open admission (`admission_date` >= 24h old) is absent from two consecutive accepted censuses even without a prior `present -> absent` transition.
- **Source outcome classification & administrative review visibility (`stale-admission-detection`):**
  - Record structural `matched_admission_ids` (internal PKs only, zero PHI) in `admissions_only` `admissions_capture` stage metrics and distinguish `missing_from_source` ("Ausente na fonte / possível estorno") from `conclusive_no_exit` ("Aberta na fonte (AGHU)").
  - Expose `suspicion_kind` and the new outcome labels in the permission-protected reconciliation review queue, CSV export, and aggregate integrity report.
- **Deterministic pending-items disambiguation (`inpatient-pending-items`):**
  - When a patient present in a single census `(setor, leito)` cell has `>1` canonical open admissions, allow `classify_patient()`, `resolve_current_cut()`, and `check_write_eligibility()` to resolve `CUT_OK` if and only if the census `data_internacao` (`DD/MM/AAAA`) uniquely matches the `America/Bahia` local `admission_date` of one open admission.
  - Split `no_open_admission` (`len(open_ids) == 0`) from `ambiguous` and provide distinct Portuguese user notices in sentence case.
- **Backfill guard & bounded operator command (`admission-reconciliation-backfill`):**
  - Exclude `DischargeRecord` rows from `COHORT_MIRROR_EXITS` when the patient has any canonical open admission on the same `America/Bahia` local admission date.
  - Formalize `resolve_ambiguous_duplicate_discharges` (dry-run by default, bounded, batch-UUID-reversible) for Variants A and B, plus an operational cleanup runbook for the ~480 pre-Sept 2026 legacy open admissions.

### Non-goals (deferred to Change 2 / separate authorization)

- Changing `patient_flow_findings.py` labels or `> 48h` escalation for patients present in the census without an open admission (Problem 2).
- Automatically closing or deleting admissions without authoritative exit evidence (`DischargeRecord` / `DeathRecord` or source-confirmed pair merge).
- Executing production backfill or legacy cleanup during implementation (requires explicit operator authorization per runbook).

### Risks and Mitigations

- **False positives on rapid readmissions:** Mitigated by requiring 24h elapsed on the newer open admission before opening a `superseded_by_newer_open_admission` case, plus 2 accepted census observations and 30 minutes idle before enqueuing source confirmation.
- **Queue spike from legacy bootstrap:** Mitigated by the existing `MAX_ENQUEUES_PER_CYCLE = 100` cap, deterministic oldest-first ordering, and 24h cooldowns.
- **Loosening PI-03 write eligibility:** Mitigated by restricting disambiguation strictly to an exact, unique `America/Bahia` local-date match against a valid `DD/MM/AAAA` census `data_internacao`, failing closed whenever the date is missing, unparseable, or matches zero/multiple open admissions.

## Capabilities

### New Capabilities

<!-- None: all behavioral changes extend existing durable capabilities. -->

### Modified Capabilities

- `stale-admission-detection`: Episode-aware shadowing (`suspicion_kind`), no-transition two-census absence coverage, `missing_from_source` vs `conclusive_no_exit` classification, and review UI / CSV / integrity report visibility.
- `inpatient-pending-items`: Unique census `data_internacao` disambiguation for `multiple_open` admissions and distinct `no_open_admission` vs `ambiguous` vs `absent` notices.
- `admission-reconciliation-backfill`: Open-twin guard on `COHORT_MIRROR_EXITS` and bounded, reversible `resolve_ambiguous_duplicate_discharges` operator command.

## Impact

- **Domain & Migrations:** `apps/patients/models.py` (additive migration on `StaleAdmissionCase`), `apps/census/stale_admissions.py`, `apps/patients/backfill.py`, `apps/patients/management/commands/resolve_ambiguous_duplicate_discharges.py`.
- **Ingestion:** `apps/ingestion/services.py` (`upsert_admission_snapshot`, `persist_admissions_snapshot`), `apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py` (and current worker parity if applicable), `apps/ingestion/pipeline_health.py`.
- **Pending Items & Portal:** `apps/pending_items/queries.py`, `apps/pending_items/eligibility.py`, `apps/pending_items/models.py`, `apps/services_portal/views.py` and reconciliation review templates.
- **Operations & Docs:** `docs/operations/` cleanup runbook; preserves phase-1 Django + PostgreSQL architecture with no Celery/Redis.
