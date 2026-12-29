"""Integration tests for Gestao de Leitos / Leitos Disponiveis (Slice 001 R3-R5).

All fixtures use exclusively synthetic data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.bed_management.available_beds import (
    latest_accepted_census_run,
    list_available_beds,
)
from apps.bed_management.sectors import MODE_ADULTO, MODE_MATERNO_INFANTIL
from apps.census.models import (
    BedStatus,
    CalculationPolicy,
    CapacityCatalogVersion,
    CapacityGroupDefinition,
    CapacityMembershipSelector,
    CapacitySectorMembership,
    CensusSnapshot,
    OccupancyMeasurement,
)
from apps.census.services import MINIMUM_CENSUS_SECTORS
from apps.ingestion.models import IngestionRun, IngestionRunStageMetric

pytestmark = pytest.mark.django_db

BAHIA_TZ = ZoneInfo("America/Bahia")


def _make_user(username: str = "enfermeiro_leitos") -> User:
    return User.objects.create_user(username=username, password="synthetic-password-123")


def _make_run(
    *,
    captured_at: datetime,
    status: str = "succeeded",
    intent: str = "census_extraction",
) -> IngestionRun:
    run = IngestionRun.objects.create(
        status=status,
        intent=intent,
        queued_at=captured_at,
        processing_started_at=captured_at,
        finished_at=captured_at + timedelta(minutes=2),
    )
    return run


def _make_snapshot(
    *,
    run: IngestionRun | None,
    captured_at: datetime,
    setor_codigo: str,
    setor: str,
    leito: str,
    bed_status: str,
    nome: str,
    prontuario: str = "",
    source_movement_at: datetime | None = None,
    data_movimentacao: str = "",
) -> CensusSnapshot:
    return CensusSnapshot.objects.create(
        ingestion_run=run,
        captured_at=captured_at,
        setor_codigo=setor_codigo,
        setor=setor,
        leito=leito,
        prontuario=prontuario,
        nome=nome,
        bed_status=bed_status,
        source_movement_at=source_movement_at,
        data_movimentacao=data_movimentacao,
    )


def _pad_sectors_to_minimum(
    *,
    run: IngestionRun | None,
    captured_at: datetime,
    existing_sectors: int = 0,
    target_sectors: int = MINIMUM_CENSUS_SECTORS,
    prefix: str = "PAD",
) -> None:
    """Populate synthetic occupied filler sectors up to ``target_sectors``."""
    needed = max(0, target_sectors - existing_sectors)
    if needed == 0:
        return
    rows = [
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo=f"{prefix}{idx:03d}",
            setor=f"SETOR SINTETICO {prefix} {idx:03d}",
            leito=f"{prefix}-{idx:03d}-01",
            prontuario=f"99{idx:04d}",
            nome=f"PACIENTE SINTETICO {prefix} {idx:03d}",
            bed_status=BedStatus.OCCUPIED,
        )
        for idx in range(1, needed + 1)
    ]
    CensusSnapshot.objects.bulk_create(rows)


def _seed_catalog(effective_from_date) -> CapacityCatalogVersion:
    catalog = CapacityCatalogVersion.objects.create(
        effective_from=effective_from_date,
        source_reference="synthetic-test-catalog",
        source_sha256="a" * 64,
        schema_version="3.0",
        algorithm_version="occupancy-v5",
    )
    specs = [
        (
            "CO",
            "Centro Obstétrico",
            None,
            CalculationPolicy.UNRATED,
            [
                (
                    "20",
                    "0 T - CENTRO OBSTETRICO (CO) - HGRS",
                    "Centro Obstétrico",
                    CapacityMembershipSelector.ALL,
                ),
                (
                    "1110",
                    "0 T - SALA DE OBSERVACAO GINECOLOGICA",
                    "Observação Ginecológica",
                    CapacityMembershipSelector.ALL,
                ),
            ],
        ),
        (
            "OBST-3A-ADULTO",
            "Enfermaria 3A – Adulto",
            32,
            CalculationPolicy.STANDARD,
            [
                (
                    "654",
                    "3 6 - 3A - OBSTETRÍCIA CLÍNICA - HGRS",
                    "Enfermaria 3A Obstetrícia Clínica",
                    CapacityMembershipSelector.AGE_12_OR_OVER,
                ),
            ],
        ),
        (
            "OBST-3A-INFANTIL",
            "Enfermaria 3A – Infantil",
            16,
            CalculationPolicy.STANDARD,
            [
                (
                    "654",
                    "3 6 - 3A - OBSTETRÍCIA CLÍNICA - HGRS",
                    "Enfermaria 3A Obstetrícia Clínica",
                    CapacityMembershipSelector.UNDER_12,
                ),
            ],
        ),
        (
            "UCINCA",
            "Cuidado Intermediário Neonatal Canguru",
            10,
            CalculationPolicy.STANDARD,
            [
                (
                    "655",
                    "3 8 - 3C - UCINCA - HGRS",
                    "UCINCA",
                    CapacityMembershipSelector.ALL,
                ),
            ],
        ),
        (
            "ENF-1A",
            "Enfermaria 1A Cirurgia Geral",
            36,
            CalculationPolicy.STANDARD,
            [
                (
                    "640",
                    "1 6 - 1A - CIRURGIA GERAL - HGRS",
                    "Enfermaria 1A Cirurgia Geral",
                    CapacityMembershipSelector.ALL,
                ),
            ],
        ),
    ]
    for stable_key, display_name, cap, policy, memberships in specs:
        group = CapacityGroupDefinition.objects.create(
            catalog=catalog,
            stable_key=stable_key,
            display_name=display_name,
            official_capacity=cap,
            calculation_policy=policy,
        )
        for code, conf_name, disp_name, selector in memberships:
            CapacitySectorMembership.objects.create(
                catalog=catalog,
                group=group,
                source_code=code,
                configured_source_name=conf_name,
                source_display_name=disp_name,
                age_selector=selector,
            )
    return catalog


def test_latest_accepted_run_only_ignores_unaccepted_and_runless() -> None:
    t_old = datetime(2026, 12, 20, 8, 0, tzinfo=BAHIA_TZ)
    t_accepted = datetime(2026, 12, 20, 10, 0, tzinfo=BAHIA_TZ)
    t_failed = datetime(2026, 12, 20, 12, 0, tzinfo=BAHIA_TZ)

    old_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=old_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OLD",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=old_run, captured_at=t_old, existing_sectors=1)

    accepted_run = _make_run(captured_at=t_accepted, status="succeeded")
    _make_snapshot(
        run=accepted_run,
        captured_at=t_accepted,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OK",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=accepted_run, captured_at=t_accepted, existing_sectors=1)

    failed_run = _make_run(captured_at=t_failed, status="failed")
    _make_snapshot(
        run=failed_run,
        captured_at=t_failed,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-FAIL",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=failed_run, captured_at=t_failed, existing_sectors=1)

    orphan_captured_at = t_failed + timedelta(hours=1)
    _make_snapshot(
        run=None,
        captured_at=orphan_captured_at,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-ORPHAN",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=None, captured_at=orphan_captured_at, existing_sectors=1)

    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id == accepted_run.pk
    assert [b.bed for b in result.beds] == ["1A-OK"]


def test_no_accepted_census_returns_unavailable_without_substituting_failed(client) -> None:
    user = _make_user()
    client.force_login(user)

    t_failed = datetime(2026, 12, 20, 12, 0, tzinfo=BAHIA_TZ)
    failed_run = _make_run(captured_at=t_failed, status="failed")
    _make_snapshot(
        run=failed_run,
        captured_at=t_failed,
        setor_codigo="20",
        setor="CO",
        leito="CO-01",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=failed_run, captured_at=t_failed, existing_sectors=1)

    result = list_available_beds(mode=MODE_MATERNO_INFANTIL)
    assert result.run_id is None
    assert result.beds == []

    response = client.get("/gestao-leitos/")
    assert response.status_code == 200
    content = response.content.decode()
    assert "CO-01" not in content
    assert "Nenhum censo aceito" in content or "indisponível" in content.lower()


def test_dedup_exact_label_natural_order_movement_fallback_and_divergence() -> None:
    captured_at = datetime(2026, 12, 21, 9, 30, tzinfo=BAHIA_TZ)
    catalog = _seed_catalog(captured_at.date())
    run = _make_run(captured_at=captured_at, status="succeeded")
    OccupancyMeasurement.objects.create(
        census_run=run,
        catalog=catalog,
        captured_at=captured_at,
        local_date=captured_at.date(),
        algorithm_version="occupancy-v5",
        observed_sector_count=2,
        capacity_covered_sector_count=2,
        calculable_sector_count=2,
        known_capacity=46,
        calculable_capacity=46,
        occupied_for_rate=0,
        exceeded_by=0,
    )

    mvt_time = datetime(2026, 12, 21, 7, 45, tzinfo=BAHIA_TZ)
    # Duplicate DESOCUPADO on same physical bed -> deduplicated to 1 unambiguous bed
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L10",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
        source_movement_at=mvt_time,
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L10",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
        source_movement_at=mvt_time,
    )
    # Bed L2 (should sort before L10 naturally) with data_movimentacao fallback (no time)
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L2",
        bed_status=BedStatus.RESERVED,
        nome="RESERVA INTERNA",
        data_movimentacao="20/12/2026",
    )
    # Bed L3 with VAZIO and no movement timestamp -> "—"
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L3",
        bed_status=BedStatus.EMPTY,
        nome="VAZIO",
    )
    # Bed L4 with LIMPEZA
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L4",
        bed_status=BedStatus.MAINTENANCE,
        nome="LIMPEZA",
    )
    # Bed L5 with ISOLAMENTO
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L5",
        bed_status=BedStatus.ISOLATION,
        nome="ISOLAMENTO",
    )
    # Divergent bed: operational + occupied line on L11
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L11",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L11",
        bed_status=BedStatus.OCCUPIED,
        nome="PACIENTE SINTETICO UM",
        prontuario="990001",
    )
    # Divergent bed: two conflicting operational lines on L12
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L12",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L12",
        bed_status=BedStatus.MAINTENANCE,
        nome="LIMPEZA",
    )
    # Unambiguously occupied bed -> must NOT appear
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1 6 - 1A - CIRURGIA GERAL - HGRS",
        leito="L1",
        bed_status=BedStatus.OCCUPIED,
        nome="PACIENTE SINTETICO DOIS",
        prontuario="990002",
    )
    _pad_sectors_to_minimum(run=run, captured_at=captured_at, existing_sectors=1)

    result = list_available_beds(mode=MODE_ADULTO)
    assert [b.bed for b in result.beds] == ["L2", "L3", "L4", "L5", "L10", "L11", "L12"]

    by_bed = {b.bed: b for b in result.beds}
    assert by_bed["L2"].unit_label == "Enfermaria 1A Cirurgia Geral"
    assert by_bed["L2"].situation_label == "RESERVA INTERNA"
    assert by_bed["L2"].movement_display == "20/12/2026"
    assert not by_bed["L2"].is_divergent

    assert by_bed["L3"].situation_label == "VAZIO"
    assert by_bed["L3"].movement_display == "—"
    assert by_bed["L4"].situation_label == "LIMPEZA"
    assert by_bed["L5"].situation_label == "ISOLAMENTO"

    assert by_bed["L10"].situation_label == "DESOCUPADO"
    assert by_bed["L10"].movement_display == "21/12/2026 07:45"
    assert not by_bed["L10"].is_divergent

    assert by_bed["L11"].is_divergent
    assert by_bed["L12"].is_divergent


def test_http_auth_sidebar_mode_toggle_filters_and_tab_persistence(client) -> None:
    captured_at = datetime(2026, 12, 22, 8, 0, tzinfo=BAHIA_TZ)
    _seed_catalog(captured_at.date())
    run = _make_run(captured_at=captured_at, status="succeeded")

    # Materno-Infantil beds (3A code 654, CO code 20, UCINCA code 655)
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="654",
        setor="3 6 - 3A",
        leito="3A-01",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="20",
        setor="CO",
        leito="CO-02",
        bed_status=BedStatus.RESERVED,
        nome="RESERVA INTERNA",
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="655",
        setor="UCINCA",
        leito="UC-03",
        bed_status=BedStatus.MAINTENANCE,
        nome="LIMPEZA",
    )
    # Adulto bed (1A code 640)
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="1A",
        leito="1A-05",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=run, captured_at=captured_at, existing_sectors=4)

    url = reverse("bed_management:index")
    assert url == "/gestao-leitos/"

    # Anonymous redirected to login
    anon_resp = client.get(url)
    assert anon_resp.status_code == 302
    assert "/login/" in anon_resp["Location"]

    # Authenticated access
    user = _make_user()
    client.force_login(user)

    resp_mi = client.get(url)
    assert resp_mi.status_code == 200
    body_mi = resp_mi.content.decode()
    assert 'href="/gestao-leitos/"' in body_mi
    assert "Gestão de Leitos" in body_mi
    assert "3A-01" in body_mi
    assert "CO-02" in body_mi
    assert "UC-03" in body_mi
    assert "1A-05" not in body_mi

    # Filter by situation RESERVA INTERNA within Materno-Infantil
    resp_filter = client.get(
        url,
        {"mode": MODE_MATERNO_INFANTIL, "situacao": "RESERVA INTERNA"},
    )
    assert resp_filter.status_code == 200
    body_filter = resp_filter.content.decode()
    assert "CO-02" in body_filter
    assert "3A-01" not in body_filter
    assert "UC-03" not in body_filter

    # Filter by unit
    resp_unit = client.get(
        url,
        {"mode": MODE_MATERNO_INFANTIL, "unidade": "654"},
    )
    assert resp_unit.status_code == 200
    body_unit = resp_unit.content.decode()
    assert "3A-01" in body_unit
    assert "CO-02" not in body_unit

    # Switch to Adulto mode
    resp_adulto = client.get(url, {"mode": MODE_ADULTO})
    assert resp_adulto.status_code == 200
    body_adulto = resp_adulto.content.decode()
    assert "1A-05" in body_adulto
    assert "3A-01" not in body_adulto
    # Mode persisted in tab switch links
    assert f"mode={MODE_ADULTO}" in body_adulto

    # Switch tab to solicitacoes keeping Adulto mode
    resp_tab = client.get(url, {"mode": MODE_ADULTO, "tab": "solicitacoes"})
    assert resp_tab.status_code == 200
    body_tab = resp_tab.content.decode()
    assert f"mode={MODE_ADULTO}" in body_tab


def test_fixed_query_budget_and_beds_route_preserved(client) -> None:
    user = _make_user()
    client.force_login(user)

    captured_small = datetime(2026, 12, 23, 8, 0, tzinfo=BAHIA_TZ)
    _seed_catalog(captured_small.date())
    run_small = _make_run(captured_at=captured_small, status="succeeded")
    _make_snapshot(
        run=run_small,
        captured_at=captured_small,
        setor_codigo="640",
        setor="1A",
        leito="1A-01",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=run_small, captured_at=captured_small, existing_sectors=1)

    url = reverse("bed_management:index")
    with CaptureQueriesContext(connection) as small_ctx:
        resp_small = client.get(url, {"mode": MODE_ADULTO})
    assert resp_small.status_code == 200

    # Larger run with many sectors and many beds
    captured_large = datetime(2026, 12, 23, 10, 0, tzinfo=BAHIA_TZ)
    run_large = _make_run(captured_at=captured_large, status="succeeded")
    snapshots = []
    for sec_idx in range(25):
        for bed_idx in range(5):
            snapshots.append(
                CensusSnapshot(
                    ingestion_run=run_large,
                    captured_at=captured_large,
                    setor_codigo=str(800 + sec_idx),
                    setor=f"SETOR {sec_idx:02d}",
                    leito=f"B{bed_idx:02d}",
                    prontuario="",
                    nome="DESOCUPADO",
                    bed_status=BedStatus.EMPTY,
                )
            )
    CensusSnapshot.objects.bulk_create(snapshots)
    _pad_sectors_to_minimum(
        run=run_large,
        captured_at=captured_large,
        existing_sectors=25,
        target_sectors=65,
    )

    with CaptureQueriesContext(connection) as large_ctx:
        resp_large = client.get(url, {"mode": MODE_ADULTO})
    assert resp_large.status_code == 200
    assert len(large_ctx) == len(small_ctx)

    # /beds/ remains intact
    beds_resp = client.get(reverse("census:bed_status"))
    assert beds_resp.status_code == 200


def test_rejects_succeeded_run_with_failed_census_persistence_stage() -> None:
    t_old = datetime(2026, 12, 24, 8, 0, tzinfo=BAHIA_TZ)
    t_bad = datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)

    old_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=old_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OLD",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=old_run, captured_at=t_old, existing_sectors=1)

    bad_run = _make_run(captured_at=t_bad, status="succeeded")
    _make_snapshot(
        run=bad_run,
        captured_at=t_bad,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-BAD-STAGE",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=bad_run, captured_at=t_bad, existing_sectors=1)
    IngestionRunStageMetric.objects.create(
        run=bad_run,
        stage_name="census_persistence",
        started_at=t_bad,
        finished_at=t_bad + timedelta(seconds=10),
        status="failed",
    )

    resolved = latest_accepted_census_run()
    assert resolved is not None and resolved.pk == old_run.pk
    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id == old_run.pk
    assert [b.bed for b in result.beds] == ["1A-OLD"]


def test_rejects_non_census_extraction_intent() -> None:
    t_old = datetime(2026, 12, 24, 8, 0, tzinfo=BAHIA_TZ)
    t_bad = datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)

    old_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=old_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OLD",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=old_run, captured_at=t_old, existing_sectors=1)

    other_intent_run = _make_run(
        captured_at=t_bad,
        status="succeeded",
        intent="admissions_only",
    )
    _make_snapshot(
        run=other_intent_run,
        captured_at=t_bad,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OTHER-INTENT",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=other_intent_run, captured_at=t_bad, existing_sectors=1)

    resolved = latest_accepted_census_run()
    assert resolved is not None and resolved.pk == old_run.pk
    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id == old_run.pk
    assert [b.bed for b in result.beds] == ["1A-OLD"]


@pytest.mark.parametrize("non_terminal_status", ["queued", "running"])
def test_rejects_queued_and_running_runs_with_snapshots(
    non_terminal_status: str,
) -> None:
    t_run = datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)
    active_run = _make_run(captured_at=t_run, status=non_terminal_status)
    _make_snapshot(
        run=active_run,
        captured_at=t_run,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-ACTIVE",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=active_run, captured_at=t_run, existing_sectors=1)

    assert latest_accepted_census_run() is None
    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id is None
    assert result.beds == []


def test_rejects_incomplete_succeeded_run_below_minimum_sectors() -> None:
    t_old = datetime(2026, 12, 24, 8, 0, tzinfo=BAHIA_TZ)
    t_partial = datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)

    old_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=old_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OLD",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=old_run, captured_at=t_old, existing_sectors=1)

    partial_run = _make_run(captured_at=t_partial, status="succeeded")
    _make_snapshot(
        run=partial_run,
        captured_at=t_partial,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-PARTIAL",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    # 39 distinct non-empty sectors (< MINIMUM_CENSUS_SECTORS=40) plus a
    # whitespace-only sector row to ensure validate_snapshot_completeness rejects it.
    _pad_sectors_to_minimum(
        run=partial_run,
        captured_at=t_partial,
        existing_sectors=1,
        target_sectors=MINIMUM_CENSUS_SECTORS - 1,
    )
    _make_snapshot(
        run=partial_run,
        captured_at=t_partial,
        setor_codigo="641",
        setor="   ",
        leito="1A-BLANK",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )

    resolved = latest_accepted_census_run()
    assert resolved is not None and resolved.pk == old_run.pk
    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id == old_run.pk
    assert [b.bed for b in result.beds] == ["1A-OLD"]


def test_rejects_mixed_provenance_sharing_captured_at() -> None:
    t_old = datetime(2026, 12, 24, 8, 0, tzinfo=BAHIA_TZ)
    t_mixed = datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)

    old_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=old_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OLD",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=old_run, captured_at=t_old, existing_sectors=1)

    mixed_run = _make_run(captured_at=t_mixed, status="succeeded")
    _make_snapshot(
        run=mixed_run,
        captured_at=t_mixed,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-MIXED",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=mixed_run, captured_at=t_mixed, existing_sectors=1)
    # Orphan row sharing the exact same captured_at breaks single-run provenance.
    _make_snapshot(
        run=None,
        captured_at=t_mixed,
        setor_codigo="641",
        setor="SETOR ORFAO",
        leito="ORPHAN-01",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )

    resolved = latest_accepted_census_run()
    assert resolved is not None and resolved.pk == old_run.pk
    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id == old_run.pk
    assert [b.bed for b in result.beds] == ["1A-OLD"]


def test_rejects_run_with_multiple_captured_at_instants() -> None:
    t_old = datetime(2026, 12, 24, 8, 0, tzinfo=BAHIA_TZ)
    t_multi = datetime(2026, 12, 24, 10, 0, tzinfo=BAHIA_TZ)

    old_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=old_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OLD",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=old_run, captured_at=t_old, existing_sectors=1)

    multi_run = _make_run(captured_at=t_multi, status="succeeded")
    _make_snapshot(
        run=multi_run,
        captured_at=t_multi,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-MULTI-1",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=multi_run, captured_at=t_multi, existing_sectors=1)
    # Second distinct captured_at on the same run makes photograph instant ambiguous.
    _make_snapshot(
        run=multi_run,
        captured_at=t_multi + timedelta(minutes=5),
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-MULTI-2",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )

    resolved = latest_accepted_census_run()
    assert resolved is not None and resolved.pk == old_run.pk
    result = list_available_beds(mode=MODE_ADULTO)
    assert result.run_id == old_run.pk
    assert [b.bed for b in result.beds] == ["1A-OLD"]


def test_overdue_reservations_emphasized_and_filterable(client) -> None:
    from django.utils import timezone

    now = timezone.now()
    captured_at = now - timedelta(minutes=10)
    run = _make_run(captured_at=captured_at, status="succeeded")

    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-INT-OLD",
        bed_status=BedStatus.RESERVED,
        nome="RESERVA INTERNA",
        source_movement_at=now - timedelta(hours=52, minutes=15),
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-REG-OLD",
        bed_status=BedStatus.RESERVED,
        nome="RESERVA REGULAÇÃO",
        source_movement_at=now - timedelta(hours=31, minutes=5),
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-INT-OK",
        bed_status=BedStatus.RESERVED,
        nome="RESERVA INTERNA",
        source_movement_at=now - timedelta(hours=12),
    )
    _make_snapshot(
        run=run,
        captured_at=captured_at,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-VAGO",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
        source_movement_at=now - timedelta(hours=80),
    )
    _pad_sectors_to_minimum(run=run, captured_at=captured_at, existing_sectors=1)

    user = _make_user("user_overdue")
    client.force_login(user)

    resp = client.get(
        reverse("bed_management:index"),
        {"mode": MODE_ADULTO, "tab": "disponiveis"},
    )
    assert resp.status_code == 200
    body = resp.content.decode()
    assert 'data-testid="overdue-reservations-bar"' in body
    assert "2 reservas acima do prazo" in body
    assert "1 Interna &gt; 48h" in body
    assert "1 Regulação &gt; 24h" in body
    assert "bed-row-overdue-internal" in body
    assert "bed-row-overdue-regulation" in body
    assert 'data-testid="bed-overdue-badge"' in body
    assert "52h (limite 48h)" in body
    assert "31h (limite 24h)" in body
    assert "1A-INT-OK" in body
    assert "1A-VAGO" in body

    filtered_resp = client.get(
        reverse("bed_management:index"),
        {"mode": MODE_ADULTO, "tab": "disponiveis", "prazo": "vencido"},
    )
    assert filtered_resp.status_code == 200
    filtered_body = filtered_resp.content.decode()
    assert "1A-INT-OLD" in filtered_body
    assert "1A-REG-OLD" in filtered_body
    assert "1A-INT-OK" not in filtered_body
    assert "1A-VAGO" not in filtered_body
    assert "Mostrar todos" in filtered_body


def test_latest_accepted_census_resolution_uses_bounded_index_queries_without_group_by() -> None:
    t_base = datetime(2026, 12, 25, 6, 0, tzinfo=BAHIA_TZ)
    latest_run: IngestionRun | None = None
    for idx in range(3):
        captured_at = t_base + timedelta(hours=idx)
        run = _make_run(captured_at=captured_at, status="succeeded")
        _make_snapshot(
            run=run,
            captured_at=captured_at,
            setor_codigo="640",
            setor="ENF 1A",
            leito=f"1A-{idx}",
            bed_status=BedStatus.EMPTY,
            nome="DESOCUPADO",
        )
        _pad_sectors_to_minimum(run=run, captured_at=captured_at, existing_sectors=1)
        latest_run = run

    assert latest_run is not None
    with CaptureQueriesContext(connection) as ctx:
        resolved = latest_accepted_census_run()

    assert resolved is not None and resolved.pk == latest_run.pk
    assert len(ctx) <= 6
    assert not any("GROUP BY" in q["sql"].upper() for q in ctx)


def test_latest_accepted_census_falls_back_and_returns_none_when_exhausted() -> None:
    t_old = datetime(2026, 12, 26, 8, 0, tzinfo=BAHIA_TZ)
    t_wrong_intent = datetime(2026, 12, 26, 9, 0, tzinfo=BAHIA_TZ)
    t_mixed = datetime(2026, 12, 26, 10, 0, tzinfo=BAHIA_TZ)
    t_failed_stage = datetime(2026, 12, 26, 11, 0, tzinfo=BAHIA_TZ)
    t_incomplete = datetime(2026, 12, 26, 12, 0, tzinfo=BAHIA_TZ)

    # First verify None when no accepted census exists at all.
    wrong_intent_run = _make_run(
        captured_at=t_wrong_intent, status="succeeded", intent="patient_admission"
    )
    _pad_sectors_to_minimum(
        run=wrong_intent_run, captured_at=t_wrong_intent, existing_sectors=0
    )

    other_run = _make_run(captured_at=t_mixed, status="succeeded")
    _make_snapshot(
        run=None,
        captured_at=t_mixed,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-NULL",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=other_run, captured_at=t_mixed, existing_sectors=1)

    failed_stage_run = _make_run(captured_at=t_failed_stage, status="succeeded")
    IngestionRunStageMetric.objects.create(
        run=failed_stage_run,
        stage_name="census_persistence",
        started_at=t_failed_stage,
        finished_at=t_failed_stage + timedelta(seconds=30),
        status="failed",
    )
    _pad_sectors_to_minimum(
        run=failed_stage_run, captured_at=t_failed_stage, existing_sectors=0
    )

    incomplete_run = _make_run(captured_at=t_incomplete, status="succeeded")
    _make_snapshot(
        run=incomplete_run,
        captured_at=t_incomplete,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-INC",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )

    assert latest_accepted_census_run() is None

    accepted_run = _make_run(captured_at=t_old, status="succeeded")
    _make_snapshot(
        run=accepted_run,
        captured_at=t_old,
        setor_codigo="640",
        setor="ENF 1A",
        leito="1A-OK",
        bed_status=BedStatus.EMPTY,
        nome="DESOCUPADO",
    )
    _pad_sectors_to_minimum(run=accepted_run, captured_at=t_old, existing_sectors=1)

    resolved = latest_accepted_census_run()
    assert resolved is not None and resolved.pk == accepted_run.pk
