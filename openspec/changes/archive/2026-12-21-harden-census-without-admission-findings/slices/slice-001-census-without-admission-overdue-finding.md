# Slice 001: Census-without-admission overdue finding

## Identity

- **Slice:** 001 — Census-without-admission overdue finding
- **Change:** `harden-census-without-admission-findings`
- **Task:** `../tasks.md` -> S1

## Objective

Expire `recent_encounter_without_admission` after 48 hours and escalate non-newborn patients present in the census without an active admission (expired encounter or sustained `> 48h` presence without a discharge in the last 48h) to `census_without_admission_overdue` within the existing 5-query bulk budget.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-census-without-admission-findings/design.md` — Sections 1 & 2
- `apps/ingestion/patient_flow_findings.py` (`classify_patient_finding`, `build_patient_flow_findings`, `_FINDING_SPECS`, `ALL_FINDING_CODES`)
- `apps/census/models.py` (`PatientMovement`)
- `tests/integration/test_censo_patient_flow_findings.py`
- `tests/integration/test_patient_flow_findings_surfaces.py`

## Requirements

- **R1** `CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE = "census_without_admission_overdue"` is added to `ALL_FINDING_CODES` and `_FINDING_SPECS` with label `"Presença no censo sem internação há mais de 48h"`, `SEVERITY_WARNING`, and `requires_manual_review=True`.
- **R2** `recent_encounter_without_admission` (`info`, `requires_manual_review=False`) applies ONLY when `latest_outcome_at <= now` and `now - latest_outcome_at <= timedelta(hours=48)` (and `latest_admission_created_at is None or latest_outcome_at >= latest_admission_created_at`). Future `latest_outcome_at` fails closed.
- **R3** When `not has_active_admission` and newborn rules (`newborn_waiting_registration`, `possible_newborn_companion`) do not match, `classify_patient_finding()` returns `CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE` when either:
  - `latest_outcome_at` is valid, non-superseded, and `now - latest_outcome_at > timedelta(hours=48)`, OR
  - `active_census_since` is valid (`<= now`), `now - active_census_since > timedelta(hours=48)`, and `latest_discharge_at` is NOT within the previous 48 hours (`latest_discharge_at is None or latest_discharge_at > now or now - latest_discharge_at > timedelta(hours=48)`).
- **R4** `build_patient_flow_findings()` derives `latest_discharge_at` (Query 2) and `active_census_since` (`Min("first_seen_at", filter=Q(discharge_type=""))` in Query 5) without increasing the 5-query bulk budget, and exposes `census_without_admission_overdue` on `/censo`, `/beds`, and admissions pages.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                                                         | Secondary evidence                                                                                            |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| R1          | Unit tests in `tests/unit/test_patient_flow_findings.py` asserting exact `code`, `label`, `severity`, and `requires_manual_review`                                                       | Structural check that label has no IT jargon                                                                  |
| R2          | Unit tests for `<= 48h` (`recent_encounter_without_admission`), `> 48h` (escalates), and future `latest_outcome_at` (fail-closed)                                                        | Existing encounter fallback tests remain green                                                                |
| R3          | Unit tests for expired outcome, sustained `> 48h` census presence with prior closed admission (`> 48h` ago), suppression when discharged `<= 48h` ago, and newborn priority preservation | Integration test in `test_patient_flow_findings_surfaces.py` across `/censo`, `/beds`, and patient admissions |
| R4          | `django_assert_num_queries` (`<= 5` bulk queries) in `test_censo_patient_flow_findings.py`                                                                                               | Containerized `quality-gate` and `integration`                                                                |

## Expected blast radius

```yaml
expected_files:
  - apps/ingestion/patient_flow_findings.py
  - tests/unit/test_patient_flow_findings.py
  - tests/integration/test_censo_patient_flow_findings.py
  - tests/integration/test_patient_flow_findings_surfaces.py
out_of_scope:
  - apps/ingestion/management/commands/
  - apps/ingestion/run_lifecycle.py
  - apps/patients/models.py
  - apps/services_portal/
```

Preserved behavior: Newborn 0–4d / 5–28d priority, active-admission findings (`recent_admission_awaiting_first_evolution`, `mirror_stale_admission`, `suspected_legacy_residual`), fail-closed `invalid_payload` in workers, and 5-query bulk budget remain intact.

## Failing-before plan

- **Surface:** TDD (`pytest`) + Django query-count integration
- **Target:** `uv run pytest -q tests/unit/test_patient_flow_findings.py tests/integration/test_censo_patient_flow_findings.py tests/integration/test_patient_flow_findings_surfaces.py`
- **Expected failure:** `CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE` does not exist; `classify_patient_finding()` returns `recent_encounter_without_admission` even when `latest_outcome_at` is `> 48h` old and returns `None` for non-newborn patients with prior closed admissions and `> 48h` census presence.

## Implementation constraints

- Zero database migrations and zero new models.
- Keep `latest_discharge_at` and `active_census_since` optional (`= None`) in `classify_patient_finding()` so existing callers stay compatible.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_patient_flow_findings.py tests/integration/test_censo_patient_flow_findings.py tests/integration/test_patient_flow_findings_surfaces.py`
- **Project gates:** `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` per `AGENTS.md`.
- **Runtime / UI verification:** Surface rendering verified via `test_patient_flow_findings_surfaces.py`.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 pass with executable test evidence, query budget `<= 5` is proven, and containerized `quality-gate` + `integration` pass.
- [ ] `BLOCKED_NEEDS_DECISION` if computing `active_census_since` requires exceeding 5 bulk queries or changing `PatientMovement` schema.
