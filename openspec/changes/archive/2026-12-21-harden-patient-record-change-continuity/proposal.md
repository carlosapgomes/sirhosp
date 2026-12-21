# Change: Harden Patient Record Change Continuity

## Why

On 2026-12-21, the source system changed an inpatient's record number (`prontuario`) between two census snapshots (2h08m apart), likely due to an AGHU registration unification into a pre-existing definitive record. Because SIRHOSP identifies patients exclusively by `(source_system, patient_source_key)`, the system treated the new record number as a brand-new patient, leaving the real open admission (with 48 clinical events) orphaned under the abandoned record key and creating a duplicate open admission under the new key.

This exposed five coupled structural gaps:

1. **No record-key continuity or alias lookup:** `Patient` has no alias table (`PatientSourceAlias`), and `PatientIdentifierHistory` is never queried by discharge reconciliation, eligibility, or ingestion lookups. Additionally, `DEMOGRAPHIC_UPDATE_FIELDS` omits `patient_source_key` and the persistent worker aborts on record-key mismatch.
2. **Unsafe `merge_patients`:** `apps/patients/services.py::merge_patients` only re-points `Admission` and `ClinicalEvent` before calling `merge.delete()`, cascading away `PatientMovement` and `PatientIdentifierHistory`. `PatientAdmin` also blindly keeps the lowest PK (which would retain the dead key).
3. **53-minute `pending_items` block:** The persistent worker claims `IngestionRun` strictly in FIFO order (`pk`), placing newly arrived or record-changed inpatients behind ~116 existing census runs.
4. **Dead-key infinite retries:** Empty `admissions_only` captures for an abandoned record key fail repeatedly as `invalid_payload` instead of recognizing that the key was superseded.
5. **Pre-existing definitive record edge case:** In AGHU unifications, the "new" record key in the census may already exist in `Patient` from a prior closed admission, so detection cannot trigger only on `Patient.objects.get_or_create(..., created=True)`.

## What Changes

1. **Patient alias & hardened merge (`patient-record-change-continuity`):**
   - Add `PatientSourceAlias` (`uq_patient_source_alias_key`) and centralize `resolve_patient_by_source_key` across patient lookups, discharge reconciliation (`decide_discharge_match`, `process_discharges`), search, and evolution upsert.
   - Keep `Patient` simple (no `Patient.merged_into`), adding structural-only `PatientMergeOperation` (zero PHI/PII) and hardening `apps/patients/patient_merge.py` with an exhaustive reverse-FK registry, row locks in deterministic PK order, `PatientMovement` deduplication on `(movement_date, sector)`, demographic gap-filling, optional atomic same-day `merge_admissions` (always keeping the older PK admission canonical), cancellation of queued runs for the superseded key, and UUID rollback.
   - Update `PatientAdmin` to select the surviving patient explicitly instead of assuming lowest PK, and add operator CLI `consolidate_patient_record_change` (`--dry-run` default, `--apply`, `--rollback`).
2. **Queue prioritization (`persistent-session-ingestion-worker`, `census-snapshot-processing`):**
   - Add `IngestionRun.priority` (`SmallIntegerField(default=0, db_index=True)`) and claim runs ordered by `("-priority", "pk")`.
   - Assign `PRIORITY_NEW_INPATIENT = 10` to occupied census patients with zero canonical open admissions and `PRIORITY_RECORD_CHANGE = 20` to detected record-change candidates.
3. **Two-stage detection & strong-confirmation auto-consolidation (`patient-record-change-continuity`, `census-snapshot-processing`, `persistent-session-ingestion-worker`):**
   - Stage 1 (census): detect occupied patients absent in the previous accepted census photo who have zero canonical open admissions (new or pre-existing `Patient`) and uniquely match a vanished occupied patient on normalized name, same `(setor, leito)`, and single open admission matching `data_internacao` (`America/Bahia`). Record `PatientRecordChangeCase` and prioritize ingestion.
   - Stage 2 (post-ingestion): once both `admissions_only` and `demographics_only` succeed for the new key, verify clinical episode alignment, fail closed to `conflict` on any strong demographic divergence (`cpf`, `cns`, `date_of_birth`, normalized `mother_name`), and auto-consolidate only on Gold (`cpf`, `cns`, or `date_of_birth` + `mother_name`) or Silver (exact timestamp match + same bed + non-provisional name excluding `RN DE`/`"RN "`/`RECEM NASCIDO`/`FILHO DE`/`GEMELAR`).
   - Short-circuit `EmptyAdmissionsSnapshotError` retries when `patient_record` is already in `PatientSourceAlias` (`superseded_patient_key`).
4. **Zero-PHI observability (`ingestion-pipeline-health`):**
   - Add aggregate counters in `pipeline_health.py` for `record_change_cases` by status, `repeated_invalid_payload_records` (`>= 3` consecutive failures), and `new_inpatient_mirror_latency_p95_seconds`.

## Impact

- **Affected capabilities:** `patient-record-change-continuity` (new), `census-snapshot-processing`, `persistent-session-ingestion-worker`, `admission-exit-reconciliation`, `ingestion-pipeline-health`.
- **Database migrations:**
  - `apps/patients/migrations/0007_patient_record_change_continuity.py` (`PatientSourceAlias`, `PatientMergeOperation`, `PatientRecordChangeCase`)
  - `apps/ingestion/migrations/0008_ingestionrun_priority.py` (`IngestionRun.priority`)
- **Explicit non-goals:** No `Patient.merged_into` soft-delete on `Patient`, no automatic merge on demographic conflict or provisional newborn (`RN`) names, and no changes to `import-linter` app boundaries.
