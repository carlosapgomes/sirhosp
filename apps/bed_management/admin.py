"""Django Admin registration for Gestão de Leitos models."""

from __future__ import annotations

from django.contrib import admin

from apps.bed_management.models import (
    SpecialtyWardMapping,
    TransferRequest,
    TransferRequestRevision,
)


@admin.register(SpecialtyWardMapping)
class SpecialtyWardMappingAdmin(admin.ModelAdmin):
    list_display = [
        "specialty_code",
        "accommodation",
        "target_group_key",
        "priority",
        "is_active",
    ]
    list_filter = ["is_active", "accommodation", "target_group_key"]
    search_fields = ["specialty_code", "target_group_key"]
    ordering = ["specialty_code", "accommodation", "priority", "target_group_key"]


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
