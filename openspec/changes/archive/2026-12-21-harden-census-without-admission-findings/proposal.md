# Proposal

## Why

Production measurements (2026-12-20) revealed two operational blind spots in `patient_flow_findings.py` for patients currently occupying beds in the census without an active admission (Problem 2):

1. `recent_encounter_without_admission` (`info`, no manual review) currently has no time expiration, so patients who remain in the census for more than 48 hours without formal admission stay permanently labeled as informational even after `admissions_only` fails closed with `invalid_payload`.
2. Returning patients with prior closed admissions (`discharge_date` set) who remain in the census for more than 48 hours without a new open admission currently receive `None` (`NO_FINDING`), making them invisible on `/censo`, `/beds`, and admissions pages.

## What Changes

- **48h expiration & overdue escalation (`patient-flow-findings`):**
  - Limit `recent_encounter_without_admission` (`info`) to `<= 48h` (`now - latest_outcome_at <= 48h`, fail-closed on future timestamps).
  - Introduce `census_without_admission_overdue` (`warning`, `requires_manual_review=True`, label _"Presença no censo sem internação há mais de 48h"_) when a non-newborn patient has no active admission and either:
    - a prior `recent_encounter_without_admission` outcome has exceeded 48 hours without a newer admission, or
    - sustained active census presence (`PatientMovement` with empty `discharge_type`) exceeds 48 hours and any prior closed admission ended more than 48 hours ago (or none exists).
- **Census filter & WYSIWYG export (`patient-flow-findings`):**
  - Support `?finding=sem_internacao` on `/censo` (and WYSIWYG CSV/XLSX export parity), filtering to `census_without_admission_overdue` while preserving `?finding=residual` and existing authorization.

### Non-goals

- Modifying `EmptyAdmissionsSnapshotError` / `invalid_payload` fail-closed behavior in ingestion workers (`ensure_nonempty_batch_admissions` remains intact).
- Creating new database models, migrations, or persisted workflow states (`patient-flow-findings` stays derived, auto-resolving, and bounded to 5 bulk queries).
- Implementing application code during this planning step.

### Risks and Mitigations

- **False positives on recently discharged patients still physically in a bed:** Mitigated by suppressing `census_without_admission_overdue` whenever `latest_discharge_at` is within the last 48 hours (`now - latest_discharge_at <= 48h`).
- **Query regression on `/censo`:** Mitigated by reusing `discharge_date` already fetched in Query 2 and computing `active_since` via conditional `Min("first_seen_at", filter=Q(discharge_type=""))` inside existing Query 5, keeping the exact 5-query budget.

## Capabilities

### New Capabilities

<!-- None: all behavioral changes extend patient-flow-findings. -->

### Modified Capabilities

- `patient-flow-findings`: 48h expiration on `recent_encounter_without_admission`, new `census_without_admission_overdue` finding (`warning`, `requires_manual_review=True`), hospital-accessible Portuguese label, and `/censo` `?finding=sem_internacao` filter with export parity.

## Impact

- **Classifier:** `apps/ingestion/patient_flow_findings.py` (`classify_patient_finding`, `build_patient_flow_findings`, `_FINDING_SPECS`, `ALL_FINDING_CODES`).
- **Portal & Export:** `apps/services_portal/views.py`, `apps/services_portal/templates/services_portal/censo.html`.
- **Database & Scraping:** Zero migrations, zero worker/extractor changes; phase-1 modular monolith preserved.
