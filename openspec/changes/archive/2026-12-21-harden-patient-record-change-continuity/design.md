# Design: Harden Patient Record Change Continuity

## Context

When the source system (AGHU/Tasy) unifies or changes a patient's `prontuario`, SIRHOSP sees the old key disappear from the census and a new key appear in the same bed with the same admission date. The new key may be unknown or may already exist in `Patient` from an earlier closed stay. Without continuity, clinical history and open admissions stay orphaned under the dead key, `pending_items` blocks for ~53 minutes behind FIFO census ingestion, `InvalidPayload` retries loop on the dead key, and `merge_patients` drops `PatientMovement` and `PatientIdentifierHistory`.

## Decisions

### D1: `PatientSourceAlias` and centralized `resolve_patient_by_source_key`

- Add `PatientSourceAlias` to `apps/patients/models.py`:
  - `patient = ForeignKey(Patient, on_delete=CASCADE, related_name="source_aliases")`
  - `source_system = CharField(max_length=100, default="tasy")`
  - `alias_key = CharField(max_length=255)`
  - `first_seen_at = DateTimeField(auto_now_add=True)`
  - Constraint: `UniqueConstraint(fields=["source_system", "alias_key"], name="uq_patient_source_alias_key")`
- Keep `PatientIdentifierHistory` strictly as an append-only audit log.
- Add `resolve_patient_by_source_key(source_key: str, *, source_system: str = "tasy") -> Patient | None` in `apps/patients/services.py`:
  1. Strip `source_key`; return `None` if empty.
  2. Look up `Patient.objects.filter(source_system=source_system, patient_source_key=key).first()`.
  3. If missing, look up `PatientSourceAlias.objects.select_related("patient").filter(source_system=source_system, alias_key=key).first()`.
- Wire `resolve_patient_by_source_key` (and alias-aware `search_patients`) into:
  - `apps/patients/reconciliation.py::decide_discharge_match`
  - `apps/discharges/services.py::process_discharges`
  - `apps/patients/services.py::search_patients` (include `Q(source_aliases__alias_key__icontains=query)` with `.distinct()`)
  - `apps/ingestion/services.py::_upsert_patient`
- Fix `apps/patients/admin.py::PatientAdmin`: remove the blind "keep lowest ID" assumption; require explicit selection or target the record key with active/most-recent admission rather than silently deleting the live key.

### D2: Hardened `merge_patients`, `PatientMergeOperation`, and operator CLI

- Keep `Patient` free of `merged_into` (avoiding global manager changes across all apps).
- Add structural-only `PatientMergeOperation` to `apps/patients/models.py` (never storing patient names, record keys, CPFs, or clinical text):
  - `operation_uuid = UUIDField(default=uuid.uuid4, unique=True, editable=False)`
  - `keep_patient_id = BigIntegerField()`, `merged_patient_id = BigIntegerField()`
  - `source_system = CharField(max_length=100, default="tasy")`
  - `trigger_kind = CharField(max_length=32)` (`"auto_gold"`, `"auto_silver"`, `"manual_cli"`, `"manual_admin"`)
  - `evidence_tier = CharField(max_length=32, blank=True, default="")`
  - `before_state = JSONField(default=dict)`, `relation_manifest = JSONField(default=dict)`
  - `rolled_back_at = DateTimeField(null=True, blank=True)`, `created_at = DateTimeField(auto_now_add=True)`
