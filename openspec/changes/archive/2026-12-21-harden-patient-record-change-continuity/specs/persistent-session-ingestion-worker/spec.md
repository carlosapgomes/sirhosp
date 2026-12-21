# persistent-session-ingestion-worker Delta Specification

## ADDED Requirements

### Requirement: Worker claims queued runs in descending priority order

`_claim_eligible_run` in the persistent-session ingestion worker (and the standard ingestion worker) SHALL claim eligible queued runs ordered by `("-priority", "pk")` so high-priority new inpatients and record-change candidates bypass routine census backlog.

#### Scenario: Higher-priority run is claimed ahead of older normal-priority runs

- **WHEN** a normal-priority run (`priority=0`) and a high-priority run (`priority=20`) are both queued and eligible
- **THEN** `_claim_eligible_run` claims the `priority=20` run first regardless of primary key order.

### Requirement: Worker triggers record-change confirmation after admissions or demographics success

After `admissions_only` or `demographics_only` succeeds for a `patient_record` that has a `pending_confirmation` `PatientRecordChangeCase` as `new_source_key`, the worker SHALL invoke Stage 2 record-change evaluation.

#### Scenario: Second ingestion intent completion triggers Stage 2 evaluation

- **WHEN** `admissions_only` has already succeeded for a pending record-change key and `demographics_only` completes cleanly
- **THEN** Stage 2 evaluation runs and consolidates or classifies the `PatientRecordChangeCase`.
