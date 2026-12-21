"""Patient and Admission domain models (Slice S1)."""

import uuid

from django.db import models
from django.db.models import F, Q

# ---------------------------------------------------------------------------
# Canonical exit reconciliation taxonomy (RPSA-S2).
# Single source of truth for reconciliation statuses and exit types; the
# database check constraints below enforce exactly these values.
# ---------------------------------------------------------------------------

RECONCILIATION_STATUS_PENDING = "pending"
"""Evidence has not produced a reconciliation outcome yet."""
RECONCILIATION_STATUS_RECONCILED = "reconciled"
"""Evidence closed (or corrected) one uniquely matched admission."""
RECONCILIATION_STATUS_ALREADY_RECONCILED = "already_reconciled"
"""Evidence repeated against an admission already closed at the same time."""
RECONCILIATION_STATUS_PATIENT_NOT_FOUND = "patient_not_found"
"""No mirrored patient resolves for the evidence."""
RECONCILIATION_STATUS_ADMISSION_NOT_FOUND = "admission_not_found"
"""Patient resolves but no compatible admission does."""
RECONCILIATION_STATUS_AMBIGUOUS = "ambiguous"
"""Multiple candidates remain without contradictory strong identifiers."""
RECONCILIATION_STATUS_CONFLICT = "conflict"
"""Contradictory strong identifiers or a temporally unvalidatable match."""
RECONCILIATION_STATUS_INVALID_EXIT_DATETIME = "invalid_exit_datetime"
"""Exit is earlier than the matched admission start."""

RECONCILIATION_STATUSES = (
    RECONCILIATION_STATUS_PENDING,
    RECONCILIATION_STATUS_RECONCILED,
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
    RECONCILIATION_STATUS_PATIENT_NOT_FOUND,
    RECONCILIATION_STATUS_ADMISSION_NOT_FOUND,
    RECONCILIATION_STATUS_AMBIGUOUS,
    RECONCILIATION_STATUS_CONFLICT,
    RECONCILIATION_STATUS_INVALID_EXIT_DATETIME,
)

RECONCILIATION_STATUS_CHOICES = [
    (RECONCILIATION_STATUS_PENDING, "Pending"),
    (RECONCILIATION_STATUS_RECONCILED, "Reconciled"),
    (RECONCILIATION_STATUS_ALREADY_RECONCILED, "Already reconciled"),
    (RECONCILIATION_STATUS_PATIENT_NOT_FOUND, "Patient not found"),
    (RECONCILIATION_STATUS_ADMISSION_NOT_FOUND, "Admission not found"),
    (RECONCILIATION_STATUS_AMBIGUOUS, "Ambiguous"),
    (RECONCILIATION_STATUS_CONFLICT, "Conflict"),
    (RECONCILIATION_STATUS_INVALID_EXIT_DATETIME, "Invalid exit datetime"),
]

EXIT_HOSPITAL_DISCHARGE = "hospital_discharge"
EXIT_DEATH = "death"
EXIT_UNKNOWN = "unknown"

EXIT_TYPES = (EXIT_HOSPITAL_DISCHARGE, EXIT_DEATH, EXIT_UNKNOWN)

EXIT_TYPE_CHOICES = [
    (EXIT_HOSPITAL_DISCHARGE, "Hospital discharge"),
    (EXIT_DEATH, "Death"),
    (EXIT_UNKNOWN, "Unknown"),
]




