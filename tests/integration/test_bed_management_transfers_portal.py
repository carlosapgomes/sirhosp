"""Integration tests for Gestão de Leitos / Solicitações de Transferência Interna (S3).

All fixtures use exclusively synthetic data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.bed_management.models import (
    GROUP_NAME,
    SpecialtyWardMapping,
    TransferRequest,
    TransferRequestRevision,
    TransferRequestRevisionAction,
    TransferRequestStatus,
)
from apps.bed_management.policy import can_write_bed_management, require_can_write
from apps.bed_management.sectors import MODE_ADULTO, MODE_MATERNO_INFANTIL
from apps.census.models import Specialty

pytestmark = pytest.mark.django_db

BAHIA_TZ = ZoneInfo("America/Bahia")


def _make_user(
    username: str,
    *,
    in_group: bool = False,
    is_staff: bool = False,
    is_superuser: bool = False,
) -> User:
    user = User.objects.create_user(
        username=username,
        password="synthetic-password-123",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )
    if in_group:
        group, _ = Group.objects.get_or_create(name=GROUP_NAME)
        user.groups.add(group)
    return user


def _make_transfer_request(
    *,
    natural_key: str,
    patient_record: str = "99000100",
    patient_name: str = "PACIENTE SINTETICO UM",
    patient_sex: str = "F",
    specialty_code: str = "NEU",
    accommodation: str = "ENFERMARIA",
    origin_unit_name: str = "0 T - SALA AMARELA ADULTO",
    origin_group_key: str = "ENF-4B",
    current_bed: str = "SA01A",
    granted_bed: str = "",
    professor: str = "DR SINTETICO",
    has_infection: bool = False,
    requested_at: datetime | None = None,
    local_status: str = TransferRequestStatus.PENDING,
    observation: str = "",
) -> TransferRequest:
    req_dt = requested_at or datetime(2026, 12, 24, 10, 30, tzinfo=BAHIA_TZ)
    now = timezone.now()
    return TransferRequest.objects.create(
        natural_key=natural_key,
        source_status="Pendente",
        requested_at=req_dt,
        accommodation=accommodation,
        has_infection=has_infection,
        specialty_code=specialty_code,
        professor=professor,
        origin_unit_name=origin_unit_name,
        origin_group_key=origin_group_key,
        current_bed=current_bed,
        granted_bed=granted_bed,
        patient_record=patient_record,
        patient_name=patient_name,
        patient_sex=patient_sex,
        local_status=local_status,
        observation=observation,
        first_seen_at=now,
        last_seen_at=now,
        missing_since_at=(
            now if local_status == TransferRequestStatus.CLOSED_IN_SOURCE else None
        ),
    )


def test_policy_requires_effective_group_membership_without_superuser_bypass() -> None:
    non_member = _make_user("reader_user")
    superuser_non_member = _make_user(
        "super_outsider", is_staff=True, is_superuser=True
    )
    member = _make_user("leitos_member", in_group=True)

    assert can_write_bed_management(non_member) is False
    assert can_write_bed_management(superuser_non_member) is False
    assert can_write_bed_management(member) is True

    with pytest.raises(PermissionDenied):
        require_can_write(superuser_non_member)
    require_can_write(member)


def test_access_control_anonymous_302_non_member_403_superuser_403_member_200(
    client,
) -> None:
    req = _make_transfer_request(
        natural_key="k-acl-1",
        origin_group_key="CO",
    )
    index_url = reverse("bed_management:index")
    attend_url = reverse("bed_management:transfer_attend", args=[req.pk])
    cancel_url = reverse("bed_management:transfer_cancel", args=[req.pk])
    obs_url = reverse("bed_management:transfer_observation", args=[req.pk])
    reopen_url = reverse("bed_management:transfer_reopen", args=[req.pk])
    history_url = reverse("bed_management:transfer_history", args=[req.pk])

    # Anonymous requests redirect to login (302)
    assert client.get(f"{index_url}?tab=solicitacoes").status_code == 302
    assert client.get(history_url).status_code == 302
    for mut_url in (attend_url, cancel_url, obs_url, reopen_url):
        resp = client.post(mut_url, {"observation": "teste"})
        assert resp.status_code == 302
        assert "/login/" in resp["Location"]

    # Authenticated non-member has read access (200) without action forms, and 403 on mutations
    reader = _make_user("reader_only")
    client.force_login(reader)
    read_resp = client.get(f"{index_url}?tab=solicitacoes&mode={MODE_MATERNO_INFANTIL}")
    assert read_resp.status_code == 200
    read_body = read_resp.content.decode()
    assert req.patient_name in read_body
    assert f'action="{attend_url}"' not in read_body
    assert f'action="{cancel_url}"' not in read_body
    assert client.get(history_url).status_code == 200

    for mut_url in (attend_url, cancel_url, obs_url, reopen_url):
        resp = client.post(mut_url, {"observation": "negado"})
        assert resp.status_code == 403

    # Superuser outside Gestão de Leitos is also denied (403)
    super_outsider = _make_user("admin_outsider", is_staff=True, is_superuser=True)
    client.force_login(super_outsider)
    for mut_url in (attend_url, cancel_url, obs_url, reopen_url):
        resp = client.post(mut_url, {"observation": "negado_super"})
        assert resp.status_code == 403

    req.refresh_from_db()
    assert req.local_status == TransferRequestStatus.PENDING
    assert TransferRequestRevision.objects.filter(transfer_request=req).count() == 0

    # Group member sees action controls and can access
    member = _make_user("gestor_leitos", in_group=True)
    client.force_login(member)
    member_resp = client.get(
        f"{index_url}?tab=solicitacoes&mode={MODE_MATERNO_INFANTIL}"
    )
    assert member_resp.status_code == 200
    member_body = member_resp.content.decode()
    assert f'action="{attend_url}"' in member_body
    assert f'action="{cancel_url}"' in member_body
    assert f'action="{obs_url}"' in member_body


def test_mode_partitioning_origin_or_mapped_destination_and_specialty_resolution(
    client,
) -> None:
    Specialty.objects.update_or_create(code="PED", defaults={"name": "PEDIATRIA"})
    Specialty.objects.update_or_create(code="NEU", defaults={"name": "NEUROLOGIA"})
    Specialty.objects.update_or_create(code="CIR", defaults={"name": "CIRURGIA GERAL"})

    # Adulto origin, mapped destination is Materno-Infantil (ENF-4C) -> Materno-Infantil
    SpecialtyWardMapping.objects.create(
        specialty_code="PED",
        accommodation="ENFERMARIA",
        target_group_key="ENF-4C",
        priority=1,
        is_active=True,
    )
    # Inactive Materno-Infantil mapping must NOT count
    SpecialtyWardMapping.objects.create(
        specialty_code="CIR",
        accommodation="ENFERMARIA",
        target_group_key="OBST-3B",
        priority=1,
        is_active=False,
    )
    # Wildcard Adulto mapping, overridden for UTI -> UTI-PED
    SpecialtyWardMapping.objects.create(
        specialty_code="NEU",
        accommodation="",
        target_group_key="ENF-2B-NEURO",
        priority=1,
        is_active=True,
    )
    SpecialtyWardMapping.objects.create(
        specialty_code="NEU",
        accommodation="UTI",
        target_group_key="UTI-PED",
        priority=1,
        is_active=True,
    )

    req_by_origin = _make_transfer_request(
        natural_key="k-mode-origin",
        patient_record="1001",
        patient_name="PACIENTE ORIGEM CO",
        specialty_code="XYZ",  # unmapped in Specialty -> fallback to code
        accommodation="ENFERMARIA",
        origin_unit_name="CENTRO OBSTETRICO",
        origin_group_key="CO",
    )
    req_by_dest = _make_transfer_request(
        natural_key="k-mode-dest",
        patient_record="1002",
        patient_name="PACIENTE DESTINO 4C",
        specialty_code="PED",
        accommodation="ENFERMARIA",
        origin_unit_name="EMERGENCIA ADULTO",
        origin_group_key="ENF-4B",
    )
    req_by_accom_override = _make_transfer_request(
        natural_key="k-mode-uti-ped",
        patient_record="1003",
        patient_name="PACIENTE NEU UTI PED",
        specialty_code="NEU",
        accommodation="UTI",
        origin_unit_name="PRONTO SOCORRO",
        origin_group_key="",
    )
    req_adulto = _make_transfer_request(
        natural_key="k-mode-adulto",
        patient_record="1004",
        patient_name="PACIENTE NEURO ADULTO",
        specialty_code="NEU",
        accommodation="ENFERMARIA",
        origin_unit_name="ENFERMARIA 4B",
        origin_group_key="ENF-4B",
    )
    req_inactive_map_adulto = _make_transfer_request(
        natural_key="k-mode-inactive",
        patient_record="1005",
        patient_name="PACIENTE CIR INATIVO",
        specialty_code="CIR",
        accommodation="ENFERMARIA",
        origin_unit_name="ENFERMARIA 4B",
        origin_group_key="ENF-4B",
    )
    req_attended_hidden = _make_transfer_request(
        natural_key="k-mode-attended",
        patient_record="1006",
        patient_name="PACIENTE JA ATENDIDA",
        specialty_code="PED",
        origin_group_key="CO",
        local_status=TransferRequestStatus.ATTENDED,
        observation="4C-01",
    )

    user = _make_user("leitos_viewer")
    client.force_login(user)
    url = reverse("bed_management:index")

    # Default tab=solicitacoes -> Materno-Infantil, pending only
    resp_mi = client.get(url, {"tab": "solicitacoes", "mode": MODE_MATERNO_INFANTIL})
    assert resp_mi.status_code == 200
    body_mi = resp_mi.content.decode()
    assert req_by_origin.patient_name in body_mi
    assert req_by_dest.patient_name in body_mi
    assert req_by_accom_override.patient_name in body_mi
    assert req_adulto.patient_name not in body_mi
    assert req_inactive_map_adulto.patient_name not in body_mi
    assert req_attended_hidden.patient_name not in body_mi
    # Specialty resolution
    assert "PED" in body_mi
    assert "PEDIATRIA" in body_mi
    assert "NEU" in body_mi
    assert "NEUROLOGIA" in body_mi
    assert "XYZ" in body_mi

    # Adulto mode -> only Adulto pending
    resp_adulto = client.get(url, {"tab": "solicitacoes", "mode": MODE_ADULTO})
    assert resp_adulto.status_code == 200
    body_adulto = resp_adulto.content.decode()
    assert req_adulto.patient_name in body_adulto
    assert req_inactive_map_adulto.patient_name in body_adulto
    assert req_by_origin.patient_name not in body_adulto
    assert req_by_dest.patient_name not in body_adulto
    assert req_by_accom_override.patient_name not in body_adulto
    assert f"mode={MODE_ADULTO}" in body_adulto


def test_history_filters_status_period_unit_specialty_and_search(client) -> None:
    Specialty.objects.update_or_create(code="NEU", defaults={"name": "NEUROLOGIA"})
    Specialty.objects.update_or_create(code="CAR", defaults={"name": "CARDIOLOGIA"})

    dt_old = datetime(2026, 12, 10, 9, 0, tzinfo=BAHIA_TZ)
    dt_mid = datetime(2026, 12, 20, 14, 0, tzinfo=BAHIA_TZ)
    dt_new = datetime(2026, 12, 24, 18, 0, tzinfo=BAHIA_TZ)

    r_pending = _make_transfer_request(
        natural_key="k-filt-1",
        patient_record="2001",
        patient_name="MARIA PENDENTE",
        specialty_code="NEU",
        origin_unit_name="UNIDADE A",
        origin_group_key="ENF-4B",
        requested_at=dt_new,
        local_status=TransferRequestStatus.PENDING,
    )
    r_attended = _make_transfer_request(
        natural_key="k-filt-2",
        patient_record="2002",
        patient_name="JOAO ATENDIDO",
        specialty_code="CAR",
        origin_unit_name="UNIDADE B",
        origin_group_key="ENF-4B",
        requested_at=dt_mid,
        local_status=TransferRequestStatus.ATTENDED,
        observation="Leito 4B-05",
    )
    r_cancelled = _make_transfer_request(
        natural_key="k-filt-3",
        patient_record="2003",
        patient_name="ANA CANCELADA",
        specialty_code="NEU",
        origin_unit_name="UNIDADE A",
        origin_group_key="ENF-4B",
        requested_at=dt_old,
        local_status=TransferRequestStatus.CANCELLED,
        observation="Alta hospitalar",
    )
    r_closed = _make_transfer_request(
        natural_key="k-filt-4",
        patient_record="2004",
        patient_name="CARLOS ENCERRADO",
        specialty_code="CAR",
        origin_unit_name="UNIDADE C",
        origin_group_key="ENF-4B",
        requested_at=dt_mid,
        local_status=TransferRequestStatus.CLOSED_IN_SOURCE,
    )

    user = _make_user("hist_reader")
    client.force_login(user)
    url = reverse("bed_management:index")

    # status=all shows every status and observation
    resp_all = client.get(
        url, {"tab": "solicitacoes", "mode": MODE_ADULTO, "status": "all"}
    )
    body_all = resp_all.content.decode()
    for name in (
        r_pending.patient_name,
        r_attended.patient_name,
        r_cancelled.patient_name,
        r_closed.patient_name,
    ):
        assert name in body_all
    assert "Leito 4B-05" in body_all
    assert "Alta hospitalar" in body_all

    # Filter by status=cancelled
    resp_canc = client.get(
        url, {"tab": "solicitacoes", "mode": MODE_ADULTO, "status": "cancelled"}
    )
    body_canc = resp_canc.content.decode()
    assert r_cancelled.patient_name in body_canc
    assert r_attended.patient_name not in body_canc

    # Filter by period
    resp_period = client.get(
        url,
        {
            "tab": "solicitacoes",
            "mode": MODE_ADULTO,
            "status": "all",
            "data_inicio": "2026-12-19",
            "data_fim": "2026-12-21",
        },
    )
    body_period = resp_period.content.decode()
    assert r_attended.patient_name in body_period
    assert r_closed.patient_name in body_period
    assert r_pending.patient_name not in body_period
    assert r_cancelled.patient_name not in body_period

    # Filter by unit + specialty
    resp_unit_spec = client.get(
        url,
        {
            "tab": "solicitacoes",
            "mode": MODE_ADULTO,
            "status": "all",
            "unidade": "UNIDADE A",
            "especialidade": "NEU",
        },
    )
    body_unit_spec = resp_unit_spec.content.decode()
    assert r_pending.patient_name in body_unit_spec
    assert r_cancelled.patient_name in body_unit_spec
    assert r_attended.patient_name not in body_unit_spec

    # Filter by text search (patient name / observation / record)
    resp_search = client.get(
        url,
        {
            "tab": "solicitacoes",
            "mode": MODE_ADULTO,
            "status": "all",
            "q": "4B-05",
        },
    )
    body_search = resp_search.content.decode()
    assert r_attended.patient_name in body_search
    assert r_pending.patient_name not in body_search


def test_mutations_audit_trail_immutability_and_zero_aghu_writeback(client) -> None:
    member = _make_user("gestor_leitos_1", in_group=True)
    client.force_login(member)

    req = _make_transfer_request(
        natural_key="k-mut-1",
        patient_record="3001",
        patient_name="PACIENTE MUTACAO",
        origin_group_key="CO",
    )
    # Initial system creation revision (as created by reconciliation)
    rev0 = TransferRequestRevision.objects.create(
        transfer_request=req,
        action=TransferRequestRevisionAction.CREATED,
        previous_status="",
        new_status=TransferRequestStatus.PENDING,
        observation="",
        actor=None,
    )

    next_url = f"/gestao-leitos/?mode={MODE_MATERNO_INFANTIL}&tab=solicitacoes&status=all"

    with patch("subprocess.run") as mock_subproc_run, patch(
        "subprocess.Popen"
    ) as mock_subproc_popen:
        # 1. Mark as Atendida (HTMX POST)
        resp_attend = client.post(
            reverse("bed_management:transfer_attend", args=[req.pk]),
            {"observation": "Leito 4B-02", "next": next_url},
            HTTP_HX_REQUEST="true",
        )
        assert resp_attend.status_code == 200
        assert resp_attend.headers.get("HX-Redirect") == next_url

        req.refresh_from_db()
        assert req.local_status == TransferRequestStatus.ATTENDED
        assert req.observation == "Leito 4B-02"
        assert req.updated_by == member

        # 2. Edit observation (standard POST)
        resp_obs = client.post(
            reverse("bed_management:transfer_observation", args=[req.pk]),
            {"observation": "Leito 4B-03 (ajustado)", "next": next_url},
        )
        assert resp_obs.status_code == 302
        assert resp_obs["Location"] == next_url

        req.refresh_from_db()
        assert req.local_status == TransferRequestStatus.ATTENDED
        assert req.observation == "Leito 4B-03 (ajustado)"

        # 3. Reopen to pending
        resp_reopen = client.post(
            reverse("bed_management:transfer_reopen", args=[req.pk]),
            {"observation": "Paciente retornou à fila", "next": next_url},
        )
        assert resp_reopen.status_code == 302

        req.refresh_from_db()
        assert req.local_status == TransferRequestStatus.PENDING
        assert req.observation == "Paciente retornou à fila"

        # 4. Mark as Cancelada
        resp_cancel = client.post(
            reverse("bed_management:transfer_cancel", args=[req.pk]),
            {"observation": "Óbito antes da transferência", "next": next_url},
        )
        assert resp_cancel.status_code == 302

        req.refresh_from_db()
        assert req.local_status == TransferRequestStatus.CANCELLED
        assert req.observation == "Óbito antes da transferência"

        mock_subproc_run.assert_not_called()
        mock_subproc_popen.assert_not_called()

    revisions = list(
        TransferRequestRevision.objects.filter(transfer_request=req).order_by(
            "created_at", "pk"
        )
    )
    assert len(revisions) == 5

    # Original revision remains unaltered
    assert revisions[0].pk == rev0.pk
    assert revisions[0].action == TransferRequestRevisionAction.CREATED
    assert revisions[0].observation == ""
    assert revisions[0].actor is None

    assert revisions[1].action == TransferRequestRevisionAction.STATUS_CHANGED
    assert revisions[1].previous_status == TransferRequestStatus.PENDING
    assert revisions[1].new_status == TransferRequestStatus.ATTENDED
    assert revisions[1].observation == "Leito 4B-02"
    assert revisions[1].actor == member

    assert revisions[2].action == TransferRequestRevisionAction.OBSERVATION_UPDATED
    assert revisions[2].previous_status == TransferRequestStatus.ATTENDED
    assert revisions[2].new_status == TransferRequestStatus.ATTENDED
    assert revisions[2].observation == "Leito 4B-03 (ajustado)"
    assert revisions[2].actor == member

    assert revisions[3].action == TransferRequestRevisionAction.REOPENED
    assert revisions[3].previous_status == TransferRequestStatus.ATTENDED
    assert revisions[3].new_status == TransferRequestStatus.PENDING
    assert revisions[3].observation == "Paciente retornou à fila"
    assert revisions[3].actor == member

    assert revisions[4].action == TransferRequestRevisionAction.STATUS_CHANGED
    assert revisions[4].previous_status == TransferRequestStatus.PENDING
    assert revisions[4].new_status == TransferRequestStatus.CANCELLED
    assert revisions[4].observation == "Óbito antes da transferência"
    assert revisions[4].actor == member

    # UI and history endpoint render all revisions chronologically
    hist_resp = client.get(
        reverse("bed_management:transfer_history", args=[req.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert hist_resp.status_code == 200
    assert b"<html" not in hist_resp.content
    hist_body = hist_resp.content.decode()
    pos_1 = hist_body.index("Leito 4B-02")
    pos_2 = hist_body.index("Leito 4B-03 (ajustado)")
    pos_3 = hist_body.index("Paciente retornou à fila")
    pos_4 = hist_body.index("Óbito antes da transferência")
    assert pos_1 < pos_2 < pos_3 < pos_4
    assert member.username in hist_body

    # Also rendered on the main page when viewing history
    page_resp = client.get(next_url)
    assert page_resp.status_code == 200
    page_body = page_resp.content.decode()
    assert "Leito 4B-02" in page_body
    assert "Óbito antes da transferência" in page_body


def test_reopen_closed_in_source_and_invalid_transitions(client) -> None:
    member = _make_user("gestor_leitos_2", in_group=True)
    client.force_login(member)

    req_closed = _make_transfer_request(
        natural_key="k-reopen-closed",
        origin_group_key="CO",
        local_status=TransferRequestStatus.CLOSED_IN_SOURCE,
        observation="Obs anterior",
    )
    # Reopen without posting observation preserves existing observation and clears missing_since_at
    resp = client.post(reverse("bed_management:transfer_reopen", args=[req_closed.pk]))
    assert resp.status_code == 302
    req_closed.refresh_from_db()
    assert req_closed.local_status == TransferRequestStatus.PENDING
    assert req_closed.missing_since_at is None
    assert req_closed.observation == "Obs anterior"

    # Reopening an already pending request returns 400 and does not create revision
    rev_count_before = TransferRequestRevision.objects.filter(
        transfer_request=req_closed
    ).count()
    bad_reopen = client.post(
        reverse("bed_management:transfer_reopen", args=[req_closed.pk])
    )
    assert bad_reopen.status_code == 400
    assert (
        TransferRequestRevision.objects.filter(transfer_request=req_closed).count()
        == rev_count_before
    )

    # Attending an already attended request returns 400
    req_attended = _make_transfer_request(
        natural_key="k-already-att",
        origin_group_key="CO",
        local_status=TransferRequestStatus.ATTENDED,
    )
    bad_attend = client.post(
        reverse("bed_management:transfer_attend", args=[req_attended.pk]),
        {"observation": "4B-99"},
    )
    assert bad_attend.status_code == 400
    assert (
        TransferRequestRevision.objects.filter(transfer_request=req_attended).count()
        == 0
    )


def test_constant_query_budget_and_preserved_routes(client) -> None:
    member = _make_user("gestor_budget", in_group=True)
    client.force_login(member)
    Specialty.objects.update_or_create(code="PED", defaults={"name": "PEDIATRIA"})
    SpecialtyWardMapping.objects.create(
        specialty_code="PED",
        accommodation="ENFERMARIA",
        target_group_key="ENF-4C",
    )

    req_one = _make_transfer_request(
        natural_key="k-budget-0",
        patient_record="4000",
        specialty_code="PED",
        origin_group_key="CO",
    )
    TransferRequestRevision.objects.create(
        transfer_request=req_one,
        action=TransferRequestRevisionAction.CREATED,
        previous_status="",
        new_status=TransferRequestStatus.PENDING,
        observation="",
    )

    url = reverse("bed_management:index")
    with CaptureQueriesContext(connection) as small_ctx:
        resp_small = client.get(
            url, {"tab": "solicitacoes", "mode": MODE_MATERNO_INFANTIL}
        )
    assert resp_small.status_code == 200

    for idx in range(1, 15):
        r = _make_transfer_request(
            natural_key=f"k-budget-{idx}",
            patient_record=str(4000 + idx),
            patient_name=f"PACIENTE BUDGET {idx}",
            specialty_code="PED",
            origin_group_key="CO",
            requested_at=datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)
            + timedelta(minutes=idx),
        )
        TransferRequestRevision.objects.create(
            transfer_request=r,
            action=TransferRequestRevisionAction.CREATED,
            previous_status="",
            new_status=TransferRequestStatus.PENDING,
            observation="",
        )

    with CaptureQueriesContext(connection) as large_ctx:
        resp_large = client.get(
            url, {"tab": "solicitacoes", "mode": MODE_MATERNO_INFANTIL}
        )
    assert resp_large.status_code == 200
    assert len(large_ctx) == len(small_ctx)

    # Available beds tab and /beds/ remain intact
    assert client.get(url, {"tab": "disponiveis"}).status_code == 200
    assert client.get(reverse("census:bed_status")).status_code == 200


def test_invalid_observation_returns_400_and_preserves_state(client) -> None:
    member = _make_user("gestor_invalid_obs", in_group=True)
    client.force_login(member)

    req_pending = _make_transfer_request(
        natural_key="k-inv-obs-pending",
        origin_group_key="CO",
        local_status=TransferRequestStatus.PENDING,
        observation="Observação prévia",
    )
    req_attended = _make_transfer_request(
        natural_key="k-inv-obs-attended",
        origin_group_key="CO",
        local_status=TransferRequestStatus.ATTENDED,
        observation="4B-01",
    )

    for url in (
        reverse("bed_management:transfer_attend", args=[req_pending.pk]),
        reverse("bed_management:transfer_cancel", args=[req_pending.pk]),
        reverse("bed_management:transfer_observation", args=[req_pending.pk]),
    ):
        resp = client.post(url, {"observation": "texto\x00invalido"})
        assert resp.status_code == 400
        req_pending.refresh_from_db()
        assert req_pending.local_status == TransferRequestStatus.PENDING
        assert req_pending.observation == "Observação prévia"
        assert (
            TransferRequestRevision.objects.filter(transfer_request=req_pending).count()
            == 0
        )

    reopen_resp = client.post(
        reverse("bed_management:transfer_reopen", args=[req_attended.pk]),
        {"observation": "texto\x00invalido"},
    )
    assert reopen_resp.status_code == 400
    req_attended.refresh_from_db()
    assert req_attended.local_status == TransferRequestStatus.ATTENDED
    assert req_attended.observation == "4B-01"
    assert (
        TransferRequestRevision.objects.filter(transfer_request=req_attended).count()
        == 0
    )

    # Confirm no success message was flashed
    page_resp = client.get(
        reverse("bed_management:index"),
        {"tab": "solicitacoes", "mode": MODE_MATERNO_INFANTIL},
    )
    assert "Observação atualizada" not in page_resp.content.decode()
    assert "Solicitação marcada" not in page_resp.content.decode()


def test_attend_and_cancel_omit_observation_preserve_existing_observation(
    client,
) -> None:
    member = _make_user("gestor_omit_obs", in_group=True)
    client.force_login(member)

    req_attend = _make_transfer_request(
        natural_key="k-omit-attend",
        origin_group_key="CO",
        local_status=TransferRequestStatus.PENDING,
        observation="Pré-anotação importante",
    )
    resp_attend = client.post(
        reverse("bed_management:transfer_attend", args=[req_attend.pk]),
        {},
    )
    assert resp_attend.status_code == 302
    req_attend.refresh_from_db()
    assert req_attend.local_status == TransferRequestStatus.ATTENDED
    assert req_attend.observation == "Pré-anotação importante"
    rev_attend = TransferRequestRevision.objects.get(transfer_request=req_attend)
    assert rev_attend.observation == "Pré-anotação importante"

    req_cancel = _make_transfer_request(
        natural_key="k-omit-cancel",
        origin_group_key="CO",
        local_status=TransferRequestStatus.PENDING,
        observation="Motivo pré-registrado",
    )
    resp_cancel = client.post(
        reverse("bed_management:transfer_cancel", args=[req_cancel.pk]),
        {},
    )
    assert resp_cancel.status_code == 302
    req_cancel.refresh_from_db()
    assert req_cancel.local_status == TransferRequestStatus.CANCELLED
    assert req_cancel.observation == "Motivo pré-registrado"
    rev_cancel = TransferRequestRevision.objects.get(transfer_request=req_cancel)
    assert rev_cancel.observation == "Motivo pré-registrado"


def test_invalid_status_or_malformed_date_preserves_valid_date_filters(client) -> None:
    viewer = _make_user("filter_edge_viewer")
    client.force_login(viewer)

    r_old = _make_transfer_request(
        natural_key="k-fedge-old",
        patient_record="5001",
        patient_name="PACIENTE ANTIGO",
        origin_group_key="ENF-4B",
        requested_at=datetime(2026, 12, 10, 9, 0, tzinfo=BAHIA_TZ),
        local_status=TransferRequestStatus.PENDING,
    )
    r_mid = _make_transfer_request(
        natural_key="k-fedge-mid",
        patient_record="5002",
        patient_name="PACIENTE INTERMEDIARIO",
        origin_group_key="ENF-4B",
        requested_at=datetime(2026, 12, 20, 14, 0, tzinfo=BAHIA_TZ),
        local_status=TransferRequestStatus.PENDING,
    )
    r_new = _make_transfer_request(
        natural_key="k-fedge-new",
        patient_record="5003",
        patient_name="PACIENTE RECENTE",
        origin_group_key="ENF-4B",
        requested_at=datetime(2026, 12, 24, 18, 0, tzinfo=BAHIA_TZ),
        local_status=TransferRequestStatus.PENDING,
    )

    url = reverse("bed_management:index")

    # Invalid status paired with valid dates still applies both date bounds
    resp_inv_status = client.get(
        url,
        {
            "tab": "solicitacoes",
            "mode": MODE_ADULTO,
            "status": "invalid",
            "data_inicio": "2026-12-19",
            "data_fim": "2026-12-21",
        },
    )
    assert resp_inv_status.status_code == 200
    body_inv_status = resp_inv_status.content.decode()
    assert r_mid.patient_name in body_inv_status
    assert r_old.patient_name not in body_inv_status
    assert r_new.patient_name not in body_inv_status
    assert 'value="2026-12-19"' in body_inv_status
    assert 'value="2026-12-21"' in body_inv_status

    # Valid data_inicio paired with malformed data_fim still applies data_inicio
    # and does not echo malformed date as active
    resp_bad_end = client.get(
        url,
        {
            "tab": "solicitacoes",
            "mode": MODE_ADULTO,
            "status": "all",
            "data_inicio": "2026-12-19",
            "data_fim": "bad",
        },
    )
    assert resp_bad_end.status_code == 200
    body_bad_end = resp_bad_end.content.decode()
    assert r_mid.patient_name in body_bad_end
    assert r_new.patient_name in body_bad_end
    assert r_old.patient_name not in body_bad_end
    assert 'value="2026-12-19"' in body_bad_end
    assert 'value="bad"' not in body_bad_end
    assert 'data-testid="transfers-filter-warning"' in body_bad_end

    # Malformed data_inicio paired with valid data_fim still applies data_fim
    resp_bad_start = client.get(
        url,
        {
            "tab": "solicitacoes",
            "mode": MODE_ADULTO,
            "status": "all",
            "data_inicio": "bad",
            "data_fim": "2026-12-21",
        },
    )
    assert resp_bad_start.status_code == 200
    body_bad_start = resp_bad_start.content.decode()
    assert r_old.patient_name in body_bad_start
    assert r_mid.patient_name in body_bad_start
    assert r_new.patient_name not in body_bad_start
    assert 'value="2026-12-21"' in body_bad_start
    assert 'value="bad"' not in body_bad_start
    assert 'data-testid="transfers-filter-warning"' in body_bad_start
