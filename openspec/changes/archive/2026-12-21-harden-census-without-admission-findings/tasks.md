# Tasks

## 1. Vertical Slices

- [x] S1 — Expire `recent_encounter_without_admission` after 48h, add `census_without_admission_overdue` (`warning`, `requires_manual_review=True`) for expired outcomes and sustained census presence without active admission, and preserve the 5-query bulk budget; verify with `uv run pytest -q tests/unit/test_patient_flow_findings.py tests/integration/test_censo_patient_flow_findings.py tests/integration/test_patient_flow_findings_surfaces.py` and `./scripts/test-in-container.sh quality-gate`.
      Contract: slices/slice-001-census-without-admission-overdue-finding.md

- [x] S2 — Add `?finding=sem_internacao` filter and WYSIWYG export parity on `/censo` (`apps/services_portal/views.py` and `censo.html`); verify with `uv run pytest -q tests/unit/test_services_portal_censo.py tests/integration/test_censo_patient_flow_findings.py tests/integration/test_patient_flow_findings_observability.py` and `./scripts/test-in-container.sh integration`.
      Contract: slices/slice-002-censo-filter-and-observability.md

## Workflow follow-up

- Run full containerized `./scripts/test-in-container.sh quality-gate` and `./scripts/test-in-container.sh integration` before human review.
- Archive the change after implementation and human review are accepted.