class Patient(models.Model):
    """Read-only mirror of patient demographic data from external source.

    Fields:
        patient_source_key: External patient identifier from source system.
        source_system: Origin system identifier (default: "tasy").
        social_name: Nome social do paciente.
        gender_identity: Gênero (identidade de gênero) do paciente.
        race_color: Raça/Cor declarada do paciente.
        cns: Cartão Nacional de Saúde.
        cpf: CPF number (fiscal identifier).
    """

    patient_source_key = models.CharField(max_length=255)
    source_system = models.CharField(max_length=100, default="tasy")

    name = models.CharField(max_length=512)
    social_name = models.CharField(max_length=512, blank=True, default="")
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=20, blank=True, default="")
    gender_identity = models.CharField(max_length=50, blank=True, default="")
    mother_name = models.CharField(max_length=512, blank=True, default="")
    father_name = models.CharField(max_length=512, blank=True, default="")
    race_color = models.CharField(max_length=50, blank=True, default="")
    birthplace = models.CharField(max_length=200, blank=True, default="")
    nationality = models.CharField(max_length=100, blank=True, default="")
    marital_status = models.CharField(max_length=50, blank=True, default="")
    education_level = models.CharField(max_length=100, blank=True, default="")
    profession = models.CharField(max_length=200, blank=True, default="")

    cns = models.CharField(max_length=50, blank=True, default="")
    cpf = models.CharField(max_length=20, blank=True, default="")

    phone_home = models.CharField(max_length=30, blank=True, default="")
    phone_cellular = models.CharField(max_length=30, blank=True, default="")
    phone_contact = models.CharField(max_length=30, blank=True, default="")

    street = models.CharField(max_length=300, blank=True, default="")
    address_number = models.CharField(max_length=20, blank=True, default="")
    address_complement = models.CharField(max_length=200, blank=True, default="")
    neighborhood = models.CharField(max_length=200, blank=True, default="")
    city = models.CharField(max_length=200, blank=True, default="")
    state = models.CharField(max_length=5, blank=True, default="")
    postal_code = models.CharField(max_length=15, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_system", "patient_source_key"],
                name="uq_patient_src",
            ),
        ]
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class AdmissionQuerySet(models.QuerySet):
    """Queryset helpers for admission identity semantics."""

    def canonical(self) -> "AdmissionQuerySet":
        """Exclude admissions merged into another canonical row."""
        return self.filter(merged_into__isnull=True)


class AdmissionManager(models.Manager["Admission"]):
    """Default manager: canonical admissions only (merged rows hidden)."""

    def get_queryset(self) -> AdmissionQuerySet:
        return AdmissionQuerySet(self.model, using=self._db).canonical()

    def canonical(self) -> AdmissionQuerySet:
        return self.get_queryset()


class Admission(models.Model):
    """Mirror of hospital admission linked to a Patient.

    Fields:
        source_admission_key: External admission identifier
            (e.g. admissionKey).
        source_patient_reference: Patient registration number as seen
            during this admission (for reconciliation).
        merged_into: Canonical admission when this row was merged as a
            duplicate; merged rows keep their identity for audit and are
            excluded from clinical listings via the default manager.

    Managers:
        objects: Canonical admissions only (``merged_into`` is null).
        all_objects: Unfiltered maintenance access, including merged rows.
    """

    patient = models.ForeignKey(
        Patient, on_delete=models.CASCADE,
        related_name="admissions",
    )

    source_admission_key = models.CharField(max_length=255)
    source_system = models.CharField(max_length=100, default="tasy")

    admission_date = models.DateTimeField(null=True, blank=True)
    discharge_date = models.DateTimeField(null=True, blank=True)

    ward = models.CharField(max_length=100, blank=True, default="")
    bed = models.CharField(max_length=50, blank=True, default="")

    source_patient_reference = models.CharField(
        max_length=255, blank=True, default="",
    )

    merged_into = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="merged_from",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AdmissionManager()
    all_objects = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_system", "source_admission_key"],
                name="uq_adm_src",
            ),
            models.CheckConstraint(
                condition=~models.Q(pk=models.F("merged_into")),
                name="ck_admission_no_self_merge",
            ),
        ]
        ordering = ["-admission_date"]

    def __str__(self) -> str:
        return (
            f"Admission {self.source_admission_key} "
            f"({self.patient.name})"
        )


class AdmissionSourceAlias(models.Model):
    """External admission key observed for one canonical Admission.

    The source system can change the admission key inside a single episode;
    every observed key is preserved here so layered identity resolution can
    reuse the canonical admission instead of creating a duplicate. The
    ``(source_system, alias_key)`` uniqueness guarantees one alias resolves
    to exactly one canonical admission.
    """

    admission = models.ForeignKey(
        Admission,
        on_delete=models.CASCADE,
        related_name="source_aliases",
    )
    source_system = models.CharField(max_length=100, default="tasy")
    alias_key = models.CharField(max_length=255)
    first_seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_system", "alias_key"],
                name="uq_admission_source_alias_key",
            ),
        ]
        ordering = ["-first_seen_at"]

    def __str__(self) -> str:
        return f"{self.source_system}:{self.alias_key} -> #{self.admission_id}"


