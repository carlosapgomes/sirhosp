"""Patient admin configuration (Slice S6) and merge audit (RPSA-S4).

RPSA-S6 adds read-only exposure of the append-only reconciliation audit
(``ReconciliationEvent``) and the conservative stale-admission cases
(``StaleAdmissionCase``): no add, change or delete actions (design
decision 10 — audit is retained indefinitely and never mutated).
"""

from __future__ import annotations

from datetime import UTC, datetime

from django.contrib import admin, messages
from django.utils import timezone

from apps.census.models import CensusSnapshot
from apps.patients.models import (
    Admission,
    AdmissionMergeOperation,
    Patient,
    PatientMergeOperation,
    PatientRecordChangeCase,
    PatientSourceAlias,
    ReconciliationEvent,
    StaleAdmissionCase,
)
from apps.patients.reconciliation import (
    admission_has_date_only_closure,
    event_is_date_only_exit,
    event_undoes_date_only_exit,
)
from apps.patients.services import merge_patients


def _format_admin_exit(value: datetime | None, *, date_only: bool) -> str:
    """Render a staff-admin exit value at its true precision (D2).

    A date-only death closure shows the local date with a precision
    marker — the D 00:00 carrier hour is never displayed as source
    information. Complete datetime exits keep date and hour.
    """
    if value is None:
        return "-"
    local = timezone.localtime(value)
    if date_only:
        return local.strftime("%d/%m/%Y (data)")
    return local.strftime("%d/%m/%Y %H:%M")


@admin.register(Admission)
class AdmissionAdmin(admin.ModelAdmin):
    """Maintenance admin for admissions, including merged rows (RPSA-S4).

    The default manager hides merged rows from every clinical surface, so
    the admin queryset deliberately uses the unfiltered ``all_objects``
    access: authorized staff must be able to inspect the canonical row
    and the merged duplicate with its ``merged_into`` target side by
    side.
    """

    list_display = [
        "pk",
        "patient",
        "source_admission_key",
        "admission_date",
        "display_discharge_date",
        "ward",
        "bed",
        "merged_into",
    ]
    search_fields = [
        "patient__name",
        "patient__patient_source_key",
        "source_admission_key",
    ]
    list_filter = ["source_system"]

    def get_queryset(self, request):
        return Admission.all_objects.get_queryset().select_related(
            "patient", "merged_into"
        )

    @admin.display(
        description="Discharge date", ordering="discharge_date"
    )
    def display_discharge_date(self, obj: Admission) -> str:
        """Exit at its true precision: date-only closures hide the hour."""
        return _format_admin_exit(
            obj.discharge_date,
            date_only=admission_has_date_only_closure(obj),
        )


