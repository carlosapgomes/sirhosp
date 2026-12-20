"""PEND-S3: aggregate resolver, filters, first unit and indicators.

Covers R1 (single conservative cut, equivalent repetitions, ambiguous
exclusions), R2 (combinable filters before grouping, exact open time),
R3 (episode first unit) and R5 (hospital indicators on the same cut).

Failing-before: ``apps/pending_items/queries.py`` does not exist yet and
``/pendencias/`` is unresolvable, so importing this module fails until
the slice is implemented. All fixtures are synthetic.

Time control: query functions receive an explicit ``now``; item
timestamps are rewritten deterministically after creation.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.http import QueryDict
from django.test.utils import CaptureQueriesContext

from apps.census.models import (
    BedStatus,
    CensusSnapshot,
    PatientMovement,
    Specialty,
)
from apps.patients.models import Admission, Patient
from apps.pending_items.models import (
    OUTRO_SLUG,
    STATUS_ACTIVE,
    STATUS_CLOSED_UNRESOLVED,
    STATUS_RESOLVED,
    PendingItem,
    PendingItemCategory,
    PendingItemType,
)
from apps.pending_items.queries import (
    CUT_ABSENT,
    CUT_AMBIGUOUS_IDENTITY,
    CUT_AMBIGUOUS_OCCUPATION,
    CUT_MULTIPLE_OPEN,
    CUT_NO_OPEN_ADMISSION,
    CUT_OK,
    FIRST_UNIT_UNKNOWN,
    AggregateFilters,
    aggregate_options,
    apply_aggregate_filters,
    apply_time_bounds,
    base_current_items,
    classify_patient,
    group_by_patient,
    hospital_indicators,
    open_duration,
    parse_aggregate_filters,
    resolve_current_cut,
    resolve_first_units,
    resolve_patient_detail,
    resolve_specialty,
    sort_aggregate_items,
    sort_patient_groups,
    specialty_labels,
)

TZ = ZoneInfo("America/Bahia")
NOW = datetime(2026, 6, 20, 12, 0, 0, tzinfo=TZ)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ)


def _params(query: str = "") -> QueryDict:
    return QueryDict(query)


def _make_patient(key: str, source_system: str = "tasy") -> Patient:
    return Patient.objects.create(
        patient_source_key=key,
        source_system=source_system,
        name=f"PACIENTE SINTETICO {key}",
    )


def _make_admission(
    patient: Patient,
    key: str,
    start: str | None = "2026-06-01T08:00:00",
    end: str | None = None,
) -> Admission:
    return Admission.objects.create(
        patient=patient,
        source_system="tasy",
        source_admission_key=key,
        admission_date=_dt(start) if start else None,
        discharge_date=_dt(end) if end else None,
    )


def _make_census_row(
    prontuario: str,
    *,
    setor: str = "CLINICA MEDICA",
    leito: str = "L01",
    especialidade: str = "",
    captured_at: str = "2026-06-10T08:00:00",
    data_internacao: str = "",
    tempo_internacao: int | None = None,
) -> CensusSnapshot:
    return CensusSnapshot.objects.create(
        captured_at=_dt(captured_at),
        setor=setor,
        leito=leito,
        prontuario=prontuario,
        nome="PACIENTE SINTETICO",
        especialidade=especialidade,
        data_internacao=data_internacao,
        bed_status=BedStatus.OCCUPIED,
        tempo_internacao=tempo_internacao,
    )


def _outro() -> PendingItemType:
    return PendingItemType.objects.get(slug=OUTRO_SLUG)


def _custom_type(slug: str = "q-extra") -> PendingItemType:
    """Create a synthetic catalog type inside the fallback category."""
    return PendingItemType.objects.create(
        slug=slug,
        name=f"Extra {slug}",
        category=PendingItemCategory.objects.get(slug="outras-pendencias"),
        profile="registro-simples",
        requires_description=False,
    )


def _make_user(username: str) -> User:
    return User.objects.create_user(username=username, password="x")


def _make_item(
    admission: Admission,
    *,
    description: str = "pendencia sintetica",
    status: str = STATUS_ACTIVE,
    item_type: PendingItemType | None = None,
    created_by: User | None = None,
    updated_by: User | None = None,
    is_system_updated: bool = False,
    created_at: datetime | None = None,
    finalized_at: datetime | None = None,
) -> PendingItem:
    item = PendingItem.objects.create(
        admission=admission,
        item_type=item_type or _outro(),
        description=description,
        status=status,
        version=1,
        finalized_at=finalized_at,
        created_by=created_by,
        created_by_name=created_by.username if created_by else "",
        updated_by=updated_by,
        updated_by_name=(
            "Sistema"
            if is_system_updated
            else (updated_by.username if updated_by else "")
        ),
        is_system_updated=is_system_updated,
    )
    if created_at is not None:
        PendingItem.objects.filter(pk=item.pk).update(created_at=created_at)
        item.refresh_from_db()
    return item


def _make_movement(
    patient: Patient,
    *,
    admission: Admission | None,
    sector: str,
    movement_date: str,
    sequence: int = 0,
) -> PatientMovement:
    day = datetime.strptime(movement_date, "%Y-%m-%d").date()
    return PatientMovement.objects.create(
        patient=patient,
        admission=admission,
        movement_date=day,
        sector=sector,
        sequence=sequence,
        first_seen_at=_dt("2026-06-01T08:00:00"),
        last_seen_at=_dt("2026-06-01T08:00:00"),
    )


def _filtered_descriptions(
    query: str = "", *, now: datetime = NOW
) -> list[str]:
    """Descriptions surviving the full pre-grouping pipeline."""
    cut = resolve_current_cut()
    filters, error = parse_aggregate_filters(_params(query))
    assert error is None
    items = apply_time_bounds(
        list(apply_aggregate_filters(base_current_items(cut), cut, filters)),
        filters,
        now,
    )
    return sorted(item.description for item in items)


@pytest.mark.django_db
class TestResolveCurrentCut:
    def test_no_census_returns_empty_cut(self, db: object) -> None:
        cut = resolve_current_cut()
        assert cut.captured_at is None
        assert cut.occupations == {}
        assert list(base_current_items(cut)) == []

    def test_single_valid_patient_maps_to_open_admission(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_CUT1")
        admission = _make_admission(patient, "ADM_Q_CUT1")
        _make_census_row(
            "P_Q_CUT1", setor="UTI", leito="U01", especialidade="CIV"
        )
        cut = resolve_current_cut()
        assert cut.captured_at == _dt("2026-06-10T08:00:00")
        assert list(cut.occupations) == [admission.pk]
        occ = cut.occupations[admission.pk]
        assert occ.patient_id == patient.pk
        assert occ.prontuario == "P_Q_CUT1"
        assert occ.patient_name == patient.name
        assert occ.setor == "UTI"
        assert occ.leito == "U01"
        assert occ.especialidade == "CIV"

    def test_equivalent_repetition_counts_once(self, db: object) -> None:
        patient = _make_patient("P_Q_CUT2")
        admission = _make_admission(patient, "ADM_Q_CUT2")
        _make_census_row("P_Q_CUT2", setor="UTI", leito="U01")
        _make_census_row("P_Q_CUT2", setor="UTI", leito="U01")
        _make_item(admission, description="unica")
        cut = resolve_current_cut()
        assert list(cut.occupations) == [admission.pk]
        assert _filtered_descriptions() == ["unica"]

    def test_conflicting_beds_are_excluded(self, db: object) -> None:
        patient = _make_patient("P_Q_CUT3")
        admission = _make_admission(patient, "ADM_Q_CUT3")
        _make_census_row("P_Q_CUT3", setor="UTI", leito="U01")
        _make_census_row("P_Q_CUT3", setor="ENFERMARIA", leito="E02")
        _make_item(admission, description="conflitante")
        cut = resolve_current_cut()
        assert cut.occupations == {}
        assert _filtered_descriptions() == []

    def test_ambiguous_identity_is_excluded(self, db: object) -> None:
        patient = _make_patient("P_Q_CUT4")
        _make_patient("P_Q_CUT4", source_system="legacy")
        admission = _make_admission(patient, "ADM_Q_CUT4")
        _make_census_row("P_Q_CUT4")
        _make_item(admission, description="identidade ambigua")
        assert resolve_current_cut().occupations == {}
        assert _filtered_descriptions() == []

    def test_two_open_admissions_are_excluded(self, db: object) -> None:
        patient = _make_patient("P_Q_CUT5")
        first = _make_admission(patient, "ADM_Q_CUT5_A")
        _make_admission(patient, "ADM_Q_CUT5_B")
        _make_census_row("P_Q_CUT5")
        _make_item(first, description="duas abertas")
        assert resolve_current_cut().occupations == {}
        assert _filtered_descriptions() == []

    def test_residual_presence_after_confirmed_exit_is_excluded(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_CUT6")
        admission = _make_admission(
            patient, "ADM_Q_CUT6", end="2026-06-09T10:00:00"
        )
        _make_census_row("P_Q_CUT6")
        _make_item(admission, description="residual")
        assert resolve_current_cut().occupations == {}
        assert _filtered_descriptions() == []

    def test_previous_episode_items_never_enter(self, db: object) -> None:
        patient = _make_patient("P_Q_CUT7")
        current = _make_admission(patient, "ADM_Q_CUT7_NEW")
        old = _make_admission(
            patient, "ADM_Q_CUT7_OLD", end="2026-05-02T10:00:00"
        )
        _make_census_row("P_Q_CUT7")
        _make_item(current, description="episodio atual")
        _make_item(old, description="episodio antigo")
        assert _filtered_descriptions() == ["episodio atual"]
        assert _filtered_descriptions("status=all") == ["episodio atual"]

    def test_older_photo_and_vacant_rows_are_ignored(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_CUT8")
        admission = _make_admission(patient, "ADM_Q_CUT8")
        _make_census_row("P_Q_CUT8", captured_at="2026-06-09T08:00:00")
        _make_census_row(
            "OUTRO_SINTETICO", setor="UTI", leito="U09",
            captured_at="2026-06-10T08:00:00",
        )
        CensusSnapshot.objects.create(
            captured_at=_dt("2026-06-10T08:00:00"),
            setor="CLINICA MEDICA",
            leito="L99",
            prontuario="P_Q_CUT8",
            nome="DESOCUPADO",
            bed_status=BedStatus.EMPTY,
        )
        _make_item(admission, description="fora da foto atual")
        cut = resolve_current_cut()
        assert cut.captured_at == _dt("2026-06-10T08:00:00")
        assert cut.occupations == {}
        assert _filtered_descriptions() == []

    def test_merged_admission_is_hidden(self, db: object) -> None:
        patient = _make_patient("P_Q_CUT9")
        canonical = _make_admission(patient, "ADM_Q_CUT9_CAN")
        duplicate = _make_admission(patient, "ADM_Q_CUT9_DUP")
        duplicate.merged_into = canonical
        duplicate.save(update_fields=["merged_into"])
        canonical.discharge_date = _dt("2026-06-09T10:00:00")
        canonical.save(update_fields=["discharge_date"])
        _make_census_row("P_Q_CUT9")
        _make_item(canonical, description="unificada fechada")
        assert resolve_current_cut().occupations == {}

    def test_two_open_admissions_disambiguated_by_unique_census_date(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_DISAMB1")
        older = _make_admission(
            patient, "ADM_Q_DISAMB1_OLD", start="2026-04-15T08:00:00"
        )
        newer = _make_admission(
            patient, "ADM_Q_DISAMB1_NEW", start="2026-06-10T08:00:00"
        )
        _make_census_row("P_Q_DISAMB1", data_internacao="10/06/2026")
        _make_item(older, description="antiga sombreada")
        _make_item(newer, description="atual desambiguada")
        cut = resolve_current_cut()
        assert list(cut.occupations) == [newer.pk]
        assert _filtered_descriptions() == ["atual desambiguada"]

    def test_disambiguation_uses_america_bahia_local_date(
        self, db: object
    ) -> None:
        utc = ZoneInfo("UTC")
        patient = _make_patient("P_Q_DISAMB_TZ")
        _make_admission(
            patient, "ADM_Q_DISAMB_TZ_OLD", start="2026-04-15T08:00:00"
        )
        # 2026-06-10T01:30:00Z is 2026-06-09T22:30:00 in America/Bahia.
        newer = Admission.objects.create(
            patient=patient,
            source_system="tasy",
            source_admission_key="ADM_Q_DISAMB_TZ_NEW",
            admission_date=datetime(2026, 6, 10, 1, 30, tzinfo=utc),
        )
        _make_census_row("P_Q_DISAMB_TZ", data_internacao="09/06/2026")
        _make_item(newer, description="fuso bahia")
        cut = resolve_current_cut()
        assert list(cut.occupations) == [newer.pk]

    def test_disambiguation_fails_closed_on_same_day_malformed_or_conflict(
        self, db: object
    ) -> None:
        p_same = _make_patient("P_Q_DISAMB_SAME")
        _make_admission(p_same, "ADM_SAME_A", start="2026-06-10T08:00:00")
        _make_admission(p_same, "ADM_SAME_B", start="2026-06-10T18:00:00")
        _make_census_row("P_Q_DISAMB_SAME", data_internacao="10/06/2026")

        p_bad = _make_patient("P_Q_DISAMB_BAD")
        _make_admission(p_bad, "ADM_BAD_A", start="2026-04-15T08:00:00")
        _make_admission(p_bad, "ADM_BAD_B", start="2026-06-10T08:00:00")
        _make_census_row("P_Q_DISAMB_BAD", data_internacao="2026-06-10")

        p_conf = _make_patient("P_Q_DISAMB_CONF")
        _make_admission(p_conf, "ADM_CONF_A", start="2026-04-15T08:00:00")
        _make_admission(p_conf, "ADM_CONF_B", start="2026-06-10T08:00:00")
        _make_census_row("P_Q_DISAMB_CONF", data_internacao="15/04/2026")
        _make_census_row("P_Q_DISAMB_CONF", data_internacao="10/06/2026")

        p_dup_ok = _make_patient("P_Q_DISAMB_DUP_OK")
        _make_admission(p_dup_ok, "ADM_DUP_OK_A", start="2026-04-15T08:00:00")
        dup_ok_new = _make_admission(
            p_dup_ok, "ADM_DUP_OK_B", start="2026-06-10T08:00:00"
        )
        _make_census_row("P_Q_DISAMB_DUP_OK", data_internacao="10/06/2026")
        _make_census_row("P_Q_DISAMB_DUP_OK", data_internacao="10/06/2026")

        cut = resolve_current_cut()
        assert list(cut.occupations) == [dup_ok_new.pk]

    def test_resolve_patient_detail_populates_dates_and_conflicts(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_DETAIL")
        older = _make_admission(
            patient, "ADM_DETAIL_A", start="2026-04-15T08:00:00"
        )
        newer = _make_admission(
            patient, "ADM_DETAIL_B", start="2026-06-10T08:00:00"
        )
        _make_census_row("P_Q_DETAIL", data_internacao="10/06/2026")
        detail = resolve_patient_detail("P_Q_DETAIL")
        assert detail.census_admission_date == date(2026, 6, 10)
        assert detail.open_admission_dates == {
            older.pk: date(2026, 4, 15),
            newer.pk: date(2026, 6, 10),
        }

        _make_census_row("P_Q_DETAIL", data_internacao="")
        conflicting = resolve_patient_detail("P_Q_DETAIL")
        assert conflicting.census_admission_date is None


class TestClassifyPatient:
    def test_no_open_admission_returns_cut_no_open_admission(self) -> None:
        outcome = classify_patient(
            cells={("UTI", "U01")},
            identity_rows=[(10, "PACIENTE SINTETICO")],
            open_ids=[],
        )
        assert outcome.status == CUT_NO_OPEN_ADMISSION
        assert outcome.patient_id == 10
        assert outcome.open_admission_id is None
        assert outcome.occupation is None

    def test_legacy_multiple_open_without_dates_fails_closed(self) -> None:
        outcome = classify_patient(
            cells={("UTI", "U01")},
            identity_rows=[(10, "PACIENTE SINTETICO")],
            open_ids=[1, 2],
        )
        assert outcome.status == CUT_MULTIPLE_OPEN
        assert outcome.patient_id == 10
        assert outcome.open_admission_id is None

    def test_multiple_open_disambiguates_unique_date_match(self) -> None:
        outcome = classify_patient(
            cells={("UTI", "U01")},
            identity_rows=[(10, "PACIENTE SINTETICO")],
            open_ids=[1, 2],
            census_admission_date=date(2026, 6, 10),
            open_admission_dates={
                1: date(2026, 4, 15),
                2: date(2026, 6, 10),
            },
        )
        assert outcome.status == CUT_OK
        assert outcome.patient_id == 10
        assert outcome.open_admission_id == 2
        assert outcome.occupation == ("UTI", "U01")

    def test_multiple_open_fails_closed_on_zero_or_two_matches(self) -> None:
        zero_match = classify_patient(
            cells={("UTI", "U01")},
            identity_rows=[(10, "PACIENTE SINTETICO")],
            open_ids=[1, 2],
            census_admission_date=date(2026, 6, 11),
            open_admission_dates={
                1: date(2026, 4, 15),
                2: date(2026, 6, 10),
            },
        )
        assert zero_match.status == CUT_MULTIPLE_OPEN

        two_matches = classify_patient(
            cells={("UTI", "U01")},
            identity_rows=[(10, "PACIENTE SINTETICO")],
            open_ids=[1, 2],
            census_admission_date=date(2026, 6, 10),
            open_admission_dates={
                1: date(2026, 6, 10),
                2: date(2026, 6, 10),
            },
        )
        assert two_matches.status == CUT_MULTIPLE_OPEN

        null_census = classify_patient(
            cells={("UTI", "U01")},
            identity_rows=[(10, "PACIENTE SINTETICO")],
            open_ids=[1, 2],
            census_admission_date=None,
            open_admission_dates={
                1: date(2026, 4, 15),
                2: date(2026, 6, 10),
            },
        )
        assert null_census.status == CUT_MULTIPLE_OPEN
        assert CUT_ABSENT == "absent"
        assert CUT_AMBIGUOUS_IDENTITY == "ambiguous_identity"
        assert CUT_AMBIGUOUS_OCCUPATION == "ambiguous_occupation"


@pytest.mark.django_db
class TestAggregateFilters:
    def _two_patient_scene(self) -> tuple[User, User]:
        author = _make_user("q_author")
        other = _make_user("q_other")
        first = _make_patient("P_Q_F1")
        adm_first = _make_admission(first, "ADM_Q_F1")
        _make_census_row("P_Q_F1", setor="UTI", leito="U01")
        second = _make_patient("P_Q_F2")
        adm_second = _make_admission(second, "ADM_Q_F2")
        _make_census_row("P_Q_F2", setor="ENFERMARIA", leito="E02")
        _make_item(
            adm_first, description="alvo", created_by=author,
            updated_by=author,
        )
        _make_item(
            adm_first, description="outro criador", created_by=other,
            updated_by=other,
        )
        _make_item(
            adm_second, description="outro setor", created_by=author,
            updated_by=author,
        )
        return author, other

    def test_default_status_is_active(self, db: object) -> None:
        patient = _make_patient("P_Q_F3")
        admission = _make_admission(patient, "ADM_Q_F3")
        _make_census_row("P_Q_F3")
        _make_item(admission, description="ativa")
        _make_item(
            admission, description="resolvida", status=STATUS_RESOLVED,
            finalized_at=_dt("2026-06-11T10:00:00"),
        )
        _make_item(
            admission, description="encerrada",
            status=STATUS_CLOSED_UNRESOLVED,
            finalized_at=_dt("2026-06-11T10:00:00"),
        )
        filters, error = parse_aggregate_filters(_params(""))
        assert error is None
        assert filters.status == STATUS_ACTIVE
        assert _filtered_descriptions() == ["ativa"]
        assert _filtered_descriptions("status=resolved") == ["resolvida"]
        assert _filtered_descriptions("status=closed_unresolved") == [
            "encerrada"
        ]
        assert _filtered_descriptions("status=all") == [
            "ativa", "encerrada", "resolvida",
        ]

    def test_combined_filters_apply_before_grouping(
        self, db: object
    ) -> None:
        author, _other = self._two_patient_scene()
        extra_type = _custom_type()
        patient = Patient.objects.get(patient_source_key="P_Q_F1")
        admission = Admission.objects.get(
            patient=patient, discharge_date__isnull=True
        )
        _make_item(
            admission, description="tipo diferente", item_type=extra_type,
            created_by=author, updated_by=author,
        )
        query = (
            f"status=active&unidade=UTI&tipo={_outro().pk}"
            f"&criador={author.pk}"
        )
        assert _filtered_descriptions(query) == ["alvo"]
        cut = resolve_current_cut()
        filters, error = parse_aggregate_filters(_params(query))
        assert error is None
        items = list(
            apply_aggregate_filters(base_current_items(cut), cut, filters)
        )
        assert {item.description for item in items} == {"alvo"}
        groups = group_by_patient(items, cut)
        assert len(groups) == 1
        assert groups[0].occupation.prontuario == "P_Q_F1"
        assert [item.description for item in groups[0].items] == ["alvo"]

    def test_creator_and_updater_are_independent(
        self, db: object
    ) -> None:
        author, other = self._two_patient_scene()
        assert _filtered_descriptions(f"criador={author.pk}") == [
            "alvo", "outro setor",
        ]
        assert _filtered_descriptions(f"atualizador={other.pk}") == [
            "outro criador",
        ]
        assert _filtered_descriptions(
            f"criador={other.pk}&atualizador={other.pk}"
        ) == ["outro criador"]

    def test_system_updater_option(self, db: object) -> None:
        author, _other = self._two_patient_scene()
        patient = Patient.objects.get(patient_source_key="P_Q_F1")
        admission = Admission.objects.get(
            patient=patient, discharge_date__isnull=True
        )
        _make_item(
            admission, description="encerrada pelo sistema",
            status=STATUS_CLOSED_UNRESOLVED,
            finalized_at=_dt("2026-06-11T10:00:00"),
            created_by=author, is_system_updated=True,
        )
        assert _filtered_descriptions(
            "status=all&atualizador=system"
        ) == ["encerrada pelo sistema"]
        assert _filtered_descriptions(
            f"status=all&atualizador={author.pk}"
        ) == ["alvo", "outro setor"]

    def test_open_time_active_until_now_finalized_until_transition(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_F4")
        admission = _make_admission(patient, "ADM_Q_F4")
        _make_census_row("P_Q_F4")
        active = _make_item(
            admission, description="ativa dez dias",
            created_at=NOW - timedelta(days=10),
        )
        finalized = _make_item(
            admission, description="finalizada sete dias",
            status=STATUS_RESOLVED,
            created_at=NOW - timedelta(days=10),
            finalized_at=NOW - timedelta(days=3),
        )
        assert open_duration(active, NOW) == timedelta(days=10)
        assert open_duration(finalized, NOW) == timedelta(days=7)

    def test_time_bounds_compare_exactly_without_rounding(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_F5")
        admission = _make_admission(patient, "ADM_Q_F5")
        _make_census_row("P_Q_F5")
        _make_item(
            admission, description="quase dois dias",
            created_at=NOW - timedelta(days=1, hours=21, minutes=36),
        )
        assert _filtered_descriptions("min_dias=2") == []
        assert _filtered_descriptions("max_dias=2") == ["quase dois dias"]
        assert _filtered_descriptions("min_dias=1&max_dias=2") == [
            "quase dois dias"
        ]

    def test_time_bounds_use_finalized_transition(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_F6")
        admission = _make_admission(patient, "ADM_Q_F6")
        _make_census_row("P_Q_F6")
        _make_item(
            admission, description="sete dias exatos",
            status=STATUS_RESOLVED,
            created_at=NOW - timedelta(days=10),
            finalized_at=NOW - timedelta(days=3),
        )
        assert _filtered_descriptions(
            "status=all&min_dias=8"
        ) == []
        assert _filtered_descriptions(
            "status=all&max_dias=7"
        ) == ["sete dias exatos"]

    def test_negative_bound_is_rejected(self, db: object) -> None:
        _filters, error = parse_aggregate_filters(_params("min_dias=-1"))
        assert error is not None
        assert "negativ" in error

    def test_non_numeric_bound_is_rejected(self, db: object) -> None:
        _filters, error = parse_aggregate_filters(_params("max_dias=abc"))
        assert error is not None

    def test_inverted_bounds_are_rejected(self, db: object) -> None:
        _filters, error = parse_aggregate_filters(
            _params("min_dias=5&max_dias=2")
        )
        assert error is not None
        assert "nimo" in error and "ximo" in error

    def test_unparseable_id_filter_voids_result(self, db: object) -> None:
        patient = _make_patient("P_Q_F7")
        admission = _make_admission(patient, "ADM_Q_F7")
        _make_census_row("P_Q_F7")
        _make_item(admission, description="visivel")
        assert _filtered_descriptions() == ["visivel"]
        assert _filtered_descriptions("tipo=abc") == []
        assert _filtered_descriptions("criador=xyz") == []
        assert _filtered_descriptions("atualizador=??") == []

    def test_unknown_view_status_ordering_fall_back(
        self, db: object
    ) -> None:
        filters, error = parse_aggregate_filters(
            _params("view=bogus&status=bogus&ordenar=bogus")
        )
        assert error is None
        assert filters.view == "patients"
        assert filters.status == STATUS_ACTIVE
        assert filters.ordering == ""
        assert isinstance(filters, AggregateFilters)


@pytest.mark.django_db
class TestCategoryFilter:
    """STRUCT-PEND-S3 R3: category restricts before grouping/pagination.

    The two RNM catalog entries share the visible name, so only the
    category tells them apart; category and type combine as an
    intersection, an incompatible pair stays empty instead of being
    ignored, and unusable ids never break the cut.
    """

    def _rnm_scene(self) -> tuple[PendingItemType, PendingItemType]:
        imagem_rnm = PendingItemType.objects.get(slug="imagem-rnm")
        chd_rnm = PendingItemType.objects.get(slug="chd-rnm")
        patient = _make_patient("P_Q_CAT1")
        admission = _make_admission(patient, "ADM_Q_CAT1")
        _make_census_row("P_Q_CAT1")
        _make_item(admission, description="rnm imagem", item_type=imagem_rnm)
        _make_item(admission, description="rnm chd", item_type=chd_rnm)
        return imagem_rnm, chd_rnm

    def test_category_restricts_repeated_type_names(
        self, db: object
    ) -> None:
        imagem_rnm, chd_rnm = self._rnm_scene()
        assert imagem_rnm.name == chd_rnm.name == "RNM"
        assert imagem_rnm.category_id != chd_rnm.category_id
        assert _filtered_descriptions(
            f"categoria={chd_rnm.category_id}"
        ) == ["rnm chd"]
        assert _filtered_descriptions(
            f"categoria={imagem_rnm.category_id}"
        ) == ["rnm imagem"]

    def test_category_and_type_are_an_intersection(
        self, db: object
    ) -> None:
        imagem_rnm, chd_rnm = self._rnm_scene()
        assert _filtered_descriptions(
            f"categoria={chd_rnm.category_id}&tipo={imagem_rnm.pk}"
        ) == []
        assert _filtered_descriptions(
            f"categoria={chd_rnm.category_id}&tipo={chd_rnm.pk}"
        ) == ["rnm chd"]

    def test_unusable_category_ids_stay_safe_and_void(
        self, db: object
    ) -> None:
        imagem_rnm, chd_rnm = self._rnm_scene()
        filters, error = parse_aggregate_filters(_params(""))
        assert error is None
        assert filters.category_id is None
        voided, void_error = parse_aggregate_filters(
            _params("categoria=abc")
        )
        assert void_error is None
        assert voided.void is True
        assert _filtered_descriptions("categoria=abc") == []
        missing = chd_rnm.category_id + 10_000
        assert not PendingItemCategory.objects.filter(pk=missing).exists()
        assert _filtered_descriptions(f"categoria={missing}") == []
        assert _filtered_descriptions(
            f"categoria={imagem_rnm.category_id}"
        ) == ["rnm imagem"]

    def test_category_applies_before_grouping(self, db: object) -> None:
        imagem_rnm, chd_rnm = self._rnm_scene()
        second = _make_patient("P_Q_CAT2")
        admission_second = _make_admission(second, "ADM_Q_CAT2")
        _make_census_row("P_Q_CAT2", setor="UTI", leito="U02")
        _make_item(
            admission_second, description="rnm imagem so", item_type=imagem_rnm
        )
        cut = resolve_current_cut()
        filters, error = parse_aggregate_filters(
            _params(f"categoria={chd_rnm.category_id}")
        )
        assert error is None
        items = list(
            apply_aggregate_filters(base_current_items(cut), cut, filters)
        )
        groups = group_by_patient(items, cut)
        assert len(groups) == 1
        assert groups[0].occupation.prontuario == "P_Q_CAT1"
        assert [item.description for item in groups[0].items] == ["rnm chd"]

    def test_category_never_widens_the_conservative_cut(
        self, db: object
    ) -> None:
        imagem_rnm, chd_rnm = self._rnm_scene()
        ambiguous = _make_patient("P_Q_CAT3")
        ambiguous_admission = _make_admission(ambiguous, "ADM_Q_CAT3")
        _make_census_row("P_Q_CAT3", setor="UTI", leito="U03")
        _make_census_row("P_Q_CAT3", setor="ENF", leito="E03")
        _make_item(
            ambiguous_admission,
            description="rnm chd ambiguo",
            item_type=chd_rnm,
        )
        assert _filtered_descriptions() == ["rnm chd", "rnm imagem"]
        assert _filtered_descriptions(
            f"categoria={chd_rnm.category_id}"
        ) == ["rnm chd"]


@pytest.mark.django_db
class TestFirstUnit:
    def test_fk_movement_inside_interval_is_first(self, db: object) -> None:
        patient = _make_patient("P_Q_U1")
        admission = _make_admission(patient, "ADM_Q_U1")
        _make_movement(
            patient, admission=admission, sector="UTI GERAL",
            movement_date="2026-06-02",
        )
        _make_movement(
            patient, admission=admission, sector="ENFERMARIA 1",
            movement_date="2026-06-05",
        )
        assert resolve_first_units([admission.pk]) == {
            admission.pk: "UTI GERAL"
        }

    def test_fk_movement_outside_interval_is_ignored(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U2")
        admission = _make_admission(patient, "ADM_Q_U2")
        _make_movement(
            patient, admission=admission, sector="SETOR ANTIGO",
            movement_date="2026-05-01",
        )
        assert resolve_first_units([admission.pk]) == {
            admission.pk: FIRST_UNIT_UNKNOWN
        }

    def test_fk_less_movement_with_unique_interval_is_used(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U3")
        current = _make_admission(patient, "ADM_Q_U3_NEW")
        _make_admission(
            patient, "ADM_Q_U3_OLD", start="2026-04-01T08:00:00",
            end="2026-04-10T10:00:00",
        )
        _make_movement(
            patient, admission=None, sector="CLINICA MEDICA",
            movement_date="2026-06-03",
        )
        assert resolve_first_units([current.pk]) == {
            current.pk: "CLINICA MEDICA"
        }

    def test_overlapping_episodes_leave_fk_less_unknown(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U4")
        current = _make_admission(
            patient, "ADM_Q_U4_NEW", start="2026-06-05T08:00:00"
        )
        _make_admission(
            patient, "ADM_Q_U4_OLD", start="2026-06-01T08:00:00",
            end="2026-06-10T10:00:00",
        )
        _make_movement(
            patient, admission=None, sector="AMBIGUO",
            movement_date="2026-06-07",
        )
        assert resolve_first_units([current.pk]) == {
            current.pk: FIRST_UNIT_UNKNOWN
        }

    def test_same_day_readmission_leaves_fk_less_unknown(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U5")
        current = _make_admission(
            patient, "ADM_Q_U5_NEW", start="2026-06-10T15:00:00"
        )
        _make_admission(
            patient, "ADM_Q_U5_OLD", start="2026-06-01T08:00:00",
            end="2026-06-10T10:00:00",
        )
        _make_movement(
            patient, admission=None, sector="MESMO DIA",
            movement_date="2026-06-10",
        )
        assert resolve_first_units([current.pk]) == {
            current.pk: FIRST_UNIT_UNKNOWN
        }

    def test_pronto_socorro_is_first_when_earliest(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U6")
        admission = _make_admission(patient, "ADM_Q_U6")
        _make_movement(
            patient, admission=None, sector="PRONTO SOCORRO",
            movement_date="2026-06-01",
        )
        _make_movement(
            patient, admission=None, sector="UTI GERAL",
            movement_date="2026-06-03",
        )
        _make_movement(
            patient, admission=None, sector="ENFERMARIA 1",
            movement_date="2026-06-05",
        )
        assert resolve_first_units([admission.pk]) == {
            admission.pk: "PRONTO SOCORRO"
        }

    def test_previous_episode_fk_is_never_reused(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U7")
        current = _make_admission(patient, "ADM_Q_U7_NEW")
        old = _make_admission(
            patient, "ADM_Q_U7_OLD", start="2026-04-01T08:00:00",
            end="2026-04-10T10:00:00",
        )
        _make_movement(
            patient, admission=old, sector="SETOR ANTIGO",
            movement_date="2026-04-02",
        )
        assert resolve_first_units([current.pk]) == {
            current.pk: FIRST_UNIT_UNKNOWN
        }

    def test_missing_bounds_are_not_guessed(self, db: object) -> None:
        patient = _make_patient("P_Q_U8")
        admission = _make_admission(patient, "ADM_Q_U8", start=None)
        _make_movement(
            patient, admission=None, sector="SEM LIMITES",
            movement_date="2026-06-03",
        )
        assert resolve_first_units([admission.pk]) == {
            admission.pk: FIRST_UNIT_UNKNOWN
        }

    def test_order_prefers_date_then_sequence_then_pk(
        self, db: object
    ) -> None:
        patient = _make_patient("P_Q_U9")
        admission = _make_admission(patient, "ADM_Q_U9")
        _make_movement(
            patient, admission=None, sector="SEGUNDO",
            movement_date="2026-06-03", sequence=5,
        )
        _make_movement(
            patient, admission=None, sector="PRIMEIRO",
            movement_date="2026-06-03", sequence=2,
        )
        assert resolve_first_units([admission.pk]) == {
            admission.pk: "PRIMEIRO"
        }

    def test_links_are_not_rewritten(self, db: object) -> None:
        patient = _make_patient("P_Q_U10")
        admission = _make_admission(patient, "ADM_Q_U10")
        linked = _make_movement(
            patient, admission=admission, sector="UTI GERAL",
            movement_date="2026-06-02",
        )
        loose = _make_movement(
            patient, admission=None, sector="ENFERMARIA 1",
            movement_date="2026-06-05",
        )
        resolve_first_units([admission.pk])
        linked.refresh_from_db()
        loose.refresh_from_db()
        assert linked.admission_id == admission.pk
        assert loose.admission_id is None

    def test_empty_and_missing_ids(self, db: object) -> None:
        assert resolve_first_units([]) == {}
        assert resolve_first_units([999999]) == {
            999999: FIRST_UNIT_UNKNOWN
        }


@pytest.mark.django_db
class TestHospitalIndicators:
    def _ages_scene(self) -> None:
        first = _make_patient("P_Q_I1")
        adm_first = _make_admission(first, "ADM_Q_I1")
        _make_census_row("P_Q_I1")
        second = _make_patient("P_Q_I2")
        adm_second = _make_admission(second, "ADM_Q_I2")
        _make_census_row("P_Q_I2")
        _make_item(
            adm_first, description="dois dias",
            created_at=NOW - timedelta(days=2),
        )
        _make_item(
            adm_first, description="oito dias",
            created_at=NOW - timedelta(days=8),
        )
        _make_item(
            adm_second, description="cinco dias",
            created_at=NOW - timedelta(days=5),
        )

    def test_two_patients_mean_five_max_eight(self, db: object) -> None:
        self._ages_scene()
        indicators = hospital_indicators(resolve_current_cut(), NOW)
        assert indicators.patient_count == 2
        assert indicators.mean_days == 5.0
        assert indicators.max_days == 8.0

    def test_finalized_and_old_episodes_are_excluded(
        self, db: object
    ) -> None:
        self._ages_scene()
        patient = Patient.objects.get(patient_source_key="P_Q_I1")
        admission = Admission.objects.get(
            patient=patient, discharge_date__isnull=True
        )
        old = _make_admission(
            patient, "ADM_Q_I1_OLD", start="2026-04-01T08:00:00",
            end="2026-04-10T10:00:00",
        )
        _make_item(
            admission, description="resolvida",
            status=STATUS_RESOLVED,
            created_at=NOW - timedelta(days=30),
            finalized_at=NOW - timedelta(days=1),
        )
        _make_item(
            old, description="episodio antigo",
            created_at=NOW - timedelta(days=100),
        )
        indicators = hospital_indicators(resolve_current_cut(), NOW)
        assert indicators.patient_count == 2
        assert indicators.mean_days == 5.0
        assert indicators.max_days == 8.0

    def test_ambiguous_excluded_and_repetition_counted_once(
        self, db: object
    ) -> None:
        self._ages_scene()
        ambiguous = _make_patient("P_Q_I3")
        adm_ambiguous = _make_admission(ambiguous, "ADM_Q_I3")
        _make_census_row("P_Q_I3", setor="UTI", leito="U01")
        _make_census_row("P_Q_I3", setor="ENFERMARIA", leito="E02")
        _make_item(
            adm_ambiguous, description="ambigua",
            created_at=NOW - timedelta(days=50),
        )
        _make_census_row("P_Q_I1", setor="CLINICA MEDICA", leito="L01")
        indicators = hospital_indicators(resolve_current_cut(), NOW)
        assert indicators.patient_count == 2
        assert indicators.mean_days == 5.0
        assert indicators.max_days == 8.0

    def test_zero_actives(self, db: object) -> None:
        assert hospital_indicators(
            resolve_current_cut(), NOW
        ).patient_count == 0
        patient = _make_patient("P_Q_I4")
        admission = _make_admission(patient, "ADM_Q_I4")
        _make_census_row("P_Q_I4")
        _make_item(
            admission, description="resolvida",
            status=STATUS_RESOLVED,
            finalized_at=_dt("2026-06-11T10:00:00"),
        )
        indicators = hospital_indicators(resolve_current_cut(), NOW)
        assert indicators.patient_count == 0
        assert indicators.mean_days is None
        assert indicators.max_days is None


@pytest.mark.django_db
class TestSortingAndGrouping:
    def _ordered_scene(self) -> None:
        late = _make_patient("P_Q_S1")
        adm_late = _make_admission(late, "ADM_Q_S1")
        _make_census_row(
            "P_Q_S1", setor="UTI", leito="U02", captured_at="2026-06-10T08:00:00"
        )
        early = _make_patient("P_Q_S2")
        adm_early = _make_admission(early, "ADM_Q_S2")
        _make_census_row(
            "P_Q_S2", setor="CLINICA MEDICA", leito="L01",
            captured_at="2026-06-10T08:00:00",
        )
        _make_item(
            adm_late, description="uti nova",
            created_at=NOW - timedelta(days=1),
        )
        _make_item(
            adm_early, description="clinica antiga",
            created_at=NOW - timedelta(days=9),
        )
        _make_item(
            adm_early, description="clinica nova",
            created_at=NOW - timedelta(days=1),
        )

    def test_default_order_is_stable(self, db: object) -> None:
        self._ordered_scene()
        cut = resolve_current_cut()
        filters, _error = parse_aggregate_filters(_params(""))
        items = sort_aggregate_items(
            list(base_current_items(cut)), cut, filters, NOW
        )
        assert [item.description for item in items] == [
            "clinica antiga", "clinica nova", "uti nova",
        ]

    def test_time_ordering_keeps_stable_ties(self, db: object) -> None:
        self._ordered_scene()
        cut = resolve_current_cut()
        asc, _e1 = parse_aggregate_filters(_params("ordenar=tempo_asc"))
        desc, _e2 = parse_aggregate_filters(_params("ordenar=tempo_desc"))
        asc_items = sort_aggregate_items(
            list(base_current_items(cut)), cut, asc, NOW
        )
        desc_items = sort_aggregate_items(
            list(base_current_items(cut)), cut, desc, NOW
        )
        assert [item.description for item in asc_items] == [
            "clinica nova", "uti nova", "clinica antiga",
        ]
        assert [item.description for item in desc_items] == [
            "clinica antiga", "clinica nova", "uti nova",
        ]

    def test_groups_keep_every_match_together(self, db: object) -> None:
        patient = _make_patient("P_Q_S3")
        admission = _make_admission(patient, "ADM_Q_S3")
        _make_census_row("P_Q_S3")
        for index in range(3):
            _make_item(admission, description=f"grupo-{index}")
        cut = resolve_current_cut()
        filters, _error = parse_aggregate_filters(_params(""))
        items = sort_aggregate_items(
            list(base_current_items(cut)), cut, filters, NOW
        )
        groups = sort_patient_groups(group_by_patient(items, cut), filters, NOW)
        assert len(groups) == 1
        assert len(groups[0].items) == 3


@pytest.mark.django_db
class TestSpecialtyLabels:
    def test_resolve_specialty_like_censo(self, db: object) -> None:
        # update_or_create: the specialty catalog ships seeded rows (CIV
        # among them), so a plain create collides in the migrated test DB.
        Specialty.objects.update_or_create(
            code="CIV", defaults={"name": "CIRURGIA VASCULAR"}
        )
        code_to_name, name_to_code = specialty_labels()
        assert resolve_specialty("CIV", code_to_name, name_to_code) == (
            "CIV", "CIRURGIA VASCULAR",
        )
        assert resolve_specialty(
            "CIRURGIA VASCULAR", code_to_name, name_to_code
        ) == ("CIV", "CIRURGIA VASCULAR")
        assert resolve_specialty("XXX", code_to_name, name_to_code) == (
            "XXX", "XXX",
        )

    def test_options_come_from_the_cut(self, db: object) -> None:
        Specialty.objects.update_or_create(
            code="NEF", defaults={"name": "NEFROLOGIA"}
        )
        patient = _make_patient("P_Q_O1")
        admission = _make_admission(patient, "ADM_Q_O1")
        _make_census_row(
            "P_Q_O1", setor="UTI", leito="U01", especialidade="NEF"
        )
        author = _make_user("q_opt_author")
        _make_item(admission, created_by=author, updated_by=author)
        cut = resolve_current_cut()
        code_to_name, _name_to_code = specialty_labels()
        options = aggregate_options(cut, code_to_name)
        assert options.unidades == ["UTI"]
        assert options.leitos == ["U01"]
        assert options.especialidades == [
            {"value": "NEF", "label": "NEFROLOGIA", "code": "NEF"}
        ]
        assert OUTRO_SLUG in [t.slug for t in options.tipos]
        assert [u.username for u in options.criadores] == ["q_opt_author"]
        assert [u.username for u in options.atualizadores] == ["q_opt_author"]
        assert options.has_system_updates is False


@pytest.mark.django_db
class TestQueryBudget:
    def _scene(self, count: int, prefix: str) -> list[int]:
        admission_ids: list[int] = []
        for index in range(count):
            key = f"{prefix}{index}"
            patient = _make_patient(key)
            admission = _make_admission(patient, f"ADM_{key}")
            _make_census_row(key, leito=f"L{index:02d}")
            _make_item(admission, description=f"item {key} a")
            _make_item(admission, description=f"item {key} b")
            _make_movement(
                patient, admission=admission, sector="UTI GERAL",
                movement_date="2026-06-02",
            )
            admission_ids.append(admission.pk)
        return admission_ids

    def _panel_cost(self) -> int:
        with CaptureQueriesContext(connection) as queries:
            cut = resolve_current_cut()
            filters, error = parse_aggregate_filters(_params(""))
            assert error is None
            items = list(
                apply_aggregate_filters(
                    base_current_items(cut), cut, filters
                )
            )
            hospital_indicators(cut, NOW)
            resolve_first_units([item.admission_id for item in items])
            code_to_name, _name_to_code = specialty_labels()
            aggregate_options(cut, code_to_name)
        return len(queries)

    def test_cost_does_not_grow_with_volume(self, db: object) -> None:
        self._scene(2, "P_Q_BIG_A")
        small_cost = self._panel_cost()
        self._scene(6, "P_Q_BIG_B")
        big_cost = self._panel_cost()
        assert small_cost > 0
        assert big_cost <= small_cost


@pytest.mark.django_db
class TestLengthOfStayResolution:
    """LOS-PEND-S1 R1: one duration per occupation (PP-11/D1)."""

    def _scene(
        self,
        key: str,
        *,
        tempo: int | None = None,
        start: str | None = "2026-06-01T08:00:00",
        captured_at: str = "2026-06-10T08:00:00",
    ) -> Admission:
        patient = _make_patient(key)
        admission = _make_admission(patient, f"ADM_{key}", start=start)
        _make_census_row(
            key, tempo_internacao=tempo, captured_at=captured_at
        )
        _make_item(admission, description=f"item {key}")
        return admission

    def _los(self, admission: Admission, now: datetime = NOW) -> int | None:
        cut = resolve_current_cut(now=now)
        return cut.occupations[admission.pk].length_of_stay_days

    def test_census_value_wins_over_admission_date(self, db: object) -> None:
        admission = self._scene("P_LOS_1", tempo=7)
        assert self._los(admission) == 7

    def test_zero_census_is_known_not_absence(self, db: object) -> None:
        admission = self._scene("P_LOS_2", tempo=0)
        assert self._los(admission) == 0

    def test_missing_census_falls_back_to_admission_civil_date(
        self, db: object
    ) -> None:
        admission = self._scene("P_LOS_3", tempo=None)
        assert self._los(admission) == 19

    def test_negative_census_falls_back(self, db: object) -> None:
        admission = self._scene("P_LOS_4", tempo=-3)
        assert self._los(admission) == 19

    def test_missing_admission_date_is_unknown(self, db: object) -> None:
        admission = self._scene("P_LOS_5", tempo=None, start=None)
        assert self._los(admission) is None

    def test_future_admission_date_is_unknown_not_negative(
        self, db: object
    ) -> None:
        admission = self._scene(
            "P_LOS_6", tempo=None, start="2026-06-21T08:00:00"
        )
        assert self._los(admission) is None

    def test_negative_census_and_future_admission_is_unknown(
        self, db: object
    ) -> None:
        admission = self._scene(
            "P_LOS_7", tempo=-1, start="2026-06-21T08:00:00"
        )
        assert self._los(admission) is None

    def test_old_photo_value_never_replaces_current_photo(
        self, db: object
    ) -> None:
        patient = _make_patient("P_LOS_8")
        admission = _make_admission(patient, "ADM_P_LOS_8")
        _make_census_row(
            "P_LOS_8", captured_at="2026-06-09T08:00:00",
            tempo_internacao=99,
        )
        _make_census_row(
            "P_LOS_8", captured_at="2026-06-10T08:00:00",
            tempo_internacao=5,
        )
        _make_item(admission, description="foto atual")
        assert self._los(admission) == 5

    def test_repeated_occupation_uses_first_row_once(self, db: object) -> None:
        patient = _make_patient("P_LOS_9")
        admission = _make_admission(patient, "ADM_P_LOS_9")
        _make_census_row("P_LOS_9", tempo_internacao=3)
        _make_census_row("P_LOS_9", tempo_internacao=99)
        _make_item(admission, description="unica")
        cut = resolve_current_cut(now=NOW)
        assert list(cut.occupations) == [admission.pk]
        assert cut.occupations[admission.pk].length_of_stay_days == 3
        assert _filtered_descriptions() == ["unica"]

    def test_fallback_uses_current_episode_not_previous(
        self, db: object
    ) -> None:
        patient = _make_patient("P_LOS_10")
        old = _make_admission(
            patient, "ADM_P_LOS_10_OLD", start="2026-04-01T08:00:00",
            end="2026-04-10T10:00:00",
        )
        current = _make_admission(
            patient, "ADM_P_LOS_10_NEW", start="2026-06-15T08:00:00"
        )
        _make_census_row("P_LOS_10", tempo_internacao=None)
        _make_item(current, description="atual")
        _make_item(old, description="antigo")
        assert self._los(current) == 5

    def test_ambiguous_occupation_stays_excluded(self, db: object) -> None:
        patient = _make_patient("P_LOS_11")
        admission = _make_admission(patient, "ADM_P_LOS_11")
        _make_census_row("P_LOS_11", setor="UTI", leito="U01", tempo_internacao=4)
        _make_census_row(
            "P_LOS_11", setor="ENFERMARIA", leito="E02", tempo_internacao=4
        )
        _make_item(admission, description="ambigua")
        assert resolve_current_cut(now=NOW).occupations == {}

    def test_helper_uses_local_civil_dates_at_timezone_boundary(
        self, db: object
    ) -> None:
        from apps.pending_items.queries import resolve_length_of_stay_days

        utc = ZoneInfo("UTC")
        boundary_now = datetime(2026, 6, 20, 0, 30, tzinfo=TZ)
        # 01:00Z on Jun 19 is 22:00 local on Jun 18: local diff is 2 days,
        # while the UTC calendar diff would be only 1.
        admitted = datetime(2026, 6, 19, 1, 0, tzinfo=utc)
        assert resolve_length_of_stay_days(None, admitted, boundary_now) == 2
        # 02:30Z on Jun 20 is 23:30 local on Jun 19: local diff is 1 day,
        # while the UTC calendar diff would be 0.
        admitted_late_local = datetime(2026, 6, 20, 2, 30, tzinfo=utc)
        assert (
            resolve_length_of_stay_days(None, admitted_late_local, boundary_now)
            == 1
        )
        assert resolve_length_of_stay_days(0, admitted, boundary_now) == 0
        assert resolve_length_of_stay_days(-2, None, boundary_now) is None
        assert (
            resolve_length_of_stay_days(
                None, datetime(2026, 6, 21, 12, 0, tzinfo=TZ), boundary_now
            )
            is None
        )


@pytest.mark.django_db
class TestLengthOfStayOrdering:
    """LOS-PEND-S1 R3/R5: numeric order, nulls last, stable ties (PP-12)."""

    # (suffix, leito, census tempo) in default leito order.
    _ROWS = [
        ("L01", 100),
        ("L02", 2),
        ("L03", None),
        ("L04", 0),
        ("L05", 10),
        ("L06", 2),
        ("L07", None),
    ]

    def _scene(self) -> dict[str, Admission]:
        admissions: dict[str, Admission] = {}
        for index, (leito, tempo) in enumerate(self._ROWS, start=1):
            key = f"P_LOSO_{index}"
            patient = _make_patient(key)
            admission = _make_admission(patient, f"ADM_{key}", start=None)
            _make_census_row(key, leito=leito, tempo_internacao=tempo)
            _make_item(
                admission, description=f"item-{leito}",
                created_at=NOW - timedelta(days=index),
            )
            admissions[leito] = admission
        # Second item for the tied L02 patient, created later than the first.
        _make_item(
            admissions["L02"], description="item-L02-b",
            created_at=NOW - timedelta(hours=1),
        )
        return admissions

    def _ordered_items(self, ordering: str) -> list[str]:
        cut = resolve_current_cut(now=NOW)
        filters, error = parse_aggregate_filters(
            _params(f"ordenar={ordering}")
        )
        assert error is None
        assert filters.ordering == ordering
        items = sort_aggregate_items(
            list(base_current_items(cut)), cut, filters, NOW
        )
        return [item.description for item in items]

    def test_parse_accepts_new_orderings(self, db: object) -> None:
        for value in ("internacao_asc", "internacao_desc"):
            filters, error = parse_aggregate_filters(
                _params(f"ordenar={value}")
            )
            assert error is None
            assert filters.ordering == value

    def test_numeric_ascending_nulls_last_stable_ties(self, db: object) -> None:
        self._scene()
        assert self._ordered_items("internacao_asc") == [
            "item-L04", "item-L02", "item-L02-b", "item-L06",
            "item-L05", "item-L01", "item-L03", "item-L07",
        ]

    def test_numeric_descending_nulls_last_stable_ties(self, db: object) -> None:
        self._scene()
        assert self._ordered_items("internacao_desc") == [
            "item-L01", "item-L05", "item-L02", "item-L02-b", "item-L06",
            "item-L04", "item-L03", "item-L07",
        ]

    def _ordered_groups(self, ordering: str) -> list[tuple[str, list[str]]]:
        cut = resolve_current_cut(now=NOW)
        filters, error = parse_aggregate_filters(
            _params(f"ordenar={ordering}")
        )
        assert error is None
        items = list(base_current_items(cut))
        groups = sort_patient_groups(group_by_patient(items, cut), filters, NOW)
        return [
            (group.occupation.leito, [i.description for i in group.items])
            for group in groups
        ]

    def test_groups_asc_keep_items_together_in_creation_order(
        self, db: object
    ) -> None:
        self._scene()
        assert self._ordered_groups("internacao_asc") == [
            ("L04", ["item-L04"]),
            ("L02", ["item-L02", "item-L02-b"]),
            ("L06", ["item-L06"]),
            ("L05", ["item-L05"]),
            ("L01", ["item-L01"]),
            ("L03", ["item-L03"]),
            ("L07", ["item-L07"]),
        ]

    def test_groups_desc_nulls_last_and_items_keep_creation_order(
        self, db: object
    ) -> None:
        self._scene()
        assert self._ordered_groups("internacao_desc") == [
            ("L01", ["item-L01"]),
            ("L05", ["item-L05"]),
            ("L02", ["item-L02", "item-L02-b"]),
            ("L06", ["item-L06"]),
            ("L04", ["item-L04"]),
            ("L03", ["item-L03"]),
            ("L07", ["item-L07"]),
        ]

    def test_old_open_time_orderings_keep_their_meaning(self, db: object) -> None:
        # L01 item is 1 day old, L07 is 7 days old: tempo order follows
        # pending age, never the length of stay.
        self._scene()
        assert self._ordered_items("tempo_asc")[0] == "item-L02-b"
        assert self._ordered_items("tempo_desc")[0] == "item-L07"

    def test_more_than_one_page_of_groups_orders_globally(self, db: object) -> None:
        from apps.pending_items.queries import AGGREGATE_PER_PAGE

        total = AGGREGATE_PER_PAGE + 5
        for index in range(total):
            key = f"P_LOSP_{index:02d}"
            patient = _make_patient(key)
            admission = _make_admission(patient, f"ADM_{key}", start=None)
            _make_census_row(
                key, leito=f"L{index:02d}",
                tempo_internacao=total - index,
            )
            _make_item(admission, description=f"pagina-{index:02d}")
        cut = resolve_current_cut(now=NOW)
        filters, error = parse_aggregate_filters(
            _params("ordenar=internacao_asc")
        )
        assert error is None
        items = list(base_current_items(cut))
        groups = sort_patient_groups(group_by_patient(items, cut), filters, NOW)
        assert len(groups) == total
        assert [g.occupation.leito for g in groups] == [
            f"L{index:02d}" for index in reversed(range(total))
        ]
        ordered_items = sort_aggregate_items(items, cut, filters, NOW)
        assert [i.description for i in ordered_items] == [
            f"pagina-{index:02d}" for index in reversed(range(total))
        ]
