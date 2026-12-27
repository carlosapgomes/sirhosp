"""Unit tests for overdue reservation evaluation on Gestão de Leitos."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from apps.bed_management.available_beds import (
    OVERDUE_KIND_INTERNAL,
    OVERDUE_KIND_REGULATION,
    evaluate_reservation_overdue,
)

BAHIA_TZ = ZoneInfo("America/Bahia")
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=BAHIA_TZ)


@pytest.mark.parametrize(
    ("label", "age", "expected"),
    [
        ("RESERVA INTERNA", timedelta(hours=47, minutes=59), (None, "", None)),
        ("RESERVA INTERNA", timedelta(hours=48), (None, "", None)),
        (
            "RESERVA INTERNA",
            timedelta(hours=48, minutes=5),
            (OVERDUE_KIND_INTERNAL, "48h05", 48),
        ),
        (
            "reserva  interna",
            timedelta(hours=52, minutes=10),
            (OVERDUE_KIND_INTERNAL, "52h", 48),
        ),
        ("RESERVA REGULAÇÃO", timedelta(hours=24), (None, "", None)),
        (
            "RESERVA REGULAÇÃO",
            timedelta(hours=24, minutes=5),
            (OVERDUE_KIND_REGULATION, "24h05", 24),
        ),
        (
            "RESERVA REGULACAO",
            timedelta(hours=31),
            (OVERDUE_KIND_REGULATION, "31h", 24),
        ),
        ("DESOCUPADO", timedelta(hours=96), (None, "", None)),
        ("LIMPEZA", timedelta(hours=96), (None, "", None)),
        ("RESERVA CIRÚRGICA", timedelta(hours=96), (None, "", None)),
    ],
)
def test_evaluate_reservation_overdue_rules(label, age, expected) -> None:
    result = evaluate_reservation_overdue(
        situation_label=label,
        source_movement_at=NOW - age,
        is_divergent=False,
        now=NOW,
    )
    assert result == expected


def test_evaluate_reservation_overdue_skips_missing_timestamp_and_divergent() -> None:
    assert evaluate_reservation_overdue(
        situation_label="RESERVA INTERNA",
        source_movement_at=None,
        is_divergent=False,
        now=NOW,
    ) == (None, "", None)

    assert evaluate_reservation_overdue(
        situation_label="RESERVA REGULAÇÃO",
        source_movement_at=NOW - timedelta(hours=40),
        is_divergent=True,
        now=NOW,
    ) == (None, "", None)
