"""Integration tests for SpecialtyWardMappingAdmin specialty names."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.bed_management.models import SpecialtyWardMapping
from apps.census.models import Specialty

User = get_user_model()


def _make_admin():
    return User.objects.create_user(
        username="admin_bed_mgmt_test",
        password="synthetic-password-123",
        is_staff=True,
        is_superuser=True,
    )


@pytest.mark.django_db
class TestSpecialtyWardMappingAdmin:
    def test_changelist_displays_and_searches_full_specialty_name(
        self, client
    ) -> None:
        Specialty.objects.get_or_create(
            code="NCI", defaults={"name": "NEUROCIRURGIA"}
        )
        SpecialtyWardMapping.objects.create(
            specialty_code="NCI",
            accommodation="ENFERMARIA",
            target_group_key="ENF-4B",
            priority=1,
        )
        SpecialtyWardMapping.objects.create(
            specialty_code="XYZ",
            accommodation="ENFERMARIA",
            target_group_key="ENF-1A",
            priority=1,
        )

        client.force_login(_make_admin())
        changelist_url = reverse("admin:bed_management_specialtywardmapping_changelist")
        resp = client.get(changelist_url)
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "NCI" in body
        assert "NEUROCIRURGIA" in body

        search_resp = client.get(changelist_url, {"q": "NEUROCIRURGIA"})
        assert search_resp.status_code == 200
        matched_codes = [
            obj.specialty_code for obj in search_resp.context["cl"].result_list
        ]
        assert matched_codes == ["NCI"]

    def test_add_and_change_forms_show_code_and_full_name_and_handle_unknown(
        self, client
    ) -> None:
        Specialty.objects.get_or_create(
            code="NCI", defaults={"name": "NEUROCIRURGIA"}
        )
        client.force_login(_make_admin())

        add_url = reverse("admin:bed_management_specialtywardmapping_add")
        add_get = client.get(add_url)
        assert add_get.status_code == 200
        assert "NCI — NEUROCIRURGIA" in add_get.content.decode()

        # Lowercase POST still normalizes and saves
        add_post = client.post(
            add_url,
            {
                "specialty_code": "nci",
                "accommodation": "enfermaria",
                "target_group_key": "enf-4b",
                "priority": "1",
                "is_active": "on",
            },
        )
        assert add_post.status_code == 302
        assert SpecialtyWardMapping.objects.filter(
            specialty_code="NCI",
            accommodation="ENFERMARIA",
            target_group_key="ENF-4B",
        ).exists()

        # Existing mapping whose code is absent from Specialty stays editable
        unknown = SpecialtyWardMapping.objects.create(
            specialty_code="ZZZ",
            accommodation="ENFERMARIA",
            target_group_key="ENF-1A",
            priority=1,
        )
        change_url = reverse(
            "admin:bed_management_specialtywardmapping_change",
            args=[unknown.pk],
        )
        change_get = client.get(change_url)
        assert change_get.status_code == 200
        change_body = change_get.content.decode()
        assert "ZZZ — (não cadastrada)" in change_body
        assert "NCI — NEUROCIRURGIA" in change_body

        change_post = client.post(
            change_url,
            {
                "specialty_code": "ZZZ",
                "accommodation": "ENFERMARIA",
                "target_group_key": "ENF-1A",
                "priority": "2",
                "is_active": "on",
            },
        )
        assert change_post.status_code == 302
        unknown.refresh_from_db()
        assert unknown.priority == 2
