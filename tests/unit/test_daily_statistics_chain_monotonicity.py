"""DSBS-SG unit evidence: fail-closed monotonicity guard of the census chain.

- R1: a chain whose consecutive photographs invert ``captured_at``
  (``previous.captured_at > photograph.captured_at``) refuses with
  ``EventDerivationError`` explicitly, in ``_census_chain`` itself, before
  any clinical matching or persistence — the message is technical, carries
  no clinical content and identifies photographs by run id and instant.
- R2: monotonic chains (including equal instants) pass unchanged — the
  guard never adds, drops or re-codes a photograph.
- R3: the guard only fails closed; it does not change chain ordering or
  the selection/derivation semantics, so no other behavior is touched.

Only synthetic run ids and instants; no real extraction data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from apps.statistics_reports.events import (
    ChainPhotograph,
    EventDerivationError,
    _census_chain,
)

BAHIA_TZ = ZoneInfo("America/Bahia")
BASE = datetime(2026, 9, 15, 0, 30, tzinfo=BAHIA_TZ)


def _photograph(*, run_pk: int, captured_at: datetime) -> ChainPhotograph:
    return ChainPhotograph(
        run=SimpleNamespace(pk=run_pk),  # type: ignore[arg-type]
        captured_at=captured_at,
        positions={},
        ambiguous_records=frozenset(),
        incomplete_identity_records=frozenset(),
    )


def _window() -> SimpleNamespace:
    return SimpleNamespace(
        anchor=None,
        opening=SimpleNamespace(run=SimpleNamespace(pk=101)),
        closing=SimpleNamespace(
            run=SimpleNamespace(pk=103), measurement=SimpleNamespace()
        ),
    )


def _chain_with(*, opening_at: datetime, closing_at: datetime):
    """Run ``_census_chain`` with stubbed photographs and no interior."""
    opening = _photograph(run_pk=101, captured_at=opening_at)
    closing = _photograph(run_pk=103, captured_at=closing_at)
    with (
        mock.patch(
            "apps.statistics_reports.events._photograph",
            side_effect=[opening, closing],
        ),
        mock.patch(
            "apps.statistics_reports.events._interior_photographs",
            return_value=[],
        ),
    ):
        return _census_chain(window=_window())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# R1 - inverted consecutive pair refuses explicitly in _census_chain
# ---------------------------------------------------------------------------


def test_inverted_opening_closing_pair_refuses_fail_closed() -> None:
    with pytest.raises(EventDerivationError) as excinfo:
        _chain_with(
            opening_at=BASE + timedelta(hours=2),
            closing_at=BASE,
        )

    message = str(excinfo.value)
    # Technical, auditable identification by run id and instant — never
    # clinical content (no patient record, name or sector here).
    assert "101" in message
    assert "103" in message
    assert "captured_at" in message


def test_inverted_anchor_opening_pair_refuses_fail_closed() -> None:
    anchor = _photograph(run_pk=100, captured_at=BASE + timedelta(hours=3))
    opening = _photograph(run_pk=101, captured_at=BASE)
    closing = _photograph(run_pk=103, captured_at=BASE + timedelta(hours=5))
    window = SimpleNamespace(
        anchor=SimpleNamespace(run=SimpleNamespace(pk=100)),
        opening=SimpleNamespace(run=SimpleNamespace(pk=101)),
        closing=SimpleNamespace(
            run=SimpleNamespace(pk=103), measurement=SimpleNamespace()
        ),
    )
    with (
        mock.patch(
            "apps.statistics_reports.events._photograph",
            side_effect=[opening, closing, anchor],
        ),
        mock.patch(
            "apps.statistics_reports.events._interior_photographs",
            return_value=[],
        ),
    ):
        with pytest.raises(EventDerivationError) as excinfo:
            _census_chain(window=window)  # type: ignore[arg-type]

    assert "100" in str(excinfo.value)
    assert "101" in str(excinfo.value)


def test_inverted_interior_closing_pair_refuses_fail_closed() -> None:
    opening = _photograph(run_pk=101, captured_at=BASE)
    interior = _photograph(run_pk=102, captured_at=BASE + timedelta(hours=6))
    closing = _photograph(run_pk=103, captured_at=BASE + timedelta(hours=5))
    with (
        mock.patch(
            "apps.statistics_reports.events._photograph",
            side_effect=[opening, closing],
        ),
        mock.patch(
            "apps.statistics_reports.events._interior_photographs",
            return_value=[interior],
        ),
    ):
        with pytest.raises(EventDerivationError):
            _census_chain(window=_window())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# R2 - monotonic chains pass unchanged
# ---------------------------------------------------------------------------


def test_monotonic_chain_is_returned_unchanged() -> None:
    chain = _chain_with(
        opening_at=BASE,
        closing_at=BASE + timedelta(hours=5),
    )

    assert [photograph.run.pk for photograph in chain] == [101, 103]  # type: ignore[attr-defined]
    assert [photograph.captured_at for photograph in chain] == [
        BASE,
        BASE + timedelta(hours=5),
    ]


def test_equal_consecutive_instants_are_monotonic() -> None:
    chain = _chain_with(opening_at=BASE, closing_at=BASE)

    assert len(chain) == 2
    assert chain[0].captured_at == chain[1].captured_at == BASE
