# Tasks: Harden Patient Record Change Continuity

- [x] S1 — Implement `PatientSourceAlias`, alias-aware patient resolution, hardened `merge_patients` with `PatientMergeOperation`, and operator CLI
      Contract: slices/slice-001-patient-alias-and-hardened-merge.md
- [x] S2 — Add `IngestionRun.priority` and prioritize new inpatients and record-change candidates in census enqueues and worker claims
      Contract: slices/slice-002-ingestion-queue-priority.md
- [x] S3 — Implement two-stage record-change detection, Gold/Silver auto-consolidation, and dead-key retry short-circuit
      Contract: slices/slice-003-two-stage-record-change-continuity.md
- [x] S4 — Expose zero-PHI record-change, repeated `invalid_payload`, and mirror-latency metrics in pipeline health
      Contract: slices/slice-004-record-change-observability.md
