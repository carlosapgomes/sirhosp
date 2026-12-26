"""Integration tests for RESERVA INTERNA suggestions & SpecialtyWardMapping (S4).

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
from django.utils import timezone

from apps.bed_management.models import (
    SpecialtyWardMapping,
    TransferRequest,
    TransferRequestStatus,
)
from apps.bed_management.sectors import MODE_ADULTO
from apps.bed_management.suggestions import (
    GENDER_COMPATIBLE,
    GENDER_NEUTRAL,
    load_census_reserva_interna_beds,
)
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
from apps.ingestion.models import IngestionRun
from apps.patients.models import Patient

pytestmark = pytest.mark.django_db

BAHIA_TZ = ZoneInfo("America/Bahia")


def _make_user(
    username: str,
    *,
    is_staff: bool = False,
    is_superuser: bool = False,
) -> User:
    return User.objects.create_user(
        username=username,
        password="synthetic-password-123",
        is_staff=is_staff,
        is_superuser=is_superuser,
    )


def _make_accepted_run(captured_at: datetime) -> IngestionRun:
    return IngestionRun.objects.create(
        status="succeeded",
        intent="census_extraction",
        queued_at=captured_at,
        processing_started_at=captured_at,
        finished_at=captured_at + timedelta(minutes=2),
    )


def _pad_sectors_to_minimum(
    *,
    run: IngestionRun,
    captured_at: datetime,
    existing_sectors: int,
) -> None:
    needed = max(0, MINIMUM_CENSUS_SECTORS - existing_sectors)
    if needed == 0:
        return
    CensusSnapshot.objects.bulk_create(
        [
            CensusSnapshot(
                ingestion_run=run,
                captured_at=captured_at,
                setor_codigo=f"PAD{idx:03d}",
                setor=f"SETOR SINTETICO PAD {idx:03d}",
                leito=f"PAD-{idx:03d}-01",
                prontuario=f"88{idx:04d}",
                nome=f"PACIENTE SINTETICO PAD {idx:03d}",
                bed_status=BedStatus.OCCUPIED,
            )
            for idx in range(1, needed + 1)
        ]
    )


def _seed_ward_catalog(effective_from_date) -> CapacityCatalogVersion:
    catalog = CapacityCatalogVersion.objects.create(
        effective_from=effective_from_date,
        source_reference="synthetic-s4-catalog",
        source_sha256="b" * 64,
        schema_version="3.0",
        algorithm_version="occupancy-v5",
    )
    specs = [
        ("ENF-4B", "Enfermaria 4B Neurocirurgia", 30, "658", "4 7 - 4B - NEUROCIRURGIA"),
        ("ENF-2B-NEURO", "Enfermaria 2B Neuroclínica", 24, "651", "2 7 - 2B - NEUROCLINICA"),
        ("ENF-1A", "Enfermaria 1A Cirurgia Geral", 36, "640", "1 6 - 1A - CIRURGIA GERAL"),
        ("UTI-NEURO", "UTI Neurológica", 10, "629", "0 T - UTI NEUROLOGICA"),
    ]
    for stable_key, display_name, cap, code, conf_name in specs:
        group = CapacityGroupDefinition.objects.create(
            catalog=catalog,
            stable_key=stable_key,
            display_name=display_name,
            official_capacity=cap,
            calculation_policy=CalculationPolicy.STANDARD,
        )
        CapacitySectorMembership.objects.create(
            catalog=catalog,
            group=group,
            source_code=code,
            configured_source_name=conf_name,
            source_display_name=display_name,
            age_selector=CapacityMembershipSelector.ALL,
        )
    return catalog


def _make_transfer_request(
    *,
    natural_key: str,
    patient_record: str = "7001",
    patient_name: str = "PACIENTE SUGESTAO",
    patient_sex: str = "F",
    specialty_code: str = "NEU",
    accommodation: str = "ENFERMARIA",
    origin_group_key: str = "ENF-1A",
    local_status: str = TransferRequestStatus.PENDING,
    requested_at: datetime | None = None,
) -> TransferRequest:
    now = timezone.now()
    return TransferRequest.objects.create(
        natural_key=natural_key,
        source_status="Pendente",
        requested_at=requested_at or datetime(2026, 12, 25, 9, 0, tzinfo=BAHIA_TZ),
        accommodation=accommodation,
        has_infection=False,
        specialty_code=specialty_code,
        professor="DR SINTETICO",
        origin_unit_name="ENFERMARIA 1A",
        origin_group_key=origin_group_key,
        current_bed="1A01A",
        granted_bed="",
        patient_record=patient_record,
        patient_name=patient_name,
        patient_sex=patient_sex,
        local_status=local_status,
        first_seen_at=now,
        last_seen_at=now,
    )


def test_specialty_ward_mapping_starts_empty_and_admin_manages_synthetic_entries(
    client,
) -> None:
    # R1: SpecialtyWardMapping starts empty without seed migration
    assert SpecialtyWardMapping.objects.count() == 0

    req = _make_transfer_request(
        natural_key="k-s4-unmapped",
        specialty_code="NEU",
        accommodation="ENFERMARIA",
        patient_sex="F",
    )

    viewer = _make_user("viewer_unmapped")
    client.force_login(viewer)
    resp = client.get(
        reverse("bed_management:index"),
        {"tab": "solicitacoes", "mode": MODE_ADULTO},
    )
    assert resp.status_code == 200
    body = resp.content.decode()
    assert req.patient_name in body
    assert "Sem mapeamento de unidade destino" in body

    # Admin allows creating a synthetic SpecialtyWardMapping entry operationally
    staff_admin = _make_user("admin_leitos", is_staff=True, is_superuser=True)
    client.force_login(staff_admin)
    add_url = reverse("admin:bed_management_specialtywardmapping_add")
    add_resp = client.post(
        add_url,
        {
            "specialty_code": "neu",
            "accommodation": "enfermaria",
            "target_group_key": "enf-4b",
            "priority": "1",
            "is_active": "on",
        },
    )
    assert add_resp.status_code == 302
    mapping = SpecialtyWardMapping.objects.get()
    assert mapping.specialty_code == "NEU"
    assert mapping.accommodation == "ENFERMARIA"
    assert mapping.target_group_key == "ENF-4B"


def test_suggestions_select_exact_reserva_interna_and_apply_room_gender_rules(
    client,
) -> None:
    captured_at = datetime(2026, 12, 25, 8, 0, tzinfo=BAHIA_TZ)
    catalog = _seed_ward_catalog(captured_at.date())
    run = _make_accepted_run(captured_at)
    OccupancyMeasurement.objects.create(
        census_run=run,
        catalog=catalog,
        captured_at=captured_at,
        local_date=captured_at.date(),
        algorithm_version="occupancy-v5",
        observed_sector_count=4,
        capacity_covered_sector_count=4,
        calculable_sector_count=4,
        known_capacity=100,
        calculable_capacity=100,
        occupied_for_rate=0,
        exceeded_by=0,
    )

    # Occupants in ENF-4B (658)
    Patient.objects.create(
        patient_source_key="10001",
        name="PACIENTE FEM ROOM1",
        gender="Feminino",
    )
    Patient.objects.create(
        patient_source_key="10002",
        name="PACIENTE MASC ROOM2",
        gender="M",
    )
    Patient.objects.create(
        patient_source_key="10003",
        name="PACIENTE MASC ROOM3",
        gender="Masculino",
    )
    Patient.objects.create(
        patient_source_key="10004",
        name="PACIENTE FEM ROOM3",
        gender="F",
    )
    Patient.objects.create(
        patient_source_key="10005",
        name="PACIENTE SEM GENERO ROOM4",
        gender="",
    )
    # Occupant in ANOTHER sector (651) with same room code 4B01 must NOT interfere
    Patient.objects.create(
        patient_source_key="10006",
        name="PACIENTE MASC OUTRO SETOR",
        gender="M",
    )

    snapshots = [
        # Room 4B01 (658): F occupant -> compatible for F request
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B01A",
            prontuario="10001",
            nome="PACIENTE FEM ROOM1",
            bed_status=BedStatus.OCCUPIED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B01B",
            prontuario="",
            nome="  reserva   interna ",
            bed_status=BedStatus.RESERVED,
        ),
        # Room 4B02 (658): M occupant -> excluded for F request
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B02A",
            prontuario="10002",
            nome="PACIENTE MASC ROOM2",
            bed_status=BedStatus.OCCUPIED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B02B",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        # Room 4B03 (658): mixed M + F -> neutral candidate
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B03A",
            prontuario="10003",
            nome="PACIENTE MASC ROOM3",
            bed_status=BedStatus.OCCUPIED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B03B",
            prontuario="10004",
            nome="PACIENTE FEM ROOM3",
            bed_status=BedStatus.OCCUPIED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B03C",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        # Room 4B04 (658): unidentified occupant -> neutral candidate
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B04A",
            prontuario="10005",
            nome="PACIENTE SEM GENERO ROOM4",
            bed_status=BedStatus.OCCUPIED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B04B",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        # Empty room 4B05A -> neutral candidate
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B05A",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        # Individual/ambiguous code 4B-99 -> neutral candidate
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B-99",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        # Excluded statuses in mapped ward 4B:
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B10A",
            prontuario="",
            nome="DESOCUPADO",
            bed_status=BedStatus.EMPTY,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B11A",
            prontuario="",
            nome="LIMPEZA",
            bed_status=BedStatus.MAINTENANCE,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B12A",
            prontuario="",
            nome="ISOLAMENTO",
            bed_status=BedStatus.ISOLATION,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B13A",
            prontuario="",
            nome="RESERVA",
            bed_status=BedStatus.RESERVED,
        ),
        # Divergent bed (RESERVA INTERNA + occupied) -> excluded
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B14A",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B14A",
            prontuario="99999",
            nome="PACIENTE DIVERGENTE",
            bed_status=BedStatus.OCCUPIED,
        ),
        # Divergent bed (RESERVA INTERNA + DESOCUPADO) -> excluded
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B15A",
            prontuario="",
            nome="RESERVA INTERNA",
            bed_status=BedStatus.RESERVED,
        ),
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="658",
            setor="4B",
            leito="4B15A",
            prontuario="",
            nome="DESOCUPADO",
            bed_status=BedStatus.EMPTY,
        ),
        # Other sector 651 with room code 4B01A occupied by M (must NOT cross-contaminate 658)
        CensusSnapshot(
            ingestion_run=run,
            captured_at=captured_at,
            setor_codigo="651",
            setor="2B",
            leito="4B01A",
            prontuario="10006",
            nome="PACIENTE MASC OUTRO SETOR",
            bed_status=BedStatus.OCCUPIED,
        ),
    ]
    CensusSnapshot.objects.bulk_create(snapshots)
    _pad_sectors_to_minimum(run=run, captured_at=captured_at, existing_sectors=2)

    # Unaccepted newer failed run must be ignored
    failed_newer = IngestionRun.objects.create(
        status="failed",
        intent="census_extraction",
        queued_at=captured_at + timedelta(hours=1),
        processing_started_at=captured_at + timedelta(hours=1),
        finished_at=captured_at + timedelta(hours=1, minutes=2),
    )
    CensusSnapshot.objects.create(
        ingestion_run=failed_newer,
        captured_at=captured_at + timedelta(hours=1),
        setor_codigo="658",
        setor="4B",
        leito="4B99A",
        prontuario="",
        nome="RESERVA INTERNA",
        bed_status=BedStatus.RESERVED,
    )
    _pad_sectors_to_minimum(
        run=failed_newer,
        captured_at=captured_at + timedelta(hours=1),
        existing_sectors=1,
    )

    # Mappings: NEU wildcard -> ENF-4B, NEU+UTI -> UTI-NEURO, inactive -> ENF-1A
    SpecialtyWardMapping.objects.create(
        specialty_code="NEU",
        accommodation="",
        target_group_key="ENF-4B",
        priority=1,
        is_active=True,
    )
    SpecialtyWardMapping.objects.create(
        specialty_code="NEU",
        accommodation="UTI",
        target_group_key="UTI-NEURO",
        priority=1,
        is_active=True,
    )
    SpecialtyWardMapping.objects.create(
        specialty_code="NEU",
        accommodation="",
        target_group_key="ENF-1A",
        priority=2,
        is_active=False,
    )

    census_available, reserva_beds = load_census_reserva_interna_beds()
    assert census_available is True
    assert {b.bed for b in reserva_beds} == {
        "4B01B",
        "4B02B",
        "4B03C",
        "4B04B",
        "4B05A",
        "4B-99",
    }

    req_f = _make_transfer_request(
        natural_key="k-s4-f",
        patient_record="7101",
        patient_name="MARIA NEURO",
        patient_sex="F",
        specialty_code="NEU",
        accommodation="ENFERMARIA",
    )
    req_unmapped = _make_transfer_request(
        natural_key="k-s4-unm",
        patient_record="7102",
        patient_name="JOAO SEM MAPA",
        patient_sex="M",
        specialty_code="ORTO",
        accommodation="ENFERMARIA",
    )

    viewer = _make_user("viewer_s4")
    client.force_login(viewer)
    resp = client.get(
        reverse("bed_management:index"),
        {"tab": "solicitacoes", "mode": MODE_ADULTO},
    )
    assert resp.status_code == 200
    body = resp.content.decode()

    assert f'data-testid="transfer-suggestions-{req_f.pk}"' in body
    for expected_bed in ("4B01B", "4B03C", "4B04B", "4B05A", "4B-99"):
        assert f'data-testid="suggestion-bed-{req_f.pk}-{expected_bed}"' in body
    # Opposite-sex room excluded
    assert f'data-testid="suggestion-bed-{req_f.pk}-4B02B"' not in body
    # Non-RESERVA-INTERNA and divergent beds excluded
    for excluded_bed in ("4B10A", "4B11A", "4B12A", "4B13A", "4B14A", "4B15A", "4B99A"):
        assert excluded_bed not in body

    # Distinguishes confirmed same-gender vs neutral in UI
    assert "Compatível (quarto feminino)" in body
    assert "Gênero do quarto não determinado / livre" in body
    assert GENDER_COMPATIBLE != GENDER_NEUTRAL

    # Unmapped specialty displays explicit notice
    assert f'data-testid="transfer-no-mapping-{req_unmapped.pk}"' in body
    assert "Sem mapeamento de unidade destino" in body


def test_suggestions_query_budget_constant_with_many_requests_and_beds(client) -> None:
    captured_at = datetime(2026, 12, 25, 10, 0, tzinfo=BAHIA_TZ)
    catalog = _seed_ward_catalog(captured_at.date())
    run = _make_accepted_run(captured_at)
    OccupancyMeasurement.objects.create(
        census_run=run,
        catalog=catalog,
        captured_at=captured_at,
        local_date=captured_at.date(),
        algorithm_version="occupancy-v5",
        observed_sector_count=2,
        capacity_covered_sector_count=2,
        calculable_sector_count=2,
        known_capacity=54,
        calculable_capacity=54,
        occupied_for_rate=0,
        exceeded_by=0,
    )

    SpecialtyWardMapping.objects.create(
        specialty_code="NEU",
        accommodation="ENFERMARIA",
        target_group_key="ENF-4B",
    )

    Patient.objects.create(patient_source_key="91001", name="PAC M", gender="M")
    Patient.objects.create(patient_source_key="91002", name="PAC F", gender="F")

    CensusSnapshot.objects.bulk_create(
        [
            CensusSnapshot(
                ingestion_run=run,
                captured_at=captured_at,
                setor_codigo="658",
                setor="4B",
                leito="4B01A",
                prontuario="91001",
                nome="PAC M",
                bed_status=BedStatus.OCCUPIED,
            ),
            CensusSnapshot(
                ingestion_run=run,
                captured_at=captured_at,
                setor_codigo="658",
                setor="4B",
                leito="4B01B",
                prontuario="",
                nome="RESERVA INTERNA",
                bed_status=BedStatus.RESERVED,
            ),
            CensusSnapshot(
                ingestion_run=run,
                captured_at=captured_at,
                setor_codigo="658",
                setor="4B",
                leito="4B02A",
                prontuario="91002",
                nome="PAC F",
                bed_status=BedStatus.OCCUPIED,
            ),
            CensusSnapshot(
                ingestion_run=run,
                captured_at=captured_at,
                setor_codigo="658",
                setor="4B",
                leito="4B02B",
                prontuario="",
                nome="RESERVA INTERNA",
                bed_status=BedStatus.RESERVED,
            ),
        ]
    )
    _pad_sectors_to_minimum(run=run, captured_at=captured_at, existing_sectors=1)

    _make_transfer_request(
        natural_key="k-qbudget-0",
        patient_record="8000",
        patient_name="PACIENTE BUDGET 0",
        patient_sex="F",
        specialty_code="NEU",
    )

    viewer = _make_user("viewer_qbudget")
    client.force_login(viewer)
    url = reverse("bed_management:index")

    with CaptureQueriesContext(connection) as small_ctx:
        resp_small = client.get(url, {"tab": "solicitacoes", "mode": MODE_ADULTO})
    assert resp_small.status_code == 200

    for idx in range(1, 20):
        _make_transfer_request(
            natural_key=f"k-qbudget-{idx}",
            patient_record=str(8000 + idx),
            patient_name=f"PACIENTE BUDGET {idx}",
            patient_sex="F" if idx % 2 == 0 else "M",
            specialty_code="NEU",
            requested_at=datetime(2026, 12, 25, 10, 0, tzinfo=BAHIA_TZ)
            + timedelta(minutes=idx),
        )

    with CaptureQueriesContext(connection) as large_ctx:
        resp_large = client.get(url, {"tab": "solicitacoes", "mode": MODE_ADULTO})
    assert resp_large.status_code == 200
    assert len(large_ctx) == len(small_ctx)
