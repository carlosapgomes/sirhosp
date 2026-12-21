# Slice 003: Pending-items census-date disambiguation

## Identity

- **Slice:** 003 — Pending-items census-date disambiguation
- **Change:** `harden-stale-admission-detection-and-pending-cut`
- **Task:** `../tasks.md` -> S3

## Objective

Allow `pending_items` shared cut and write eligibility to resolve `CUT_OK` when a patient has multiple canonical open admissions and the census `data_internacao` (`DD/MM/AAAA`) uniquely matches one open admission's `America/Bahia` local `admission_date`, while splitting `no_open_admission` from `ambiguous` with distinct Portuguese notices.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-stale-admission-detection-and-pending-cut/design.md` — Section 3
- `apps/pending_items/queries.py` (`classify_patient`, `resolve_patient_detail`, `resolve_current_cut`)
- `apps/pending_items/eligibility.py` (`check_write_eligibility`, `reason_message`)
- `apps/pending_items/models.py` (user-facing notice constants)
- `tests/unit/test_pending_items_queries.py`
- `tests/unit/test_pending_items_services.py`
- `tests/integration/test_pending_items_http.py`
- `tests/integration/test_pending_items_portal.py`

## Requirements

- **R1** `classify_patient()` adds `CUT_NO_OPEN_ADMISSION = "no_open_admission"` when `len(open_ids) == 0`, preserving backwards-compatible optional defaults for `census_admission_date: date | None = None` and `open_admission_dates: dict[int, date | None] | None = None`.
- **R2** When `len(open_ids) > 1`, if `census_admission_date` is non-null and `open_admission_dates` maps **exacty one** `aid in open_ids` to `census_admission_date`, `classify_patient()` returns `CUT_OK` with `open_admission_id=aid`. When `census_admission_date` is `None` or matches zero or `>= 2` open admissions, it fails closed with `CUT_MULTIPLE_OPEN`.
- **R3** Both `resolve_patient_detail()` and `resolve_current_cut()` parse `CensusSnapshot.data_internacao` (`%d/%m/%Y`, returning `None` if empty, malformed, or conflicting across duplicate rows of the same patient) and supply `open_admission_dates` in `America/Bahia` local date.
- **R4** `check_write_eligibility()` and `reason_message()` map `CUT_NO_OPEN_ADMISSION` to `REASON_NO_OPEN_ADMISSION` and return distinct Portuguese sentence-case messages for `absent`, `no_open_admission`, and `ambiguous` (without redirecting writes to a shadowed older admission).

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                                                                | Secondary evidence                                                     |
| ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| R1          | Unit tests in `test_pending_items_queries.py` for `len(open_ids) == 0` returning `CUT_NO_OPEN_ADMISSION`                                                                                        | Existing single-open tests continue passing                            |
| R2          | Unit tests in `test_pending_items_queries.py` for unique `data_internacao` match (`CUT_OK`), missing/invalid date (`CUT_MULTIPLE_OPEN`), and two same-day open admissions (`CUT_MULTIPLE_OPEN`) | Parity between `resolve_current_cut()` and `check_write_eligibility()` |
| R3          | Integration/unit tests with `CensusSnapshot.data_internacao` (`DD/MM/AAAA`, conflicting cells, blank)                                                                                           | Confirmed exit / `merged_into` / `NOT_CURRENT_MESSAGE` preserved       |
| R4          | `test_pending_items_services.py`, `test_pending_items_http.py`, `test_pending_items_portal.py` asserting distinct notices and write blocking on older shadowed episode                          | Export / indicators parity in `test_pending_items_export.py`           |

## Expected blast radius

```yaml
expected_files:
  - apps/pending_items/queries.py
  - apps/pending_items/eligibility.py
  - apps/pending_items/models.py
  - tests/unit/test_pending_items_queries.py
  - tests/unit/test_pending_items_services.py
  - tests/integration/test_pending_items_http.py
  - tests/integration/test_pending_items_portal.py
out_of_scope:
  - apps/census/stale_admissions.py
  - apps/patients/backfill.py
  - apps/ingestion/patient_flow_findings.py
```

Preserved behavior: Group membership (`Desospitalização`), `CLOSED_EPISODE_MESSAGE`, `NOT_CURRENT_MESSAGE`, `REASON_MERGED`, and `resolve_current_cut()` / `check_write_eligibility()` single-core parity remain intact.

## Failing-before plan

- **Surface:** TDD (`pytest`) + HTTP integration
- **Target:** `uv run pytest -q tests/unit/test_pending_items_queries.py tests/unit/test_pending_items_services.py tests/integration/test_pending_items_http.py tests/integration/test_pending_items_portal.py`
- **Expected failure:** New tests fail because `classify_patient()` returns `CUT_MULTIPLE_OPEN` for both `0` and `>= 2` open admissions regardless of `data_internacao`, and `reason_message()` returns the single `INELIGIBLE_MESSAGE` for `absent`, `no_open_admission`, and `ambiguous`.

## Implementation constraints

- All new Portuguese user messages MUST follow `AGENTS.md §10` (sentence case, no raw enum/field names).
- Selecting an older shadowed admission URL MUST still return `REASON_NOT_CURRENT` (`NOT_CURRENT_MESSAGE`), never redirecting writes to the current admission.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_pending_items_queries.py tests/unit/test_pending_items_services.py tests/integration/test_pending_items_http.py tests/integration/test_pending_items_portal.py`
- **Project gates:** `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` per `AGENTS.md`.
- **Runtime / UI verification:** HTTP integration coverage via `test_pending_items_http.py` and `test_pending_items_portal.py`.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 pass with executable test evidence and containerized `quality-gate` + `integration` pass.
- [ ] `BLOCKED_NEEDS_DECISION` if existing `pending_items` tests assert the legacy shared `INELIGIBLE_MESSAGE` in a way that conflicts with `specs/inpatient-pending-items/spec.md` and requires operator confirmation.
