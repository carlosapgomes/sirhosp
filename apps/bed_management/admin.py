"""Django Admin registration for Gestão de Leitos models."""

from __future__ import annotations

from django import forms
from django.contrib import admin
from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.http import HttpRequest

from apps.bed_management.models import (
    SpecialtyWardMapping,
    TransferRequest,
    TransferRequestRevision,
)
from apps.census.models import Specialty


class SpecialtyChoiceField(forms.ChoiceField):
    """ChoiceField that normalizes specialty codes to stripped uppercase."""

    def to_python(self, value: object) -> str:
        raw = super().to_python(value)
        return " ".join((raw or "").split()).upper()


class SpecialtyWardMappingAdminForm(forms.ModelForm):
    """Admin form displaying full specialty names alongside their codes."""

    specialty_code = SpecialtyChoiceField(
        label="Especialidade (código)",
        help_text="Código e nome completo da especialidade no catálogo oficial.",
    )

    class Meta:
        model = SpecialtyWardMapping
        fields = [
            "specialty_code",
            "accommodation",
            "target_group_key",
            "priority",
            "is_active",
        ]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        choices: list[tuple[str, str]] = [("", "---------")]
        known_codes: set[str] = set()
        for code, name in Specialty.objects.order_by("code").values_list(
            "code", "name"
        ):
            norm_code = " ".join((code or "").split()).upper()
            known_codes.add(norm_code)
            choices.append((norm_code, f"{norm_code} — {name}"))

        current_code = (
            " ".join((self.instance.specialty_code or "").split()).upper()
            if self.instance and self.instance.pk
            else ""
        )
        if current_code and current_code not in known_codes:
            choices.append((current_code, f"{current_code} — (não cadastrada)"))

        field = self.fields["specialty_code"]
        assert isinstance(field, forms.ChoiceField)
        field.choices = choices


@admin.register(SpecialtyWardMapping)
class SpecialtyWardMappingAdmin(admin.ModelAdmin):
    form = SpecialtyWardMappingAdminForm
    list_display = [
        "specialty_code",
        "specialty_name",
        "accommodation",
        "target_group_key",
        "priority",
        "is_active",
    ]
    list_filter = ["is_active", "accommodation", "target_group_key"]
    search_fields = ["specialty_code", "target_group_key"]
    ordering = ["specialty_code", "accommodation", "priority", "target_group_key"]

    def get_queryset(self, request: HttpRequest) -> QuerySet[SpecialtyWardMapping]:
        qs = super().get_queryset(request)
        name_subquery = Specialty.objects.filter(
            code=OuterRef("specialty_code")
        ).values("name")[:1]
        return qs.annotate(specialty_full_name=Subquery(name_subquery))

    @admin.display(description="Especialidade", ordering="specialty_full_name")
    def specialty_name(self, obj: SpecialtyWardMapping) -> str:
        annotated = getattr(obj, "specialty_full_name", None)
        if annotated:
            return str(annotated)
        return (
            Specialty.objects.filter(code=obj.specialty_code)
            .values_list("name", flat=True)
            .first()
            or "—"
        )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[SpecialtyWardMapping],
        search_term: str,
    ) -> tuple[QuerySet[SpecialtyWardMapping], bool]:
        results, use_distinct = super().get_search_results(
            request, queryset, search_term
        )
        term = (search_term or "").strip()
        if term:
            matching_codes = list(
                Specialty.objects.filter(name__icontains=term).values_list(
                    "code", flat=True
                )
            )
            if matching_codes:
                results = results | queryset.filter(
                    Q(specialty_code__in=matching_codes)
                )
        return results, use_distinct


@admin.register(TransferRequest)
class TransferRequestAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "requested_at",
        "specialty_code",
        "accommodation",
        "origin_unit_name",
        "origin_group_key",
        "local_status",
        "last_seen_at",
    ]
    list_filter = ["local_status", "accommodation", "specialty_code", "has_infection"]
    search_fields = [
        "patient_record",
        "patient_name",
        "origin_unit_name",
        "specialty_code",
    ]
    readonly_fields = [
        "natural_key",
        "first_seen_at",
        "last_seen_at",
        "updated_at",
    ]


@admin.register(TransferRequestRevision)
class TransferRequestRevisionAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "transfer_request",
        "action",
        "previous_status",
        "new_status",
        "actor",
        "created_at",
    ]
    list_filter = ["action", "new_status"]
    readonly_fields = [
        "transfer_request",
        "action",
        "previous_status",
        "new_status",
        "observation",
        "actor",
        "created_at",
    ]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
