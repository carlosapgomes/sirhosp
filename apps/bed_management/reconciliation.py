"""Atomic reconciliation for extracted internal transfer requests."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from apps.bed_management.models import (
    TransferRequest,
    TransferRequestRevision,
    TransferRequestRevisionAction,
    TransferRequestStatus,
)
from apps.bed_management.transfer_parser import (
    BAHIA_TZ,
    ParsedTransferRequest,
    parse_transfer_requests_xlsx,
)
from apps.census.models import CapacityCatalogVersion, CapacitySectorMembership


@dataclass(frozen=True)
class ReconciliationSummary:
    """Aggregate-only reconciliation outcome (zero PHI)."""

    total_seen: int
    created: int
    updated: int
    reopened: int
    preserved: int
    closed_in_source: int


def _fold_upper(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.split()).upper()


def _load_origin_group_lookup(reference_dt: datetime) -> dict[str, str]:
    """Build normalized sector name/code -> stable_key lookup from the latest catalog."""
    local_date = timezone.localtime(reference_dt, BAHIA_TZ).date()
    catalog_id = (
        CapacityCatalogVersion.objects.filter(effective_from__lte=local_date)
        .order_by("-effective_from", "-pk")
        .values_list("pk", flat=True)
        .first()
    )
    if catalog_id is None:
        catalog_id = (
            CapacityCatalogVersion.objects.order_by("-effective_from", "-pk")
            .values_list("pk", flat=True)
            .first()
        )
    if catalog_id is None:
        return {}

    lookup: dict[str, str] = {}
    memberships = (
        CapacitySectorMembership.objects.filter(catalog_id=catalog_id)
        .select_related("group")
        .order_by("source_code", "pk")
    )
    for membership in memberships:
        stable_key = membership.group.stable_key
        for candidate in (
            membership.configured_source_name,
            membership.source_display_name or "",
            membership.group.display_name,
            membership.source_code,
        ):
            norm = _fold_upper(candidate)
            if norm:
                lookup.setdefault(norm, stable_key)
    return lookup


def _resolve_origin_group_key(origin_unit_name: str, lookup: dict[str, str]) -> str:
    norm = _fold_upper(origin_unit_name)
    if not norm:
        return ""
    if norm in lookup:
        return lookup[norm]
    if " - " in norm:
        suffix = norm.split(" - ", 1)[1].strip()
        if suffix in lookup:
            return lookup[suffix]
    return ""


def _apply_mutable_source_fields(
    req: TransferRequest,
    item: ParsedTransferRequest,
    *,
    origin_group_key: str,
    now: datetime,
) -> None:
    req.source_status = item.source_status
    req.has_infection = item.has_infection
    req.professor = item.professor
    req.origin_unit_name = item.origin_unit_name
    req.origin_group_key = origin_group_key
    req.current_bed = item.current_bed
    req.granted_bed = item.granted_bed
    req.patient_name = item.patient_name
    req.patient_sex = item.patient_sex
    req.last_seen_at = now
    req.missing_since_at = None


def reconcile_transfer_requests(
    parsed_requests: Sequence[ParsedTransferRequest],
    *,
    now: datetime | None = None,
    full_extraction_validated: bool = False,
) -> ReconciliationSummary:
    """Reconcile parsed pending transfer requests atomically against PostgreSQL."""
    reconcile_at = now or timezone.now()
    origin_lookup = _load_origin_group_lookup(reconcile_at)

    deduped_by_key: dict[str, ParsedTransferRequest] = {}
    for item in parsed_requests:
        deduped_by_key[item.natural_key] = item
    seen_keys = list(deduped_by_key.keys())

    created_count = 0
    updated_count = 0
    reopened_count = 0
    preserved_count = 0
    closed_count = 0
    revisions_to_create: list[TransferRequestRevision] = []

    with transaction.atomic():
        existing_by_key = {
            req.natural_key: req
            for req in TransferRequest.objects.select_for_update().filter(
                natural_key__in=seen_keys
            )
        }

        for natural_key, item in deduped_by_key.items():
            origin_group_key = _resolve_origin_group_key(
                item.origin_unit_name, origin_lookup
            )
            existing = existing_by_key.get(natural_key)

            if existing is None:
                created_req = TransferRequest.objects.create(
                    natural_key=item.natural_key,
                    source_status=item.source_status,
                    requested_at=item.requested_at,
                    accommodation=item.accommodation,
                    has_infection=item.has_infection,
                    specialty_code=item.specialty_code,
                    professor=item.professor,
                    origin_unit_name=item.origin_unit_name,
                    origin_group_key=origin_group_key,
                    current_bed=item.current_bed,
                    granted_bed=item.granted_bed,
                    patient_record=item.patient_record,
                    patient_name=item.patient_name,
                    patient_sex=item.patient_sex,
                    local_status=TransferRequestStatus.PENDING,
                    first_seen_at=reconcile_at,
                    last_seen_at=reconcile_at,
                    missing_since_at=None,
                )
                revisions_to_create.append(
                    TransferRequestRevision(
                        transfer_request=created_req,
                        action=TransferRequestRevisionAction.CREATED,
                        previous_status="",
                        new_status=TransferRequestStatus.PENDING,
                        observation="",
                        actor=None,
                    )
                )
                created_count += 1
                continue

            if existing.local_status in (
                TransferRequestStatus.ATTENDED,
                TransferRequestStatus.CANCELLED,
            ):
                existing.last_seen_at = reconcile_at
                existing.save(update_fields=["last_seen_at"])
                preserved_count += 1
                continue

            if existing.local_status == TransferRequestStatus.CLOSED_IN_SOURCE:
                _apply_mutable_source_fields(
                    existing,
                    item,
                    origin_group_key=origin_group_key,
                    now=reconcile_at,
                )
                existing.local_status = TransferRequestStatus.PENDING
                existing.save()
                revisions_to_create.append(
                    TransferRequestRevision(
                        transfer_request=existing,
                        action=TransferRequestRevisionAction.REOPENED,
                        previous_status=TransferRequestStatus.CLOSED_IN_SOURCE,
                        new_status=TransferRequestStatus.PENDING,
                        observation=existing.observation,
                        actor=None,
                    )
                )
                reopened_count += 1
                continue

            _apply_mutable_source_fields(
                existing,
                item,
                origin_group_key=origin_group_key,
                now=reconcile_at,
            )
            existing.save()
            updated_count += 1

        if full_extraction_validated:
            absent_pending = (
                TransferRequest.objects.select_for_update()
                .filter(local_status=TransferRequestStatus.PENDING)
                .exclude(natural_key__in=seen_keys)
            )
            for absent_req in absent_pending:
                absent_req.local_status = TransferRequestStatus.CLOSED_IN_SOURCE
                absent_req.missing_since_at = reconcile_at
                absent_req.save(
                    update_fields=["local_status", "missing_since_at", "updated_at"]
                )
                revisions_to_create.append(
                    TransferRequestRevision(
                        transfer_request=absent_req,
                        action=TransferRequestRevisionAction.REFRESHED_CLOSED_IN_SOURCE,
                        previous_status=TransferRequestStatus.PENDING,
                        new_status=TransferRequestStatus.CLOSED_IN_SOURCE,
                        observation=absent_req.observation,
                        actor=None,
                    )
                )
                closed_count += 1

        if revisions_to_create:
            TransferRequestRevision.objects.bulk_create(revisions_to_create)

    return ReconciliationSummary(
        total_seen=len(deduped_by_key),
        created=created_count,
        updated=updated_count,
        reopened=reopened_count,
        preserved=preserved_count,
        closed_in_source=closed_count,
    )


def reconcile_from_xlsx(
    xlsx_path: Path,
    *,
    expected_total: int,
    now: datetime | None = None,
) -> ReconciliationSummary:
    """Validate an exported XLSX against paginator total and reconcile atomically."""
    parsed = parse_transfer_requests_xlsx(xlsx_path, expected_total=expected_total)
    return reconcile_transfer_requests(
        parsed,
        now=now,
        full_extraction_validated=True,
    )
