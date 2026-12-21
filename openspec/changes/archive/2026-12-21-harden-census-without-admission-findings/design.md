# Design

## Context

See `proposal.md` for motivation and production measurements (2026-12-20). `apps/ingestion/patient_flow_findings.py` computes one derived, non-persisted `PatientFlowFinding` per census patient within a strict 5-query bulk budget (`Patient`, `Admission`, `ClinicalEvent`, `IngestionRunStageMetric`, `PatientMovement`).

## Goals / Non-Goals

**Goals:**

- Expire `recent_encounter_without_admission` after 48 hours (`now - latest_outcome_at > 48h`), escalating non-newborn patients to `census_without_admission_overdue` (`warning`, `requires_manual_review=True`).
- Detect sustained census presence (`> 48h` without an active admission and without a discharge within the last `48h`), including returning patients with prior closed admissions.
- Expose `?finding=sem_internacao` on `/censo` with WYSIWYG export parity, preserving the 5-query bulk budget and zero DB migrations.

**Non-Goals:**

- Changing `EmptyAdmissionsSnapshotError` / `invalid_payload` worker retry/failure policy.
- Persisting findings or adding database tables/migrations.

## Decisions

### 1. Pure classifier extension in `classify_patient_finding()`

- Add `CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE = "census_without_admission_overdue"` to `ALL_FINDING_CODES` and `_FINDING_SPECS`:
  - Label: `"Presença no censo sem internação há mais de 48h"`
  - Severity: `SEVERITY_WARNING` (`"warning"`)
  - `requires_manual_review`: `True`
- Extend `classify_patient_finding()` with two backwards-compatible optional keyword arguments:
  - `latest_discharge_at: datetime | None = None`
  - `active_census_since: datetime | None = None`
- Evaluation priority:
  1. **Rule 1 (`recent_encounter_without_admission`):** Only when `latest_outcome_at` is valid (`latest_outcome_at <= now`), newer than or equal to `latest_admission_created_at`, and `now - latest_outcome_at <= _EVENT_WINDOW` (48h). Future `latest_outcome_at` fails closed (ignored).
  2. **Rules 2–3 (Newborns):** `newborn_waiting_registration` (0–4d) and `possible_newborn_companion` (5–28d in Obstetrícia 3A) keep priority over overdue escalation when `not has_active_admission`.
  3. **Rule 3b (`census_without_admission_overdue`):** When `not has_active_admission`:
     - Trigger A (expired encounter): `latest_outcome_at is not None`, `latest_outcome_at <= now`, `(latest_admission_created_at is None or latest_outcome_at >= latest_admission_created_at)`, and `now - latest_outcome_at > _EVENT_WINDOW`.
     - Trigger B (sustained census presence): `active_census_since is not None`, `active_census_since <= now`, `now - active_census_since > _EVENT_WINDOW`, and NOT recently discharged (`latest_discharge_at is None or latest_discharge_at > now or now - latest_discharge_at > _EVENT_WINDOW`).
  4. **Rules 4–5 (Active admission):** Unchanged (`recent_admission_awaiting_first_evolution`, `mirror_stale_admission`, `suspected_legacy_residual`).

### 2. Preserving the 5-query bulk budget in `build_patient_flow_findings()`

- **Query 2 (`Admission`):** Already selects `discharge_date`; track `latest_discharge_at[adm_pid] = max(discharge_date)` alongside `latest_created_at`. Zero extra queries.
- **Query 5 (`PatientMovement`):** Annotate both `last=Max("first_seen_at")` and `active_since=Min("first_seen_at", filter=Q(discharge_type=""))` in the same `values("patient_id").annotate(...)` query. Zero extra queries.

### 3. `/censo` filter (`?finding=sem_internacao`) & WYSIWYG export

- In `apps/services_portal/views.py` and `apps/services_portal/templates/services_portal/censo.html`:
  - Accept `finding_filter == "sem_internacao"` alongside `"residual"`.
  - Compute `finding_map` whenever `include_findings` or `finding_filter in ("residual", "sem_internacao")`, filtering in memory before ordering/pagination/export (same WYSIWYG pattern as `residual`).
  - Keep `active_filters_count`, `.table-stack`, and Portuguese sentence-case labels per `AGENTS.md §10`.

## Risks / Trade-offs

- [PatientMovement with `discharge_type=""` left unclosed across separate stays] → Mitigated by checking `latest_discharge_at` within 48h (and once a new admission opens, `has_active_admission=True` immediately switches to Rules 4–5).
- [Backwards compatibility with existing tests calling `classify_patient_finding()`] → Both new parameters default to `None`, so all existing call sites remain valid without edits.