@admin.register(AdmissionMergeOperation)
class AdmissionMergeOperationAdmin(admin.ModelAdmin):
    """Read-only exposure of the append-only merge audit (RPSA-S4).

    Audit rows are retained indefinitely; the admin offers no add,
    change or delete actions (design decision 10).
    """

    list_display = [
        "operation_uuid",
        "canonical_admission_id",
        "merged_admission_id",
        "confirmed_local_date",
        "source_confirmed_at",
        "rolled_back_at",
        "created_at",
    ]
    search_fields = ["operation_uuid"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(ReconciliationEvent)
class ReconciliationEventAdmin(admin.ModelAdmin):
    """Read-only exposure of the append-only reconciliation audit (RPSA-S6).

    Audit rows are retained indefinitely; the admin offers no add,
    change or delete actions (design decision 10). Payloads carry
    structural state only — never patient identity or clinical text.
    """

    list_display = [
        "operation_uuid",
        "source_kind",
        "source_id",
        "admission",
        "status",
        "exit_type",
        "reason_code",
        "display_prior_discharge_date",
        "display_new_discharge_date",
        "created_at",
    ]
    list_filter = ["status", "exit_type", "source_kind"]
    search_fields = ["operation_uuid", "source_id"]

    @admin.display(
        description="Prior discharge date", ordering="prior_discharge_date"
    )
    def display_prior_discharge_date(
        self, obj: ReconciliationEvent
    ) -> str:
        """Undone carrier of a date-only rollback renders at date precision."""
        return _format_admin_exit(
            obj.prior_discharge_date,
            date_only=event_undoes_date_only_exit(obj),
        )

    @admin.display(
        description="New discharge date", ordering="new_discharge_date"
    )
    def display_new_discharge_date(self, obj: ReconciliationEvent) -> str:
        """Date-only closures render the new exit without the carrier hour."""
        return _format_admin_exit(
            obj.new_discharge_date,
            date_only=event_is_date_only_exit(obj),
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(StaleAdmissionCase)
class StaleAdmissionCaseAdmin(admin.ModelAdmin):
    """Read-only exposure of conservative stale-admission cases (RPSA-S6).

    Cases are operational audit state driven by the census observation
    module; the admin offers no add, change or delete actions. Identity
    columns (patient name/record) are authorized in the staff-only admin.
    """

    list_display = [
        "pk",
        "admission",
        "first_absence_at",
        "last_absence_at",
        "resolved_at",
        "resolution_reason",
        "last_enqueued_at",
        "last_enqueue_outcome",
    ]
    list_filter = ["resolution_reason", "last_enqueue_outcome"]
    search_fields = [
        "admission__patient__name",
        "admission__patient__patient_source_key",
    ]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(PatientSourceAlias)
class PatientSourceAliasAdmin(admin.ModelAdmin):
    list_display = ["source_system", "alias_key", "patient", "first_seen_at"]
    search_fields = [
        "alias_key",
        "patient__patient_source_key",
        "patient__name",
    ]
    list_filter = ["source_system"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(PatientMergeOperation)
class PatientMergeOperationAdmin(admin.ModelAdmin):
    """Read-only exposure of structural-only patient merge audits."""

    list_display = [
        "operation_uuid",
        "keep_patient_id",
        "merged_patient_id",
        "trigger_kind",
        "evidence_tier",
        "rolled_back_at",
        "created_at",
    ]
    list_filter = ["trigger_kind", "evidence_tier"]
    search_fields = ["operation_uuid", "keep_patient_id", "merged_patient_id"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(PatientRecordChangeCase)
class PatientRecordChangeCaseAdmin(admin.ModelAdmin):
    """Read-only exposure of two-stage record-change continuity cases."""

    list_display = [
        "pk",
        "old_source_key",
        "new_source_key",
        "status",
        "evidence_tier",
        "ward",
        "bed",
        "resolved_at",
        "created_at",
    ]
    list_filter = ["status", "evidence_tier", "source_system"]
    search_fields = ["old_source_key", "new_source_key"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


def _patient_keep_priority_key(
    patient: Patient,
    occupied_in_latest_census: set[str],
) -> tuple[int, int, datetime, int]:
    """Rank selected patients by active census and most-recent admission."""
    in_census = 1 if patient.patient_source_key in occupied_in_latest_census else 0
    open_adm = (
        Admission.objects.filter(patient=patient, discharge_date__isnull=True)
        .order_by("-admission_date", "-pk")
        .first()
    )
    latest_adm = open_adm or (
        Admission.objects.filter(patient=patient)
        .order_by("-admission_date", "-pk")
        .first()
    )
    has_open = 1 if open_adm is not None else 0
    latest_date = (
        latest_adm.admission_date
        if latest_adm is not None and latest_adm.admission_date is not None
        else datetime.min.replace(tzinfo=UTC)
    )
    latest_pk = latest_adm.pk if latest_adm is not None else 0
    return (in_census, has_open, latest_date, latest_pk)


@admin.register(Patient)
class PatientAdmin(admin.ModelAdmin):
    list_display = ["name", "patient_source_key", "date_of_birth", "gender"]
    search_fields = ["name", "patient_source_key", "source_aliases__alias_key"]
    ordering = ["name"]
    actions = ["merge_selected_patients"]

    @admin.action(
        description="Merge selected patients (keep active/most-recent admission)"
    )
    def merge_selected_patients(self, request, queryset):
        selected = list(queryset)
        if len(selected) < 2:
            self.message_user(
                request,
                "Select at least 2 patients to merge.",
                level=messages.WARNING,
            )
            return

        latest_captured = (
            CensusSnapshot.objects.order_by("-captured_at")
            .values_list("captured_at", flat=True)
            .first()
        )
        occupied_keys: set[str] = set()
        if latest_captured is not None:
            occupied_keys = set(
                CensusSnapshot.objects.filter(
                    captured_at=latest_captured,
                    bed_status="occupied",
                ).values_list("prontuario", flat=True)
            )

        ranked = sorted(
            selected,
            key=lambda p: _patient_keep_priority_key(p, occupied_keys),
            reverse=True,
        )
        top_score = _patient_keep_priority_key(ranked[0], occupied_keys)
        second_score = _patient_keep_priority_key(ranked[1], occupied_keys)
        if top_score == second_score:
            self.message_user(
                request,
                "Ambiguous selection: cannot determine surviving patient from "
                "active census or admissions. Use consolidate_patient_record_change "
                "--old-key ... --new-key ... instead.",
                level=messages.WARNING,
            )
            return

        keep = ranked[0]
        to_merge = ranked[1:]

        merged_count = 0
        for merge_patient in to_merge:
            try:
                merge_patients(
                    keep=keep,
                    merge=merge_patient,
                    trigger_kind=PatientMergeOperation.TriggerKind.MANUAL_ADMIN,
                )
                merged_count += 1
            except Exception as exc:
                self.message_user(
                    request,
                    f"Error merging {merge_patient}: {exc}",
                    level=messages.ERROR,
                )

        if merged_count:
            self.message_user(
                request,
                f"Merged {merged_count} patient(s) into {keep} (ID={keep.pk}).",
                level=messages.SUCCESS,
            )
