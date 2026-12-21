# Slice 002: Censo filter and export parity

## Identity

- **Slice:** 002 — Censo filter and export parity
- **Change:** `harden-census-without-admission-findings`
- **Task:** `../tasks.md` -> S2

## Objective

Add `?finding=sem_internacao` to `/censo` (and WYSIWYG export parity) so authorized staff can filter directly to patients with `census_without_admission_overdue`, preserving `?finding=residual`, `active_filters_count`, authorization, and `AGENTS.md §10` visual standards.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-census-without-admission-findings/design.md` — Section 3
- `apps/services_portal/views.py` (`censo`, `_censo_context_and_rows` / `finding_filter == "residual"`)
- `apps/services_portal/templates/services_portal/censo.html`
- `tests/unit/test_services_portal_censo.py`
- `tests/integration/test_censo_patient_flow_findings.py`
- `tests/integration/test_patient_flow_findings_observability.py`

## Requirements

- **R1** `/censo` accepts `?finding=sem_internacao`, populates `finding_map` even when `include_findings` would otherwise be off, and restricts displayed rows to patients whose primary finding is `CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE`.
- **R2** `apps/services_portal/templates/services_portal/censo.html` offers `"Presença no censo sem internação (> 48h)"` (`value="sem_internacao"`) in the finding filter dropdown, increments `active_filters_count` when selected, and preserves `.table-stack` and `AGENTS.md §10` sentence-case styling.
- **R3** `/censo` export (CSV/XLSX) honors `?finding=sem_internacao` with WYSIWYG parity (same filtered rows as the HTML view).
- **R4** Existing `?finding=residual`, unfiltered `/censo`, anonymous login redirect, and zero-PHI observability in `test_patient_flow_findings_observability.py` remain intact.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                           | Secondary evidence                                   |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------- |
| R1          | Unit/integration tests in `test_services_portal_censo.py` and `test_censo_patient_flow_findings.py` for `?finding=sem_internacao`                          | Invalid `?finding=...` values remain safe no-ops     |
| R2          | HTML assertion in `test_censo_patient_flow_findings.py` for `<option value="sem_internacao"` and `active_filters_count`                                    | `AGENTS.md §10` sentence-case & `.table-stack` check |
| R3          | Export test in `test_services_portal_censo.py` / `test_censo_patient_flow_findings.py` confirming `?finding=sem_internacao` exports only matching patients | `?finding=residual` export parity preserved          |
| R4          | `test_patient_flow_findings_observability.py` + anonymous redirect test                                                                                    | Containerized `quality-gate` and `integration`       |

## Expected blast radius

```yaml
expected_files:
  - apps/services_portal/views.py
  - apps/services_portal/templates/services_portal/censo.html
  - tests/unit/test_services_portal_censo.py
  - tests/integration/test_censo_patient_flow_findings.py
  - tests/integration/test_patient_flow_findings_observability.py
out_of_scope:
  - apps/ingestion/patient_flow_findings.py
  - apps/pending_items/
  - apps/patients/
```

Preserved behavior: `?finding=residual`, `bed_status.html` residual card, mobile responsiveness, and anonymous login redirect remain unchanged.

## Failing-before plan

- **Surface:** TDD (`pytest`) + HTTP integration
- **Target:** `uv run pytest -q tests/unit/test_services_portal_censo.py tests/integration/test_censo_patient_flow_findings.py tests/integration/test_patient_flow_findings_observability.py`
- **Expected failure:** `?finding=sem_internacao` is ignored (returns all patients instead of filtering to `census_without_admission_overdue`), and `censo.html` lacks the `sem_internacao` filter option.

## Implementation constraints

- Follow `AGENTS.md §10` for filter option text and layout.
- Reuse the existing `finding_filter` pattern in `apps/services_portal/views.py`; do not duplicate query logic.

## Validation

- **Focused:** `uv run pytest -q tests/unit/test_services_portal_censo.py tests/integration/test_censo_patient_flow_findings.py tests/integration/test_patient_flow_findings_observability.py`
- **Project gates:** `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` per `AGENTS.md`.
- **Runtime / UI verification:** HTTP integration coverage via `test_censo_patient_flow_findings.py`.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 pass with executable test evidence and containerized `quality-gate` + `integration` pass.
- [ ] `BLOCKED_NEEDS_DECISION` if `?finding=sem_internacao` conflicts with any `prisma-visual-system` or `censo-current-list-export` spec rule.
