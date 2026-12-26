"""Idempotent loader for initial SpecialtyWardMapping entries."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.bed_management.models import SpecialtyWardMapping

DEFAULT_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "initial_specialty_ward_mappings.json"
)
CATALOG_PATH = (
    Path(settings.BASE_DIR)
    / "apps"
    / "census"
    / "data"
    / "sector_capacity_catalog_v6.json"
)


def _norm_upper(value: Any) -> str:
    return " ".join(str(value or "").split()).upper()


def _load_valid_group_keys() -> set[str]:
    if not CATALOG_PATH.exists():
        raise CommandError(f"Official capacity catalog not found: {CATALOG_PATH}")
    data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    groups = data.get("groups")
    if not isinstance(groups, list):
        raise CommandError("Invalid official capacity catalog format.")
    return {_norm_upper(item.get("stable_key")) for item in groups if item.get("stable_key")}


def _load_and_validate_fixture(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise CommandError(f"Fixture file not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandError(f"Could not read JSON fixture: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("mappings"), list):
        raise CommandError("Fixture must be a JSON object with a 'mappings' list.")

    valid_group_keys = _load_valid_group_keys()
    normalized: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for idx, entry in enumerate(payload["mappings"], start=1):
        if not isinstance(entry, dict):
            raise CommandError(f"Mapping entry #{idx} must be a JSON object.")

        specialty_code = _norm_upper(entry.get("specialty_code"))
        accommodation = _norm_upper(entry.get("accommodation"))
        target_group_key = _norm_upper(entry.get("target_group_key"))
        priority = entry.get("priority", 1)

        if not specialty_code or not target_group_key:
            raise CommandError(
                f"Mapping entry #{idx} requires non-empty specialty_code and target_group_key."
            )
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 1:
            raise CommandError(f"Mapping entry #{idx} priority must be an integer >= 1.")
        if target_group_key not in valid_group_keys:
            raise CommandError(
                f"Mapping entry #{idx} references unknown target_group_key: {target_group_key}"
            )

        key = (specialty_code, accommodation, target_group_key)
        if key in seen_keys:
            raise CommandError(f"Duplicate mapping entry in fixture: {key}")
        seen_keys.add(key)

        normalized.append(
            {
                "specialty_code": specialty_code,
                "accommodation": accommodation,
                "target_group_key": target_group_key,
                "priority": priority,
            }
        )

    return normalized


class Command(BaseCommand):
    help = "Load initial SpecialtyWardMapping entries idempotently from a JSON fixture."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--file",
            type=str,
            default=str(DEFAULT_FIXTURE_PATH),
            help="Path to the JSON fixture file.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate fixture and report counts without modifying the database.",
        )
        parser.add_argument(
            "--update-existing",
            action="store_true",
            help="Update priority on existing mappings (default preserves Admin edits).",
        )

    def handle(self, *args, **options) -> None:
        fixture_path = Path(options["file"])
        dry_run: bool = bool(options["dry_run"])
        update_existing: bool = bool(options["update_existing"])

        entries = _load_and_validate_fixture(fixture_path)

        created = 0
        updated = 0
        skipped_existing = 0

        existing_map = {
            (m.specialty_code, m.accommodation, m.target_group_key): m
            for m in SpecialtyWardMapping.objects.all()
        }

        if dry_run:
            for item in entries:
                key = (
                    item["specialty_code"],
                    item["accommodation"],
                    item["target_group_key"],
                )
                existing = existing_map.get(key)
                if existing is None:
                    created += 1
                elif update_existing and existing.priority != item["priority"]:
                    updated += 1
                else:
                    skipped_existing += 1
        else:
            with transaction.atomic():
                for item in entries:
                    key = (
                        item["specialty_code"],
                        item["accommodation"],
                        item["target_group_key"],
                    )
                    existing = existing_map.get(key)
                    if existing is None:
                        SpecialtyWardMapping.objects.create(
                            specialty_code=item["specialty_code"],
                            accommodation=item["accommodation"],
                            target_group_key=item["target_group_key"],
                            priority=item["priority"],
                            is_active=True,
                        )
                        created += 1
                    elif update_existing and existing.priority != item["priority"]:
                        existing.priority = item["priority"]
                        existing.save(update_fields=["priority", "updated_at"])
                        updated += 1
                    else:
                        skipped_existing += 1

        prefix = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(
            f"{prefix}SpecialtyWardMapping load complete: "
            f"created={created} updated={updated} "
            f"skipped_existing={skipped_existing} total={len(entries)}"
        )
