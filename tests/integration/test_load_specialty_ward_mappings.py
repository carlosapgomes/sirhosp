"""Integration tests for load_specialty_ward_mappings management command."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.bed_management.models import SpecialtyWardMapping


@pytest.mark.django_db
class TestLoadSpecialtyWardMappings:
    def test_bundled_fixture_loads_cleanly_and_is_idempotent(self) -> None:
        out1 = StringIO()
        call_command("load_specialty_ward_mappings", stdout=out1)
        count1 = SpecialtyWardMapping.objects.count()
        assert count1 > 0
        assert f"created={count1}" in out1.getvalue()

        # Simulate manual Admin adjustment
        sample = SpecialtyWardMapping.objects.get(
            specialty_code="NCI",
            accommodation="ENFERMARIA",
            target_group_key="ENF-4B",
        )
        sample.priority = 9
        sample.is_active = False
        sample.save(update_fields=["priority", "is_active", "updated_at"])

        out2 = StringIO()
        call_command("load_specialty_ward_mappings", stdout=out2)
        assert SpecialtyWardMapping.objects.count() == count1
        assert "created=0" in out2.getvalue()
        assert f"skipped_existing={count1}" in out2.getvalue()

        sample.refresh_from_db()
        assert sample.priority == 9
        assert sample.is_active is False

    def test_dry_run_makes_no_writes(self) -> None:
        out = StringIO()
        call_command("load_specialty_ward_mappings", dry_run=True, stdout=out)
        assert SpecialtyWardMapping.objects.count() == 0
        assert "[DRY-RUN]" in out.getvalue()

    def test_invalid_target_group_key_fails_without_partial_writes(
        self, tmp_path: Path
    ) -> None:
        bad_fixture = tmp_path / "bad_mappings.json"
        bad_fixture.write_text(
            json.dumps(
                {
                    "version": "1.0",
                    "mappings": [
                        {
                            "specialty_code": "NCI",
                            "accommodation": "ENFERMARIA",
                            "target_group_key": "ENF-4B",
                            "priority": 1,
                        },
                        {
                            "specialty_code": "NEU",
                            "accommodation": "ENFERMARIA",
                            "target_group_key": "SETOR-INEXISTENTE",
                            "priority": 1,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(CommandError, match="SETOR-INEXISTENTE"):
            call_command("load_specialty_ward_mappings", file=str(bad_fixture))

        assert SpecialtyWardMapping.objects.count() == 0