- Implement `apps/patients/patient_merge.py` (with `apps/patients/services.py::merge_patients` delegating for backward compatibility):
  1. **Exhaustive reverse-FK registry:** Inspect `Patient._meta.related_objects` at runtime. Supported concrete reverse FKs: `patients.Admission`, `clinical_docs.ClinicalEvent`, `census.PatientMovement`, `patients.PatientIdentifierHistory`, `patients.PatientSourceAlias`. Any unclassified FK raises `UnhandledPatientRelation` before mutation.
  2. **Deterministic row locking:** Lock `keep` and `merge` in ascending PK order inside `transaction.atomic()`.
  3. **Relation transfer & deduplication:**
     - `PatientMovement`: deduplicate on `(movement_date, sector)`; if both patients have the pair, preserve non-null `source_movement_at` on `keep`'s row and delete the duplicate; otherwise re-point to `keep`, then recalculate `sequence`.
     - `Admission.all_objects`, `ClinicalEvent`, `PatientIdentifierHistory`, `PatientSourceAlias`: re-point to `keep`.
  4. **Demographic gap-fill:** Copy non-empty demographic fields from `merge` to `keep` only where `keep`'s field is empty/null (never overwrite non-empty data on `keep`).
  5. **Alias & history:** Create `PatientSourceAlias(patient=keep, source_system=keep.source_system, alias_key=merge.patient_source_key)` (idempotent) and `PatientIdentifierHistory(identifier_type="patient_merge", old_value=merge.patient_source_key, new_value=keep.patient_source_key)`.
  6. **Optional same-date admission consolidation:** When both patients share a single open episode on the same `America/Bahia` local date, invoke `merge_admissions` with older PK as canonical and newer PK as `merged_into`.
  7. **Queue cleanup:** Cancel `queued` `IngestionRun` rows for `merge.patient_source_key` with reason `"superseded_patient_key"`.
  8. **Audit & rollback:** Write `PatientMergeOperation` (storing structural IDs, moved PK lists, demographic diff, and admission merge UUID) and delete `merge`. Provide `rollback_patient_merge(operation_uuid)` to recreate the deleted `Patient` row with its original PK/key, restore moved relations, reverse any linked `AdmissionMergeOperation`, and mark `rolled_back_at` (refusing atomically on drift).
- Add management command `apps/patients/management/commands/consolidate_patient_record_change.py`:
  - Supports `--old-key`, `--new-key`, `--dry-run` (default), `--apply`, and `--rollback <uuid>`.

### D3: `IngestionRun.priority` queue prioritization

- Add migration `apps/ingestion/migrations/0008_ingestionrun_priority.py`:
  - `IngestionRun.priority = models.SmallIntegerField(default=0, db_index=True)`
- Define constants in `apps/ingestion/services.py`:
  - `PRIORITY_NORMAL = 0`
  - `PRIORITY_NEW_INPATIENT = 10`
  - `PRIORITY_RECORD_CHANGE = 20`
- Update `queue_admissions_only_run` and `queue_demographics_only_run` to accept `priority: int = PRIORITY_NORMAL`; if a matching `queued` run already exists with lower priority, raise its priority to the new value.
- Update `_claim_eligible_run` in `apps/ingestion/management/commands/process_ingestion_runs_persistent_session.py` (and `process_ingestion_runs.py` for parity) to `.order_by("-priority", "pk")`.
- In `apps/census/services.py::process_census_snapshot`, compute which occupied `prontuario`s currently have zero canonical open admissions (`Admission.objects.filter(discharge_date__isnull=True)`). Enqueue those with `PRIORITY_NEW_INPATIENT`, and detected record-change candidates with `PRIORITY_RECORD_CHANGE`.

### D4: Two-stage detection and strong-confirmation auto-consolidation

- Add `PatientRecordChangeCase` to `apps/patients/models.py` (in migration `0007`):
  - `source_system`, `old_patient` (nullable FK `SET_NULL`), `new_patient` (nullable FK `SET_NULL`), `old_source_key`, `new_source_key`, `ward`, `bed`, `census_admission_date` (`DateField`, nullable), `detected_run` (FK `ingestion.IngestionRun`, `SET_NULL`), `status` (`pending_confirmation`, `auto_merged`, `manual_review_required`, `conflict`, `dismissed`), `evidence_tier` (`gold`, `silver`, `""`), `merge_operation` (nullable FK `PatientMergeOperation`, `SET_NULL`), `resolution_notes` (`CharField`, structural code only), `resolved_at`, `created_at`, `updated_at`.
  - Partial unique constraint: `UniqueConstraint(fields=["source_system", "old_source_key", "new_source_key"], condition=Q(resolved_at__isnull=True), name="uq_open_record_change_case")`.
