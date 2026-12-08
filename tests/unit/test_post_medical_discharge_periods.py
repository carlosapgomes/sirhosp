"""Unit: period presets, custom windows and comparison windows (PMDS-S3).

PMDS-S3 R1/R2/R3 pure layer: the default previous complete local month, the
current month as a partial window with an explicit ``as_of`` denominator, the
last 90 complete days, the last 12 complete civil months, bounded custom
windows and the comparison window ruled by D7. Every malformed request is an
actionable field error instead of a silent fallback, so the caller can reject
it before any analytical query.

Fixed clocks only (leap February, local midnight, late month). Every fixture
is synthetic.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from apps.discharges.indicators import AnalysisPeriod, time_aggregate
from apps.discharges.periods import (
    DEFAULT_GROUPING,
    DEFAULT_PRESET,
    GROUPING_MONTHLY,
    GROUPING_WEEKLY,
    MAX_CUSTOM_DAYS,
    PRESET_CURRENT_MONTH,
    PRESET_CUSTOM,
    PRESET_LAST_12_MONTHS,
    PRESET_LAST_90_DAYS,
    PRESET_PREVIOUS_MONTH,
    PeriodSelection,
    PeriodSelectionError,
    comparison_window,
    parse_period_selection,
)

BAHIA = ZoneInfo("America/Bahia")


def _bahia(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0
) -> datetime:
    """Pin a wall-clock instant to ``America/Bahia`` explicitly."""
    return datetime(year, month, day, hour, minute, tzinfo=BAHIA)


def _parse(params: dict[str, str], as_of: datetime) -> PeriodSelection:
    return parse_period_selection(params, as_of)


class TestDefaults:
    """The page opens on the last complete local civil month."""

    def test_empty_request_uses_the_previous_complete_month(self) -> None:
        selection = _parse({}, _bahia(2025, 12, 8, 10, 30))

        assert selection.preset == DEFAULT_PRESET == PRESET_PREVIOUS_MONTH
        assert selection.grouping == DEFAULT_GROUPING == GROUPING_WEEKLY
        assert selection.period.start == date(2025, 11, 1)
        assert selection.period.end == date(2025, 11, 30)
        assert selection.period.is_partial is False
        assert selection.period.effective_days == 30.0

    def test_absent_period_and_grouping_use_the_documented_defaults(self) -> None:
        # Only an absent parameter gets the default; unrelated present values
        # (here the optional custom dates of another preset) do not disable it.
        selection = _parse(
            {"data_inicio": "", "data_fim": ""}, _bahia(2026, 1, 3, 9, 0)
        )

        assert selection.preset == PRESET_PREVIOUS_MONTH
        assert selection.grouping == GROUPING_WEEKLY
        assert selection.period.start == date(2025, 12, 1)
        assert selection.period.end == date(2025, 12, 31)

    def test_monthly_grouping_is_accepted_explicitly(self) -> None:
        selection = _parse(
            {"periodo": PRESET_PREVIOUS_MONTH, "agrupamento": GROUPING_MONTHLY},
            _bahia(2025, 12, 8),
        )

        assert selection.grouping == GROUPING_MONTHLY


class TestCalendarPresets:
    """Each preset delimits one explicit, bounded local civil window."""

    def test_current_month_is_partial_up_to_the_frozen_instant(self) -> None:
        as_of = _bahia(2025, 12, 8, 10, 30)

        selection = _parse({"periodo": PRESET_CURRENT_MONTH}, as_of)

        assert selection.period.start == date(2025, 12, 1)
        assert selection.period.end == date(2025, 12, 8)
        assert selection.period.is_partial is True
        assert selection.period.as_of == as_of
        # T = 7 whole days + 10h30min elapsed since the local start.
        assert selection.period.effective_days == pytest.approx(7 + 10.5 / 24)

    def test_last_90_days_end_yesterday_with_exactly_90_civil_days(self) -> None:
        selection = _parse(
            {"periodo": PRESET_LAST_90_DAYS}, _bahia(2026, 3, 1, 8, 0)
        )

        assert selection.period.end == date(2026, 2, 28)
        assert selection.period.start == date(2025, 12, 1)
        assert selection.period.effective_days == 90.0
        assert selection.period.is_partial is False

    def test_last_90_days_across_a_leap_february_keep_90_civil_days(self) -> None:
        selection = _parse(
            {"periodo": PRESET_LAST_90_DAYS}, _bahia(2028, 4, 1, 0, 1)
        )

        assert selection.period.end == date(2028, 3, 31)
        assert selection.period.start == date(2028, 1, 2)
        assert selection.period.effective_days == 90.0

    def test_last_12_months_are_12_complete_civil_months_before_this_one(
        self,
    ) -> None:
        selection = _parse(
            {"periodo": PRESET_LAST_12_MONTHS}, _bahia(2025, 12, 8, 22, 45)
        )

        assert selection.period.start == date(2024, 12, 1)
        assert selection.period.end == date(2025, 11, 30)
        assert selection.period.is_partial is False

    def test_last_12_months_on_the_first_local_day_start_on_the_previous_month(
        self,
    ) -> None:
        selection = _parse(
            {"periodo": PRESET_LAST_12_MONTHS}, _bahia(2026, 1, 1, 0, 5)
        )

        assert selection.period.start == date(2025, 1, 1)
        assert selection.period.end == date(2025, 12, 31)


class TestCustomPeriod:
    """Custom inclusive dates are bounded by today and by 366 civil days."""

    def test_complete_custom_window_is_inclusive(self) -> None:
        selection = _parse(
            {
                "periodo": PRESET_CUSTOM,
                "data_inicio": "2025-11-05",
                "data_fim": "2025-11-11",
            },
            _bahia(2025, 11, 20, 12, 0),
        )

        assert selection.period.start == date(2025, 11, 5)
        assert selection.period.end == date(2025, 11, 11)
        assert selection.period.effective_days == 7.0
        assert selection.period.is_partial is False

    def test_custom_window_including_today_is_partial(self) -> None:
        as_of = _bahia(2025, 11, 20, 18, 0)

        selection = _parse(
            {
                "periodo": PRESET_CUSTOM,
                "data_inicio": "2025-11-19",
                "data_fim": "2025-11-20",
            },
            as_of,
        )

        assert selection.period.is_partial is True
        assert selection.period.as_of == as_of
        assert selection.period.effective_days == pytest.approx(1 + 18 / 24)

    def test_custom_window_of_366_days_is_allowed(self) -> None:
        selection = _parse(
            {
                "periodo": PRESET_CUSTOM,
                "data_inicio": "2024-01-01",
                "data_fim": "2024-12-31",
            },
            _bahia(2025, 6, 1),
        )

        assert selection.period.effective_days == float(MAX_CUSTOM_DAYS) == 366.0

    def test_custom_window_of_367_days_is_rejected(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse(
                {
                    "periodo": PRESET_CUSTOM,
                    "data_inicio": "2024-01-01",
                    "data_fim": "2025-01-01",
                },
                _bahia(2025, 6, 1),
            )

        assert "366" in str(error.value)
        assert error.value.field == "data_fim"

    def test_missing_custom_start_is_actionable(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse(
                {"periodo": PRESET_CUSTOM, "data_fim": "2025-11-10"},
                _bahia(2025, 11, 20),
            )

        assert error.value.field == "data_inicio"
        assert "data inicial" in str(error.value).lower()

    def test_missing_custom_end_is_actionable(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse(
                {"periodo": PRESET_CUSTOM, "data_inicio": "2025-11-01"},
                _bahia(2025, 11, 20),
            )

        assert error.value.field == "data_fim"
        assert "data final" in str(error.value).lower()

    def test_impossible_date_is_actionable(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse(
                {
                    "periodo": PRESET_CUSTOM,
                    "data_inicio": "2025-02-30",
                    "data_fim": "2025-03-10",
                },
                _bahia(2025, 11, 20),
            )

        assert error.value.field == "data_inicio"
        assert "AAAA-MM-DD" in str(error.value)

    def test_future_end_date_is_rejected(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse(
                {
                    "periodo": PRESET_CUSTOM,
                    "data_inicio": "2025-11-01",
                    "data_fim": "2025-11-21",
                },
                _bahia(2025, 11, 20),
            )

        assert error.value.field == "data_fim"
        assert "futuro" in str(error.value)

    def test_inverted_dates_are_rejected(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse(
                {
                    "periodo": PRESET_CUSTOM,
                    "data_inicio": "2025-11-10",
                    "data_fim": "2025-11-01",
                },
                _bahia(2025, 11, 20),
            )

        assert error.value.field == "data_inicio"
        assert "anterior ou igual" in str(error.value)


class TestExplicitRejections:
    """Unknown selectors never fall back silently to a default window."""

    def test_unknown_preset_is_rejected(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse({"periodo": "last_5_years"}, _bahia(2025, 12, 8))

        assert error.value.field == "periodo"
        assert "período" in str(error.value).lower()

    def test_unknown_grouping_is_rejected(self) -> None:
        with pytest.raises(PeriodSelectionError) as error:
            _parse({"agrupamento": "daily"}, _bahia(2025, 12, 8))

        assert error.value.field == "agrupamento"
        assert "agrupamento" in str(error.value).lower()

    @pytest.mark.parametrize(
        ("params", "field"),
        [
            ({"periodo": ""}, "periodo"),
            ({"periodo": "   "}, "periodo"),
            ({"agrupamento": ""}, "agrupamento"),
            ({"agrupamento": "  "}, "agrupamento"),
        ],
        ids=[
            "empty-preset",
            "whitespace-preset",
            "empty-grouping",
            "whitespace-grouping",
        ],
    )
    def test_present_empty_selector_is_rejected(
        self, params: dict[str, str], field: str
    ) -> None:
        # A present but empty selector is malformed, not an absent default:
        # it must fail before any analytical query instead of silently
        # rendering the default cohort.
        with pytest.raises(PeriodSelectionError) as error:
            _parse(params, _bahia(2025, 12, 8))

        assert error.value.field == field


class TestPartialDenominator:
    """``T`` is elapsed local time on partial windows and guards zero."""

    def test_current_month_at_local_midnight_has_zero_elapsed_time(self) -> None:
        selection = _parse(
            {"periodo": PRESET_CURRENT_MONTH}, _bahia(2025, 12, 1, 0, 0)
        )

        assert selection.period.effective_days == 0.0
        aggregate = time_aggregate(selection.period, [4.0])
        assert aggregate.bed_hours == pytest.approx(4.0)
        assert aggregate.equivalent_beds is None

    def test_custom_today_only_at_local_midnight_has_zero_elapsed_time(self) -> None:
        selection = _parse(
            {
                "periodo": PRESET_CUSTOM,
                "data_inicio": "2025-12-01",
                "data_fim": "2025-12-01",
            },
            _bahia(2025, 12, 1, 0, 0),
        )

        assert selection.period.effective_days == 0.0
        assert time_aggregate(selection.period, [6.0]).equivalent_beds is None

    def test_complete_window_uses_inclusive_civil_days_as_denominator(self) -> None:
        selection = _parse(
            {"periodo": PRESET_PREVIOUS_MONTH}, _bahia(2028, 3, 5, 9, 0)
        )

        assert selection.period.start == date(2028, 2, 1)
        assert selection.period.end == date(2028, 2, 29)
        assert time_aggregate(selection.period, [24.0]).equivalent_beds == (
            pytest.approx(1.0 / 29.0)
        )


class TestComparisonWindow:
    """D7: the default month compares with the preceding civil month."""

    def test_previous_month_compares_with_the_preceding_calendar_month(
        self,
    ) -> None:
        selection = _parse({}, _bahia(2025, 12, 8, 10, 0))

        window = comparison_window(selection)

        assert window is not None
        assert window.start == date(2025, 10, 1)
        assert window.end == date(2025, 10, 31)
        assert window.is_partial is False

    def test_previous_month_across_the_year_boundary(self) -> None:
        selection = _parse({}, _bahia(2026, 1, 4))

        window = comparison_window(selection)

        assert window is not None
        assert window.start == date(2025, 11, 1)
        assert window.end == date(2025, 11, 30)

    def test_last_90_days_compare_with_the_immediately_preceding_90_days(
        self,
    ) -> None:
        selection = _parse(
            {"periodo": PRESET_LAST_90_DAYS}, _bahia(2026, 3, 1, 8, 0)
        )

        window = comparison_window(selection)

        assert window is not None
        assert window.effective_days == 90.0
        assert window.end == date(2025, 11, 30)
        assert window.start == date(2025, 9, 2)

    def test_last_12_months_compare_with_the_same_number_of_days(self) -> None:
        selection = _parse(
            {"periodo": PRESET_LAST_12_MONTHS}, _bahia(2025, 12, 8)
        )

        window = comparison_window(selection)

        assert window is not None
        selected_days = (selection.period.end - selection.period.start).days + 1
        previous_days = (window.end - window.start).days + 1
        assert selected_days == previous_days
        assert window.end == date(2024, 11, 30)

    def test_complete_custom_window_compares_with_equal_number_of_days(
        self,
    ) -> None:
        selection = _parse(
            {
                "periodo": PRESET_CUSTOM,
                "data_inicio": "2025-11-05",
                "data_fim": "2025-11-11",
            },
            _bahia(2025, 11, 20),
        )

        window = comparison_window(selection)

        assert window is not None
        assert window.start == date(2025, 10, 29)
        assert window.end == date(2025, 11, 4)

    def test_partial_periods_have_no_comparison_window(self) -> None:
        current = _parse(
            {"periodo": PRESET_CURRENT_MONTH}, _bahia(2025, 12, 8, 10, 0)
        )
        custom = _parse(
            {
                "periodo": PRESET_CUSTOM,
                "data_inicio": "2025-12-06",
                "data_fim": "2025-12-08",
            },
            _bahia(2025, 12, 8, 10, 0),
        )

        assert comparison_window(current) is None
        assert comparison_window(custom) is None


class TestPeriodSelectionValueObject:
    """The selection exposes the period it governs, without hidden windows."""

    def test_selection_reports_its_own_period_and_labels(self) -> None:
        period = AnalysisPeriod(start=date(2025, 11, 1), end=date(2025, 11, 30))
        selection = PeriodSelection(
            preset=PRESET_PREVIOUS_MONTH,
            grouping=GROUPING_MONTHLY,
            period=period,
        )

        assert selection.period is period
        assert selection.is_partial is period.is_partial
        assert selection.start == period.start
        assert selection.end == period.end
        assert "mês" in selection.preset_label.lower()
        assert selection.grouping_label