class ReconciliationEvent(models.Model):
    """Append-only audit of one canonical exit-reconciliation attempt.

    One row is created per attempted reconciliation (RPSA-S2). Payloads
    carry structural state required for traceability and reversibility —
    source evidence kind/primary key, status, exit type, reason code and
    prior/new ``discharge_date`` values — and never duplicate patient
    identity (name, record number) or clinical text. Application code only
    creates rows: audit is retained indefinitely and must never be updated
    or deleted through services.
    """

    operation_uuid = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
    )
    source_kind = models.CharField(
        max_length=50,
        help_text="Evidence kind (e.g. discharge_record).",
    )
    source_id = models.BigIntegerField(
        help_text="Primary key of the evidence row (no FK: audit outlives evidence).",
    )
    admission = models.ForeignKey(
        Admission,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reconciliation_events",
        help_text="Candidate or matched admission, when one resolved.",
    )
    status = models.CharField(
        max_length=32,
        choices=RECONCILIATION_STATUS_CHOICES,
    )
    exit_type = models.CharField(
        max_length=32,
        choices=EXIT_TYPE_CHOICES,
        default=EXIT_UNKNOWN,
    )
    reason_code = models.CharField(max_length=64, blank=True, default="")
    prior_discharge_date = models.DateTimeField(null=True, blank=True)
    new_discharge_date = models.DateTimeField(null=True, blank=True)
    details_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["source_kind", "source_id"],
                name="ix_recon_event_source",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=RECONCILIATION_STATUSES),
                name="ck_reconciliation_event_status",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"ReconciliationEvent {self.operation_uuid} "
            f"[{self.status}] {self.source_kind}#{self.source_id}"
        )


class AdmissionMergeOperation(models.Model):
    """Append-only operation audit of one source-confirmed merge (RPSA-S4).

    One row per merge execution. Payloads carry the structural state
    required for reversibility — canonical/merged admission primary keys,
    source-confirmation fingerprint metadata, per-relation movement
    manifest and before/after field snapshots — and never duplicate
    patient identity (name, record number) or clinical text. Admission
    identifiers are stored as plain integers (no FK, no reverse
    accessors): the audit outlives everything it points to, mirroring the
    ``ReconciliationEvent.source_id`` precedent.

    Application code never updates or deletes the recorded payload. The
    single sanctioned state transition is ``rolled_back_at`` (null while
    the merge stands); a blocked rollback writes nothing at all.
    """

    operation_uuid = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
    )
    canonical_admission_id = models.BigIntegerField(
        help_text="Oldest (winning) Admission primary key.",
    )
    merged_admission_id = models.BigIntegerField(
        help_text="Newer Admission primary key marked ``merged_into``.",
    )
    patient_id = models.BigIntegerField(
        help_text=(
            "Internal Patient primary key shared by both admissions "
            "(structural only; never a name or record number)."
        ),
    )
    source_fingerprint = models.CharField(
        max_length=64,
        help_text=(
            "SHA-256 digest of the source-confirmation snapshot that "
            "authorized the merge (structural content only)."
        ),
    )
    source_episode_count = models.PositiveSmallIntegerField(default=1)
    confirmed_local_date = models.DateField(
        help_text="America/Bahia local admission date the source confirmed.",
    )
    source_confirmed_at = models.DateTimeField(null=True, blank=True)
    before_state = models.JSONField(default=dict)
    relation_manifest = models.JSONField(default=dict)
    rolled_back_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["canonical_admission_id"],
                name="ix_adm_merge_op_canon",
            ),
            models.Index(
                fields=["merged_admission_id"],
                name="ix_adm_merge_op_merged",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    canonical_admission_id__lt=F("merged_admission_id")
                ),
                name="ck_adm_merge_op_oldest_canonical",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"AdmissionMergeOperation {self.operation_uuid} "
            f"#{self.merged_admission_id} -> #{self.canonical_admission_id}"
        )


# ---------------------------------------------------------------------------
# Stale-admission case taxonomy (RPSA-S5).
# One conservative case per open canonical admission; resolution and enqueue
# outcomes are structural state only and never carry patient identity.
# ---------------------------------------------------------------------------

