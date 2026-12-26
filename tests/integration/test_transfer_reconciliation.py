"""Integration tests for transfer request persistence and reconciliation (S2 R1, R3).

All fixtures use exclusively synthetic data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from openpyxl import Workbook

from apps.bed_management.models import (
    GROUP_NAME,
    SpecialtyWardMapping,
    TransferRequest,
    TransferRequestRevision,
    TransferRequestRevisionAction,
    TransferRequestStatus,
)
from apps.bed_management.reconciliation import (
    reconcile_from_xlsx,
    reconcile_transfer_requests,
)
from apps.bed_management.transfer_parser import (
    EXPECTED_TRANSFER_HEADERS,
    ParsedTransferRequest,
    TransferParserError,
    compute_transfer_natural_key,
)
from apps.census.models import (
    CalculationPolicy,
    CapacityCatalogVersion,
    CapacityGroupDefinition,
    CapacitySectorMembership,
)

pytestmark = pytest.mark.django_db

BAHIA_TZ = ZoneInfo("America/Bahia")


def _make_parsed_request(
    *,
    patient_record: str = "99001123",
    patient_name: str = "PACIENTE SINTETICO ALFA",
    patient_sex: str = "F",
    requested_at: datetime | None = None,
    specialty_code: str = "NEU",
    accommodation: str = "ENFERMARIA",
    origin_unit_name: str = "0 T - SALA AMARELA ADULTO HGRS",
    source_status: str = "Pendente",
    has_infection: bool = False,
    professor: str = "DR SINTETICO UM",
    current_bed: str = "SA01A",
    granted_bed: str = "",
) -> ParsedTransferRequest:
    req_dt = requested_at or datetime(2026, 12, 25, 10, 0, tzinfo=BAHIA_TZ)
    return ParsedTransferRequest(
        natural_key=compute_transfer_natural_key(
            patient_record=patient_record,
            requested_at=req_dt,
            specialty_code=specialty_code,
            accommodation=accommodation,
            origin_unit_name=origin_unit_name,
        ),
        source_status=source_status,
        requested_at=req_dt,
        accommodation=accommodation,
        has_infection=has_infection,
        specialty_code=specialty_code,
        professor=professor,
        origin_unit_name=origin_unit_name,
        current_bed=current_bed,
        granted_bed=granted_bed,
        patient_record=patient_record,
        patient_name=patient_name,
        patient_sex=patient_sex,
    )


def _write_xlsx(path: Path, rows: list[list[object]], headers=EXPECTED_TRANSFER_HEADERS) -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "resultList1"
    ws.append(list(headers))
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()
    return path


class TestBedManagementModelsAndGroup:
    """R1: models, constraints, Admin registration, and Gestão de Leitos group."""

    def test_gestao_de_leitos_group_bootstrapped_by_migration(self) -> None:
        assert Group.objects.filter(name=GROUP_NAME).exists()

    def test_admin_registers_all_bed_management_models(self) -> None:
        assert SpecialtyWardMapping in admin.site._registry
        assert TransferRequest in admin.site._registry
        assert TransferRequestRevision in admin.site._registry

    def test_specialty_ward_mapping_unique_constraint(self) -> None:
        SpecialtyWardMapping.objects.create(
            specialty_code="NEU",
            accommodation="ENFERMARIA",
            target_group_key="ENF-2B-NEURO",
            priority=1,
        )
        with pytest.raises(IntegrityError):
            SpecialtyWardMapping.objects.create(
                specialty_code="NEU",
                accommodation="ENFERMARIA",
                target_group_key="ENF-2B-NEURO",
                priority=2,
            )

    def test_revision_is_append_only_on_update(self) -> None:
        now = datetime(2026, 12, 25, 11, 0, tzinfo=BAHIA_TZ)
        req = TransferRequest.objects.create(
            natural_key="b" * 64,
            source_status="Pendente",
            requested_at=now,
            specialty_code="NEU",
            patient_record="99000001",
            patient_name="PACIENTE SINTETICO",
            first_seen_at=now,
            last_seen_at=now,
        )
        rev = TransferRequestRevision.objects.create(
            transfer_request=req,
            action=TransferRequestRevisionAction.CREATED,
            previous_status="",
            new_status=TransferRequestStatus.PENDING,
            observation="",
            actor=None,
        )
        rev.observation = "tentativa alteracao"
        with pytest.raises(ValidationError):
            rev.save()


class TestTransferReconciliation:
    """R3: atomic reconciliation rules, preservation, closures, and rollback."""

    def test_creates_pending_and_updates_seen_pending(self) -> None:
        t1 = datetime(2026, 12, 25, 12, 0, tzinfo=BAHIA_TZ)
        item = _make_parsed_request(current_bed="SA01A", has_infection=False)

        summary1 = reconcile_transfer_requests([item], now=t1)
        assert summary1.created == 1
        assert summary1.total_seen == 1

        req = TransferRequest.objects.get(natural_key=item.natural_key)
        assert req.local_status == TransferRequestStatus.PENDING
        assert req.first_seen_at == t1
        assert req.last_seen_at == t1
        assert req.missing_since_at is None
        assert req.revisions.count() == 1
        rev = req.revisions.get()
        assert rev.action == TransferRequestRevisionAction.CREATED
        assert rev.actor is None
        assert rev.new_status == TransferRequestStatus.PENDING

        # Simulate stale missing_since_at then re-seen with updated metadata
        TransferRequest.objects.filter(pk=req.pk).update(missing_since_at=t1)
        t2 = t1 + timedelta(minutes=30)
        updated_item = _make_parsed_request(
            current_bed="SA02B",
            granted_bed="ENF4B-01",
            has_infection=True,
            professor="DR SINTETICO DOIS",
        )
        summary2 = reconcile_transfer_requests([updated_item], now=t2)
        assert summary2.updated == 1
        assert summary2.created == 0

        req.refresh_from_db()
        assert req.current_bed == "SA02B"
        assert req.granted_bed == "ENF4B-01"
        assert req.has_infection is True
        assert req.professor == "DR SINTETICO DOIS"
        assert req.last_seen_at == t2
        assert req.missing_since_at is None
        assert req.revisions.count() == 1

    def test_preserves_attended_and_cancelled_and_closes_absent_pending(self) -> None:
        t1 = datetime(2026, 12, 25, 12, 0, tzinfo=BAHIA_TZ)
        user = User.objects.create_user(username="gestor_test", password="synthetic-password")

        req_attended = _make_parsed_request(patient_record="99000011")
        req_cancelled = _make_parsed_request(patient_record="99000022")
        req_pending_stay = _make_parsed_request(patient_record="99000033")
        req_pending_leave = _make_parsed_request(patient_record="99000044")

        reconcile_transfer_requests(
            [req_attended, req_cancelled, req_pending_stay, req_pending_leave],
            now=t1,
        )

        TransferRequest.objects.filter(natural_key=req_attended.natural_key).update(
            local_status=TransferRequestStatus.ATTENDED,
            observation="Leito 4B-05",
            updated_by=user,
        )
        TransferRequest.objects.filter(natural_key=req_cancelled.natural_key).update(
            local_status=TransferRequestStatus.CANCELLED,
            observation="Alta antes da transferência",
            updated_by=user,
        )

        t2 = t1 + timedelta(minutes=30)
        summary = reconcile_transfer_requests(
            [
                _make_parsed_request(patient_record="99000011", current_bed="OUTRO"),
                _make_parsed_request(patient_record="99000022", current_bed="OUTRO"),
                req_pending_stay,
            ],
            now=t2,
            full_extraction_validated=True,
        )
        assert summary.preserved == 2
        assert summary.updated == 1
        assert summary.closed_in_source == 1

        attended_db = TransferRequest.objects.get(natural_key=req_attended.natural_key)
        assert attended_db.local_status == TransferRequestStatus.ATTENDED
        assert attended_db.observation == "Leito 4B-05"
        assert attended_db.last_seen_at == t2
        assert attended_db.current_bed == "SA01A"

        cancelled_db = TransferRequest.objects.get(natural_key=req_cancelled.natural_key)
        assert cancelled_db.local_status == TransferRequestStatus.CANCELLED
        assert cancelled_db.observation == "Alta antes da transferência"
        assert cancelled_db.last_seen_at == t2

        closed_db = TransferRequest.objects.get(natural_key=req_pending_leave.natural_key)
        assert closed_db.local_status == TransferRequestStatus.CLOSED_IN_SOURCE
        assert closed_db.missing_since_at == t2
        close_rev = closed_db.revisions.order_by("-created_at", "-pk").first()
        assert close_rev is not None
        assert close_rev.action == TransferRequestRevisionAction.REFRESHED_CLOSED_IN_SOURCE
        assert close_rev.previous_status == TransferRequestStatus.PENDING
        assert close_rev.new_status == TransferRequestStatus.CLOSED_IN_SOURCE
        assert close_rev.actor is None

        # Reappearing closed_in_source reopens to pending with system revision
        t3 = t2 + timedelta(minutes=30)
        summary_reopen = reconcile_transfer_requests([req_pending_leave], now=t3)
        assert summary_reopen.reopened == 1
        closed_db.refresh_from_db()
        assert closed_db.local_status == TransferRequestStatus.PENDING
        assert closed_db.missing_since_at is None
        reopen_rev = closed_db.revisions.order_by("-created_at", "-pk").first()
        assert reopen_rev is not None
        assert reopen_rev.action == TransferRequestRevisionAction.REOPENED
        assert reopen_rev.actor is None

    def test_invalid_xlsx_never_closes_pending_requests(self, tmp_path: Path) -> None:
        t1 = datetime(2026, 12, 25, 12, 0, tzinfo=BAHIA_TZ)
        existing = _make_parsed_request(patient_record="99000055")
        reconcile_transfer_requests([existing], now=t1)

        bad_xlsx = _write_xlsx(
            tmp_path / "incomplete.xlsx",
            rows=[
                [
                    "Pendente",
                    "25/12/2026 12:00",
                    "Enfermaria",
                    "Não",
                    "NEU",
                    "DR SINTETICO",
                    "0 T - SALA AMARELA ADULTO HGRS",
                    "SA01A",
                    "",
                    "99000099- PACIENTE NOVO",
                    "M",
                ]
            ],
        )

        # expected_total=2 mismatches 1 row -> must reject without closing or inserting
        with pytest.raises(TransferParserError):
            reconcile_from_xlsx(bad_xlsx, expected_total=2, now=t1 + timedelta(minutes=30))

        existing_db = TransferRequest.objects.get(natural_key=existing.natural_key)
        assert existing_db.local_status == TransferRequestStatus.PENDING
        assert TransferRequest.objects.count() == 1

    def test_reconciliation_rolls_back_atomically_on_db_error(self) -> None:
        t1 = datetime(2026, 12, 25, 12, 0, tzinfo=BAHIA_TZ)
        existing = _make_parsed_request(patient_record="99000066")
        reconcile_transfer_requests([existing], now=t1)

        new_item = _make_parsed_request(patient_record="99000077")
        with (
            patch(
                "apps.bed_management.reconciliation.TransferRequestRevision.objects.bulk_create",
                side_effect=RuntimeError("simulated DB failure"),
            ),
            pytest.raises(RuntimeError, match="simulated DB failure"),
        ):
            reconcile_transfer_requests([new_item], now=t1 + timedelta(minutes=30))

        # Both the new creation and closure of existing must be rolled back
        assert TransferRequest.objects.count() == 1
        existing_db = TransferRequest.objects.get(natural_key=existing.natural_key)
        assert existing_db.local_status == TransferRequestStatus.PENDING

    def test_resolves_origin_group_key_from_catalog(self) -> None:
        t1 = datetime(2026, 12, 25, 12, 0, tzinfo=BAHIA_TZ)
        catalog = CapacityCatalogVersion.objects.create(
            effective_from=t1.date(),
            source_reference="synthetic",
            source_sha256="c" * 64,
            schema_version="3.0",
        )
        group = CapacityGroupDefinition.objects.create(
            catalog=catalog,
            stable_key="EM-PED-AMAR",
            display_name="Sala Amarela Pediátrica",
            official_capacity=15,
            calculation_policy=CalculationPolicy.STANDARD,
        )
        CapacitySectorMembership.objects.create(
            catalog=catalog,
            group=group,
            source_code="738",
            configured_source_name="0 T - SALA AMARELA PED HGRS",
            source_display_name="Sala Amarela Pediátrica",
        )

        item = _make_parsed_request(
            patient_record="99000088",
            origin_unit_name="0 T - SALA AMARELA PED HGRS",
        )
        reconcile_transfer_requests([item], now=t1)

        saved = TransferRequest.objects.get(natural_key=item.natural_key)
        assert saved.origin_group_key == "EM-PED-AMAR"

    def test_default_full_extraction_validated_is_fail_closed(self) -> None:
        t1 = datetime(2026, 12, 25, 12, 0, tzinfo=BAHIA_TZ)
        existing = _make_parsed_request(patient_record="99000123")
        reconcile_transfer_requests([existing], now=t1)

        summary = reconcile_transfer_requests([], now=t1 + timedelta(minutes=30))
        assert summary.closed_in_source == 0
        existing_db = TransferRequest.objects.get(natural_key=existing.natural_key)
        assert existing_db.local_status == TransferRequestStatus.PENDING
