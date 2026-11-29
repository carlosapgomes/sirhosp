"""Unit evidence for slice UPA-001 R5: photo resolved by the latest eligible run.

The photo is the census cycle of the latest ``census_extraction`` run with
``status = succeeded`` holding at least one snapshot row, ordered by the
minimum row ``captured_at`` descending and then by run primary key descending.
``finished_at`` never decides, ``running``/``failed``/rowless runs never
surface and legacy rows without a run never surface. The served run primary
key travels as ``cycle_seq`` (v1.1 additive photo field).

Synthetic values only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.census.models import BedStatus, CensusSnapshot
from apps.ingestion.models import IngestionRun
from apps.upstream_api.photo import InvalidPhotoRow, build_current_photo

BAHIA = ZoneInfo("America/Bahia")
BASE_CAPTURED_AT = datetime(2026, 9, 6, 8, 0, tzinfo=BAHIA)

pytestmark = pytest.mark.django_db


def _run(
    *,
    status: str = "succeeded",
    intent: str = "census_extraction",
    finished_at: datetime | None = None,
) -> IngestionRun:
    return IngestionRun.objects.create(status=status, intent=intent, finished_at=finished_at)


def _row(
    run: IngestionRun | None,
    captured_at: datetime,
    *,
    prontuario: str = "0000001",
    nome: str = "PACIENTE EXEMPLO",
    setor: str = "SETOR EXEMPLO",
    setor_codigo: str = "640",
    leito: str = "I10CA",
    bed_status: str = BedStatus.OCCUPIED,
    especialidade: str = "",
    source_admission_at: datetime | None = None,
    source_movement_at: datetime | None = None,
) -> CensusSnapshot:
    return CensusSnapshot.objects.create(
        ingestion_run=run,
        captured_at=captured_at,
        setor=setor,
        setor_codigo=setor_codigo,
        leito=leito,
        prontuario=prontuario,
        nome=nome,
        bed_status=bed_status,
        especialidade=especialidade,
        source_admission_at=source_admission_at,
        source_movement_at=source_movement_at,
    )


def _photo_prontuarios() -> set[str]:
    photo = build_current_photo()
    assert photo is not None
    return {row.prontuario for row in photo.rows}


def test_no_eligible_run_yields_no_photo():
    assert build_current_photo() is None

    _run(status="running")
    _run(status="queued")
    _run(status="failed", finished_at=BASE_CAPTURED_AT)

    assert build_current_photo() is None


def test_newest_capture_wins():
    older = _run(finished_at=BASE_CAPTURED_AT + timedelta(hours=1))
    _row(older, BASE_CAPTURED_AT, prontuario="0000001")
    newer = _run(finished_at=BASE_CAPTURED_AT + timedelta(hours=7))
    _row(newer, BASE_CAPTURED_AT + timedelta(hours=6), prontuario="0000002")

    photo = build_current_photo()

    assert photo is not None
    assert photo.captured_at == BASE_CAPTURED_AT + timedelta(hours=6)
    assert {row.prontuario for row in photo.rows} == {"0000002"}


def test_running_and_failed_cycles_never_surface():
    succeeded = _run(finished_at=BASE_CAPTURED_AT + timedelta(hours=1))
    _row(succeeded, BASE_CAPTURED_AT, prontuario="0000001")
    running = _run(status="running")
    _row(running, BASE_CAPTURED_AT + timedelta(hours=6), prontuario="0000002")
    failed = _run(status="failed", finished_at=BASE_CAPTURED_AT + timedelta(hours=8))
    _row(failed, BASE_CAPTURED_AT + timedelta(hours=7), prontuario="0000003")

    photo = build_current_photo()

    assert photo is not None
    assert photo.captured_at == BASE_CAPTURED_AT
    assert {row.prontuario for row in photo.rows} == {"0000001"}


def test_succeeded_run_without_rows_is_not_eligible():
    older = _run()
    _row(older, BASE_CAPTURED_AT, prontuario="0000001")
    _run(finished_at=BASE_CAPTURED_AT + timedelta(hours=12))

    assert _photo_prontuarios() == {"0000001"}


def test_rows_without_a_run_never_surface():
    eligible = _run()
    _row(eligible, BASE_CAPTURED_AT, prontuario="0000001")
    _row(None, BASE_CAPTURED_AT + timedelta(hours=6), prontuario="0000002")

    assert _photo_prontuarios() == {"0000001"}


def test_capture_order_wins_over_finish_order():
    captured_earlier = _run(finished_at=BASE_CAPTURED_AT + timedelta(hours=10))
    _row(captured_earlier, BASE_CAPTURED_AT, prontuario="0000001")
    captured_later = _run(finished_at=BASE_CAPTURED_AT + timedelta(hours=7))
    _row(captured_later, BASE_CAPTURED_AT + timedelta(hours=6), prontuario="0000002")

    assert _photo_prontuarios() == {"0000002"}


def test_shared_captured_at_resolves_by_run_primary_key_without_mixing_rows():
    first = _run()
    _row(first, BASE_CAPTURED_AT, prontuario="0000001")
    second = _run()
    _row(second, BASE_CAPTURED_AT, prontuario="0000002")
    assert second.pk > first.pk

    photo = build_current_photo()

    assert photo is not None
    assert [row.ingestion_run_id for row in photo.rows] == [second.pk]
    assert [row.prontuario for row in photo.rows] == ["0000002"]


def test_cycle_seq_is_the_served_run_primary_key():
    run = _run()
    _row(run, BASE_CAPTURED_AT)

    photo = build_current_photo()

    assert photo is not None
    assert photo.cycle_seq == run.pk
    assert isinstance(photo.cycle_seq, int)
    assert not isinstance(photo.cycle_seq, bool)


def test_cycles_sharing_one_captured_at_carry_distinct_cycle_seqs():
    first = _run()
    _row(first, BASE_CAPTURED_AT, prontuario="0000001")
    second = _run()
    _row(second, BASE_CAPTURED_AT, prontuario="0000002")
    assert second.pk > first.pk

    photo = build_current_photo()

    assert photo is not None
    assert photo.captured_at == BASE_CAPTURED_AT
    assert photo.cycle_seq == second.pk
    assert photo.cycle_seq != first.pk


def test_cycle_without_patient_rows_still_carries_its_cycle_seq():
    run = _run()
    _row(run, BASE_CAPTURED_AT, prontuario="", nome="DESOCUPADO")

    photo = build_current_photo()

    assert photo is not None
    assert photo.rows == []
    assert photo.cycle_seq == run.pk


def test_non_census_intents_are_not_eligible():
    census = _run()
    _row(census, BASE_CAPTURED_AT, prontuario="0000001")
    other_intent = _run(intent="admissions_only")
    _row(other_intent, BASE_CAPTURED_AT + timedelta(hours=6), prontuario="0000002")

    assert _photo_prontuarios() == {"0000001"}


def test_same_bed_divergent_admission_prefers_newest_admission():
    run = _run()
    older_adm = BASE_CAPTURED_AT - timedelta(days=5)
    newer_adm = BASE_CAPTURED_AT - timedelta(days=1)
    _row(run, BASE_CAPTURED_AT, prontuario="0000001", source_admission_at=older_adm)
    winner = _row(run, BASE_CAPTURED_AT, prontuario="0000001", source_admission_at=newer_adm)

    photo = build_current_photo()

    assert photo is not None
    assert len(photo.rows) == 1
    assert photo.rows[0].pk == winner.pk
    assert photo.rows[0].source_admission_at == newer_adm


def test_different_bed_divergent_movement_prefers_newest_movement():
    run = _run()
    adm = BASE_CAPTURED_AT - timedelta(days=2)
    older_mov = BASE_CAPTURED_AT - timedelta(hours=3)
    newer_mov = BASE_CAPTURED_AT - timedelta(minutes=15)
    _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        setor="ENFERMARIA A",
        setor_codigo="640",
        leito="A01",
        source_admission_at=adm,
        source_movement_at=older_mov,
    )
    winner = _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        setor="UTI ADULTO",
        setor_codigo="700",
        leito="U02",
        source_admission_at=adm,
        source_movement_at=newer_mov,
    )

    photo = build_current_photo()

    assert photo is not None
    assert len(photo.rows) == 1
    assert photo.rows[0].pk == winner.pk
    assert photo.rows[0].leito == "U02"


def test_occupied_beats_non_occupied_even_with_newer_movement():
    run = _run()
    winner = _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        bed_status=BedStatus.OCCUPIED,
        source_movement_at=BASE_CAPTURED_AT - timedelta(hours=2),
    )
    _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        bed_status=BedStatus.RESERVED,
        source_movement_at=BASE_CAPTURED_AT - timedelta(minutes=5),
    )

    photo = build_current_photo()

    assert photo is not None
    assert [row.pk for row in photo.rows] == [winner.pk]


def test_equal_timestamps_tie_break_by_leito_especialidade_and_pk():
    run = _run()
    # Non-empty leito beats empty leito
    _row(run, BASE_CAPTURED_AT, prontuario="0000001", leito="", especialidade="CIV")
    win_leito = _row(run, BASE_CAPTURED_AT, prontuario="0000001", leito="A01", especialidade="")

    # Non-empty especialidade beats empty especialidade when both have leito
    _row(run, BASE_CAPTURED_AT, prontuario="0000002", leito="B01", especialidade="")
    win_esp = _row(run, BASE_CAPTURED_AT, prontuario="0000002", leito="B01", especialidade="NEF")

    # Greatest pk wins when all else is equal
    _row(run, BASE_CAPTURED_AT, prontuario="0000003", leito="C01", especialidade="CIV")
    win_pk = _row(run, BASE_CAPTURED_AT, prontuario="0000003", leito="C01", especialidade="CIV")

    photo = build_current_photo()

    assert photo is not None
    assert len(photo.rows) == 3
    assert {row.prontuario: row.pk for row in photo.rows} == {
        "0000001": win_leito.pk,
        "0000002": win_esp.pk,
        "0000003": win_pk.pk,
    }


def test_divergent_non_empty_names_collapse_deterministically_option_a():
    run = _run()
    _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        nome="PACIENTE ALFA",
        source_movement_at=BASE_CAPTURED_AT - timedelta(hours=2),
    )
    winner = _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        nome="RN DE PACIENTE ALFA",
        source_movement_at=BASE_CAPTURED_AT - timedelta(minutes=10),
    )

    photo = build_current_photo()

    assert photo is not None
    assert [row.pk for row in photo.rows] == [winner.pk]


def test_blank_name_still_fails_before_deduplication():
    run = _run()
    _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        nome="PACIENTE VALIDO",
        source_movement_at=BASE_CAPTURED_AT - timedelta(minutes=10),
    )
    _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        nome="   ",
        source_movement_at=BASE_CAPTURED_AT - timedelta(hours=5),
    )

    with pytest.raises(InvalidPhotoRow):
        build_current_photo()


def test_whitespace_padded_prontuario_deduplicates_without_mutating_snapshots():
    run = _run()
    _row(
        run,
        BASE_CAPTURED_AT,
        prontuario=" 0000001 ",
        source_admission_at=BASE_CAPTURED_AT - timedelta(days=3),
    )
    winner = _row(
        run,
        BASE_CAPTURED_AT,
        prontuario="0000001",
        source_admission_at=BASE_CAPTURED_AT - timedelta(days=1),
    )

    photo = build_current_photo()

    assert photo is not None
    assert [row.pk for row in photo.rows] == [winner.pk]
    assert CensusSnapshot.objects.filter(ingestion_run=run).count() == 2