- **Stage 1 (`apps/census/record_change.py`):**
  - Called from `process_census_snapshot` on accepted complete snapshots when a preceding accepted census run exists.
  - Evaluates every occupied `new_key` that was **absent** in the preceding accepted photo and currently has **zero canonical open admissions** (covers both `created=True` and pre-existing `Patient` rows).
  - Finds candidates `old_patient` (`old_key != new_key`) where:
    1. `old_key` was `OCCUPIED` in the exact same `(setor, leito)` in the preceding accepted photo and is absent in the current photo;
    2. `norm(old_patient.name) == norm(new_row.nome)`;
    3. `old_patient` has exactly 1 canonical open admission whose `America/Bahia` local date matches `new_row.data_internacao`.
  - Only when `len(candidates) == 1` does Stage 1 create/reuse an open `PatientRecordChangeCase(status="pending_confirmation")` and return `new_key` as a `PRIORITY_RECORD_CHANGE` key.
- **Stage 2 (`apps/patients/record_change.py`):**
  - Triggered after `admissions_only` or `demographics_only` succeeds for `new_key` (when an open `pending_confirmation` case exists).
  - Waits until **both** `admissions_only` and `demographics_only` have succeeded for `new_key` at or after `case.created_at`.
  - Verifies clinical confirmation: `new_patient` has a single canonical open admission on the same `America/Bahia` local date as `old_patient`'s single canonical open admission.
  - **Conflict check (fail closed):** If any non-empty strong field present on both `old_patient` and `new_patient` diverges (`cpf`, `cns`, `date_of_birth`, normalized `mother_name`), set `status="conflict"`, `resolved_at=now`, and stop.
  - **Auto-consolidation tiers** (only when zero conflicts):
    - **Gold:** (`cpf` equal and non-empty) OR (`cns` equal and non-empty) OR (`date_of_birth` equal and non-empty AND `norm(mother_name)` equal and non-empty).
    - **Silver:** `norm(name)` equal AND same `(setor, leito)` AND exact `admission_date` timestamp equality AND non-provisional name (rejects prefixes `RN DE`, `"RN "`, `RECEM NASCIDO`, `FILHO DE`, `GEMELAR`).
  - Gold/Silver executes hardened `merge_patients` (`keep=new_patient`, `merge=old_patient`, consolidating the open admission pair with `old_admission` canonical), sets `status="auto_merged"`, `evidence_tier`, `merge_operation`, `resolved_at=now`.
  - Anything else (e.g., provisional newborn name, missing timestamp precision without Gold IDs) sets `status="manual_review_required"` for operator review.

### D5: Dead-key retry short-circuit

- In `process_ingestion_runs_persistent_session.py::_process_admissions_only`, inside `except EmptyAdmissionsSnapshotError:`:
  - After checking `encounter_fallback` (or before failing closed), if `PatientSourceAlias.objects.filter(source_system="tasy", alias_key=patient_record).exists()` is true, finalize the run cleanly without retry (`status="failed"`, `failure_reason="superseded_patient_key"`, `next_retry_at=None`) and return.

### D6: Zero-PHI observability

- Extend `apps/ingestion/pipeline_health.py` with aggregate-only metrics:
  - `record_change_cases`: counts grouped by `status` (plus open `pending_confirmation` / `manual_review_required` / `conflict` totals).
  - `repeated_invalid_payload_records`: count of distinct `patient_record` values with `>= 3` consecutive `invalid_payload` failures on `admissions_only` in the recent window (count only; never expose record keys or names in aggregate health payloads).
  - `new_inpatient_mirror_latency_p95_seconds`: p95 seconds between `IngestionRun.queued_at` and `finished_at` for `priority >= PRIORITY_NEW_INPATIENT` `admissions_only` runs in the recent window.

### Architectural boundaries (`import-linter`)

- `apps.patients` and `apps.census` remain independent of `apps.services_portal` and `apps.upstream_api`.
- `apps.clinical_docs` remains a leaf app: `apps.patients.patient_merge` imports `ClinicalEvent` inside service functions (matching existing `merge_patients`), never from `apps.clinical_docs` outward.
- Playwright remains isolated inside `apps.ingestion`.