class StaleAdmissionCase(models.Model):
    """Conservative two-census absence suspicion for one open admission.

    Created only from accepted complete census runs (snapshots that pass
    ``validate_snapshot_completeness`` inside ``process_census_snapshot``).
    Absence never writes ``Admission.discharge_date``: eligibility only
    schedules a bounded, deduplicated ``admissions_only`` source
    confirmation under case-level cooldowns. At most one open case exists
    per admission; reappearance in an accepted census resolves the case.
    """

    class ResolutionReason(models.TextChoices):
        REAPPEARED = "reappeared", "Reappeared in an accepted census"
        EXIT_CONFIRMED = "exit_confirmed", "Admission exit confirmed by reconciliation"

    class SuspicionKind(models.TextChoices):
        CENSUS_ABSENCE = "census_absence", "Absent from consecutive censuses"
        SUPERSEDED_BY_NEWER_OPEN_ADMISSION = (
            "superseded_by_newer_open_admission",
            "Superseded by newer open admission",
        )

    class EnqueueOutcome(models.TextChoices):
        INCONCLUSIVE = "inconclusive", "Inconclusive source confirmation"
        CONCLUSIVE_NO_EXIT = "conclusive_no_exit", "Source confirmed no exit"
        MISSING_FROM_SOURCE = (
            "missing_from_source",
            "Missing from source capture",
        )

    admission = models.ForeignKey(
        Admission,
        on_delete=models.CASCADE,
        related_name="stale_cases",
        help_text="Open canonical admission under conservative suspicion.",
    )
    suspicion_kind = models.CharField(
        max_length=40,
        choices=SuspicionKind.choices,
        default=SuspicionKind.CENSUS_ABSENCE,
        help_text=(
            "Origin of the reconciliation suspicion: consecutive census "
            "absence or shadowing by a newer open admission."
        ),
    )
    first_absence_run = models.ForeignKey(
        "ingestion.IngestionRun",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Accepted census run of the first confirmed absence.",
    )
    first_absence_at = models.DateTimeField(
        help_text=(
            "Capture timestamp of the first absence run; the 30-minute "
            "eligibility window is measured from here (inclusive)."
        ),
    )
    last_absence_run = models.ForeignKey(
        "ingestion.IngestionRun",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Latest accepted census run that omitted the patient.",
    )
    last_absence_at = models.DateTimeField(
        help_text="Capture timestamp of the latest absence run.",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_reason = models.CharField(
        max_length=32,
        choices=ResolutionReason.choices,
        blank=True,
        default="",
        help_text="Set together with resolved_at; empty while the case is open.",
    )
    last_enqueued_run = models.ForeignKey(
        "ingestion.IngestionRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Latest admissions_only confirmation run requested.",
    )
    last_enqueued_at = models.DateTimeField(null=True, blank=True)
    last_enqueue_outcome = models.CharField(
        max_length=32,
        choices=EnqueueOutcome.choices,
        blank=True,
        default="",
        help_text=(
            "Classified at the next evaluation from the run status plus "
            "admission state; empty while the latest attempt is pending."
        ),
    )
    last_outcome_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Reference instant of the cooldown (run completion).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["first_absence_at", "pk"]
        permissions = [
            (
                "review_reconciliation_cases",
                "Can review reconciliation cases",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["admission"],
                condition=Q(resolved_at__isnull=True),
                name="uq_stale_case_open_per_admission",
            ),
            models.CheckConstraint(
                condition=Q(last_absence_at__gte=F("first_absence_at")),
                name="ck_stale_case_absence_order",
            ),
            models.CheckConstraint(
                condition=Q(resolved_at__isnull=True, resolution_reason="")
                | (
                    Q(resolved_at__isnull=False)
                    & ~Q(resolution_reason="")
                ),
                name="ck_stale_case_resolution_consistent",
            ),
        ]
        verbose_name = "Stale Admission Case"
        verbose_name_plural = "Stale Admission Cases"

    def __str__(self) -> str:
        return f"StaleAdmissionCase #{self.pk} admission={self.admission_id}"


class PatientIdentifierHistory(models.Model):
    """Audit trail for patient identifier changes.

    Fields:
        identifier_type: Type of identifier changed
            (e.g. patient_source_key, cns, cpf).
    """

    patient = models.ForeignKey(
        Patient, on_delete=models.CASCADE,
        related_name="id_history",
    )
    identifier_type = models.CharField(max_length=100)
    old_value = models.CharField(max_length=255, blank=True, default="")
    new_value = models.CharField(max_length=255, blank=True, default="")
    changed_at = models.DateTimeField(auto_now_add=True)
    ingestion_run = models.ForeignKey(
        "ingestion.IngestionRun",
        on_delete=models.SET_NULL, null=True, blank=True,
    )

    class Meta:
        ordering = ["-changed_at"]

    def __str__(self) -> str:
        return (
            f"{self.identifier_type}: "
            f"{self.old_value} -> {self.new_value}"
        )


class PatientSourceAlias(models.Model):
    """Historical external patient key observed for one canonical Patient.

    When the source system unifies or reissues a patient's ``prontuario``,
    superseded keys are preserved here so lookups across reconciliation,
    search, and ingestion resolve to the canonical ``Patient`` without
    re-creating duplicate records.
    """

    patient = models.ForeignKey(
        Patient,
        on_delete=models.CASCADE,
        related_name="source_aliases",
    )
    source_system = models.CharField(max_length=100, default="tasy")
    alias_key = models.CharField(max_length=255)
    first_seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_system", "alias_key"],
                name="uq_patient_source_alias_key",
            ),
        ]
        ordering = ["-first_seen_at"]

    def __str__(self) -> str:
        return f"{self.source_system}:{self.alias_key} -> #{self.patient_id}"


