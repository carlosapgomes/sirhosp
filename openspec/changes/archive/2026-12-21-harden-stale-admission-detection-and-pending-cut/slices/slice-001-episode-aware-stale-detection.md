# Slice 001: Episode-aware stale-admission detection

## Identity

- **Slice:** 001 — Episode-aware stale-admission detection
- **Change:** `harden-stale-admission-detection-and-pending-cut`
- **Task:** `../tasks.md` -> S1

## Objective

Make `StaleAdmissionCase` and `observe_accepted_census_run()` episode-aware so shadowed older open admissions are tracked with `suspicion_kind="superseded_by_newer_open_admission"` without `reappeared` resolution, and open admissions absent across two consecutive accepted censuses are covered even without a prior present-to-absent transition.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-stale-admission-detection-and-pending-cut/design.md` — Section 1
- `apps/patients/models.py` (`StaleAdmissionCase`)
- `apps/census/stale_admissions.py` (`observe_accepted_census_run`, `evaluate_and_enqueue_stale_admission_cases`)
- `tests/unit/test_stale_admission_detection.py`
- `tests/integration/test_stale_admission_detection.py`

## Requirements

- **R1** `StaleAdmissionCase` adds an additive `suspicion_kind` field (`census_absence` default, `superseded_by_newer_open_admission`) and adds `MISSING_FROM_SOURCE = "missing_from_source"` to `EnqueueOutcome.choices` via a single additive Django migration in `apps/patients/migrations/`.
- **R2** For each patient with `>= 2` canonical open admissions with non-null `admission_date` ordered by `(admission_date, pk)`, every open admission except the newest `N` is shadowed once `moment - N.admission_date >= timedelta(hours=24)`:
  - Shadowed admissions MUST NOT resolve as `REAPPEARED` when the patient is present in an accepted census.
  - On each accepted census run, shadowed admissions create or advance an open `StaleAdmissionCase` with `suspicion_kind="superseded_by_newer_open_admission"`, even while the patient is present.
- **R3** When an unshadowed canonical open admission has a known `admission_date` with `moment - admission_date >= timedelta(hours=24)` and the patient is absent in both the current accepted census run and the immediately preceding accepted census run (even without a prior present-to-absent transition), `observe_accepted_census_run()` opens a `census_absence` case anchored on `accepted.run_id` (`first_absence_run=accepted.run_id`, `last_absence_run=accepted.run_id`).
- **R4** `Admission.discharge_date` is never modified by observation or shadowing, and confirmation enqueue still requires `first_absence_run_id != last_absence_run_id` plus `MIN_ELIGIBILITY_IDLE` (30 minutes).

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                         | Secondary evidence                                                                                |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| R1          | Migration check (`manage.py makemigrations --check --dry-run`) + model choice assertions in `test_stale_admission_detection.py`                          | Additive-only field inspection on generated migration                                             |
| R2          | Unit/integration tests in `test_stale_admission_detection.py` covering `< 24h` grace, `>= 24h` shadowing, and census presence not resolving `REAPPEARED` | Existing `reappeared` test for unshadowed single admission stays green                            |
| R3          | Unit/integration tests in `test_stale_admission_detection.py` for 2-census absence without prior presence (`>= 24h` old vs `< 24h` skipped)              | Assertion that `first_absence_run_id == last_absence_run_id` waits for next census before enqueue |
| R4          | Assertion that `discharge_date` stays `None` and `evaluate_and_enqueue_stale_admission_cases()` skips 1-observation cases                                | Containerized `quality-gate` and `integration`                                                    |

## Expected blast radius

```yaml
expected_files:
  - apps/patients/models.py
  - apps/patients/migrations/<next>_staleadmissioncase_suspicion_kind.py
  - apps/census/stale_admissions.py
  - tests/unit/test_stale_admission_detection.py
  - tests/integration/test_stale_admission_detection.py
out_of_scope:
  - apps/ingestion/services.py
  - apps/pending_items/
  - apps/patients/backfill.py
  - apps/services_portal/
```

Preserved behavior: Unshadowed single-admission `census_absence` creation, `REAPPEARED` resolution on census return, `EXIT_CONFIRMED` resolution when `discharge_date` is set, `MAX_ENQUEUES_PER_CYCLE=100`, and cooldowns remain unchanged.

## Failing-before plan

- **Surface:** TDD (`pytest`)
- **Target:** `uv run pytest -q tests/unit/test_stale_admission_detection.py tests/integration/test_stale_admission_detection.py`
- **Expected failure:** New tests fail because `StaleAdmissionCase` lacks `suspicion_kind` / `MISSING_FROM_SOURCE`, `observe_accepted_census_run()` resolves shadowed cases as `reappeared` on patient presence, and skips absent admissions lacking a prior `present -> absent` transition.

## Implementation constraints

- Only add new fields/choices; do not rewrite or drop existing `StaleAdmissionCase` columns.
- Admissions with `admission_date is None` neither supersede nor trigger no-transition absence.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_stale_admission_detection.py tests/integration/test_stale_admission_detection.py`
- **Structural:** `uv run python manage.py makemigrations --check --dry-run` (exits `0`).
- **Project gates:** `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` per `AGENTS.md`.
- **Runtime / UI verification:** Não aplicável.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 pass with executable test evidence, migration check exits `0`, and containerized `quality-gate` + `integration` pass.
- [ ] `BLOCKED_NEEDS_DECISION` if any unapproved schema change or conflict with `stale-admission-detection` invariants arises.