class PatientMergeOperation(models.Model):
    """Append-only structural audit of one patient consolidation.

    Payloads carry only structural identifiers, moved PK lists, field-name
    diffs, and structural hashes required for atomic rollback — never patient
    names, record keys, CPFs, CNS, dates of birth, or clinical text.
    """

    class TriggerKind(models.TextChoices):
        AUTO_GOLD = "auto_gold", "Auto (Gold)"
        AUTO_SILVER = "auto_silver", "Auto (Silver)"
        MANUAL_CLI = "manual_cli", "Manual CLI"
        MANUAL_ADMIN = "manual_admin", "Manual Admin"

    operation_uuid = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
    )
    keep_patient_id = models.BigIntegerField(
        help_text="Surviving (canonical) Patient primary key.",
    )
    merged_patient_id = models.BigIntegerField(
        help_text="Superseded Patient primary key deleted after transfer.",
    )
    source_system = models.CharField(max_length=100, default="tasy")
    trigger_kind = models.CharField(
        max_length=32,
        choices=TriggerKind.choices,
        default=TriggerKind.MANUAL_CLI,
    )
    evidence_tier = models.CharField(max_length=32, blank=True, default="")
    before_state = models.JSONField(default=dict)
    relation_manifest = models.JSONField(default=dict)
    rolled_back_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["keep_patient_id"],
                name="ix_pat_merge_op_keep",
            ),
            models.Index(
                fields=["merged_patient_id"],
                name="ix_pat_merge_op_merged",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(keep_patient_id=F("merged_patient_id")),
                name="ck_pat_merge_op_distinct_patients",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"PatientMergeOperation {self.operation_uuid} "
            f"#{self.merged_patient_id} -> #{self.keep_patient_id}"
        )


RECORD_CHANGE_CASE_STATUSES = (
    "pending_confirmation",
    "auto_merged",
    "manual_review_required",
    "conflict",
    "dismissed",
)


class PatientRecordChangeCase(models.Model):
    """Two-stage tracking case for a suspected source record-key change."""

    class Status(models.TextChoices):
        PENDING_CONFIRMATION = "pending_confirmation", "Pending confirmation"
        AUTO_MERGED = "auto_merged", "Auto merged"
        MANUAL_REVIEW_REQUIRED = (
            "manual_review_required",
            "Manual review required",
        )
        CONFLICT = "conflict", "Conflict"
        DISMISSED = "dismissed", "Dismissed"

    class EvidenceTier(models.TextChoices):
        GOLD = "gold", "Gold"
        SILVER = "silver", "Silver"

    source_system = models.CharField(max_length=100, default="tasy")
    old_patient = models.ForeignKey(
        Patient,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="record_change_cases_as_old",
    )
    new_patient = models.ForeignKey(
        Patient,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="record_change_cases_as_new",
    )
    old_source_key = models.CharField(max_length=255)
    new_source_key = models.CharField(max_length=255)
    ward = models.CharField(max_length=100, blank=True, default="")
    bed = models.CharField(max_length=50, blank=True, default="")
    census_admission_date = models.DateField(null=True, blank=True)
    detected_run = models.ForeignKey(
        "ingestion.IngestionRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="detected_record_change_cases",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING_CONFIRMATION,
    )
    evidence_tier = models.CharField(
        max_length=32,
        choices=EvidenceTier.choices,
        blank=True,
        default="",
    )
    merge_operation = models.ForeignKey(
        PatientMergeOperation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="record_change_cases",
    )
    resolution_notes = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Structural resolution code only; never PHI/PII.",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_system", "old_source_key", "new_source_key"],
                condition=Q(resolved_at__isnull=True),
                name="uq_open_record_change_case",
            ),
            models.CheckConstraint(
                condition=Q(status__in=RECORD_CHANGE_CASE_STATUSES),
                name="ck_record_change_case_status",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"PatientRecordChangeCase #{self.pk} "
            f"[{self.status}] {self.old_source_key} -> {self.new_source_key}"
        )
