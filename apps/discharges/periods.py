"""Period presets, custom windows and comparison windows for the exit cohort.

PMDS-S3 D7: one selection governs every card, table and trend of the page.
The presets are explicitly delimited ``America/Bahia`` civil dates:

- ``previous_month`` (default): the last whole local calendar month;
- ``current_month``: the first day of this month up to the frozen ``as_of``;
- ``last_90_days``: 90 complete civil days ending yesterday;
- ``last_12_months``: 12 complete civil months ending on the previous month;
- ``custom``: inclusive dates up to today, at most 366 civil days.

``as_of`` is captured once per request. A window that includes today is
partial and caps the cohort at that instant; its ``T`` is the elapsed local
time since the window start (see ``AnalysisPeriod``).

Malformed values raise ``PeriodSelectionError`` so the caller can reject the
request with an actionable message before any analytical query: unknown
preset or grouping, an explicitly present but empty value, missing or
impossible custom dates, future dates, inverted order or an excessive span
are never replaced by a silent default. Only an absent parameter falls back
to ``DEFAULT_PRESET``/``DEFAULT_GROUPING``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Mapping

from django.utils import timezone

from apps.discharges.indicators import BAHIA_TZ, AnalysisPeriod, previous_complete_month

PRESET_PREVIOUS_MONTH = "previous_month"
PRESET_CURRENT_MONTH = "current_month"
PRESET_LAST_90_DAYS = "last_90_days"
PRESET_LAST_12_MONTHS = "last_12_months"
PRESET_CUSTOM = "custom"
DEFAULT_PRESET = PRESET_PREVIOUS_MONTH

GROUPING_WEEKLY = "weekly"
GROUPING_MONTHLY = "monthly"
DEFAULT_GROUPING = GROUPING_WEEKLY

PERIOD_PARAM = "periodo"
GROUPING_PARAM = "agrupamento"
CUSTOM_START_PARAM = "data_inicio"
CUSTOM_END_PARAM = "data_fim"
PERIOD_PARAM_NAMES: tuple[str, ...] = (
    PERIOD_PARAM,
    GROUPING_PARAM,
    CUSTOM_START_PARAM,
    CUSTOM_END_PARAM,
)

CUSTOM_DATE_FORMAT = "%Y-%m-%d"
LAST_90_DAYS = 90
LAST_12_MONTHS = 12
MAX_CUSTOM_DAYS = 366

PRESET_LABELS: dict[str, str] = {
    PRESET_PREVIOUS_MONTH: "Mês anterior (completo)",
    PRESET_CURRENT_MONTH: "Mês atual (parcial)",
    PRESET_LAST_90_DAYS: "Últimos 90 dias completos",
    PRESET_LAST_12_MONTHS: "Últimos 12 meses completos",
    PRESET_CUSTOM: "Intervalo personalizado",
}

GROUPING_LABELS: dict[str, str] = {
    GROUPING_WEEKLY: "Semanal (segunda a domingo)",
    GROUPING_MONTHLY: "Mensal",
}

CUSTOM_START_LABEL = "Data inicial"
CUSTOM_END_LABEL = "Data final"


class PeriodSelectionError(ValueError):
    """Rejected period request; ``field`` names the control to fix."""

    def __init__(self, message: str, *, field: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class PeriodSelection:
    """The single window and grouping that govern one page rendering."""

    preset: str
    grouping: str
    period: AnalysisPeriod

    @property
    def preset_label(self) -> str:
        return PRESET_LABELS[self.preset]

    @property
    def grouping_label(self) -> str:
        return GROUPING_LABELS[self.grouping]

    @property
    def start(self) -> date:
        return self.period.start

    @property
    def end(self) -> date:
        return self.period.end

    @property
    def is_partial(self) -> bool:
        return self.period.is_partial


def _months_before(first_day: date, months: int) -> date:
    month_index = first_day.year * 12 + (first_day.month - 1) - months
    return date(month_index // 12, month_index % 12 + 1, 1)


def _selector_value(params: Mapping[str, str], key: str) -> str | None:
    """Stripped selector text, or ``None`` when the parameter is absent.

    An absent parameter is the documented default; a present but empty or
    whitespace-only value is an explicit malformed request and must be
    rejected instead of taking the default silently.
    """
    if key not in params:
        return None
    return (params.get(key) or "").strip()


def _parse_custom_date(params: Mapping[str, str], key: str, label: str) -> date:
    raw = _selector_value(params, key) or ""
    if not raw:
        raise PeriodSelectionError(
            f"{label}: informe uma data no formato AAAA-MM-DD.", field=key
        )
    try:
        return datetime.strptime(raw, CUSTOM_DATE_FORMAT).date()
    except ValueError as error:
        raise PeriodSelectionError(
            f"{label}: data inválida ou inexistente. Use o formato AAAA-MM-DD.",
            field=key,
        ) from error


def _custom_period(
    params: Mapping[str, str], today: date, as_of: datetime
) -> AnalysisPeriod:
    start = _parse_custom_date(params, CUSTOM_START_PARAM, CUSTOM_START_LABEL)
    end = _parse_custom_date(params, CUSTOM_END_PARAM, CUSTOM_END_LABEL)

    if start > end:
        raise PeriodSelectionError(
            "A data inicial deve ser anterior ou igual à data final.",
            field=CUSTOM_START_PARAM,
        )
    if end > today:
        raise PeriodSelectionError(
            "A data final não pode estar no futuro.", field=CUSTOM_END_PARAM
        )
    span_days = (end - start).days + 1
    if span_days > MAX_CUSTOM_DAYS:
        raise PeriodSelectionError(
            f"O intervalo personalizado não pode exceder {MAX_CUSTOM_DAYS} dias "
            f"corridos (informado: {span_days}).",
            field=CUSTOM_END_PARAM,
        )
    # A window that reaches today is partial: it is capped at ``as_of`` and its
    # ``T`` is the elapsed local time instead of invented complete days.
    return AnalysisPeriod(
        start=start,
        end=end,
        as_of=as_of if end == today else None,
    )


def _preset_period(
    preset: str, params: Mapping[str, str], as_of: datetime
) -> AnalysisPeriod:
    today = timezone.localdate(as_of, timezone=BAHIA_TZ)

    if preset == PRESET_PREVIOUS_MONTH:
        return previous_complete_month(as_of)
    if preset == PRESET_CURRENT_MONTH:
        return AnalysisPeriod(start=today.replace(day=1), end=today, as_of=as_of)
    if preset == PRESET_LAST_90_DAYS:
        end = today - timedelta(days=1)
        return AnalysisPeriod(start=end - timedelta(days=LAST_90_DAYS - 1), end=end)
    if preset == PRESET_LAST_12_MONTHS:
        end = today.replace(day=1) - timedelta(days=1)
        start = _months_before(end.replace(day=1), LAST_12_MONTHS - 1)
        return AnalysisPeriod(start=start, end=end)
    return _custom_period(params, today, as_of)


def parse_period_selection(
    params: Mapping[str, str], as_of: datetime
) -> PeriodSelection:
    """Resolve the request parameters into one validated selection."""
    preset_raw = _selector_value(params, PERIOD_PARAM)
    preset = DEFAULT_PRESET if preset_raw is None else preset_raw
    if preset not in PRESET_LABELS:
        raise PeriodSelectionError(
            "Período inválido. Selecione um dos períodos disponíveis.",
            field=PERIOD_PARAM,
        )

    grouping_raw = _selector_value(params, GROUPING_PARAM)
    grouping = DEFAULT_GROUPING if grouping_raw is None else grouping_raw
    if grouping not in GROUPING_LABELS:
        raise PeriodSelectionError(
            "Agrupamento inválido. Selecione agrupamento semanal ou mensal.",
            field=GROUPING_PARAM,
        )

    return PeriodSelection(
        preset=preset,
        grouping=grouping,
        period=_preset_period(preset, params, as_of),
    )


def comparison_window(selection: PeriodSelection) -> AnalysisPeriod | None:
    """Immediately preceding comparison window, or ``None`` when partial.

    ``previous_month`` compares with the preceding civil month; every other
    complete window compares with the same number of immediately preceding
    civil days (D7). A partial window has no complete predecessor, so no
    misleading delta can be produced for it.
    """
    period = selection.period
    if period.is_partial:
        return None
    if selection.preset == PRESET_PREVIOUS_MONTH:
        return previous_complete_month(period.start_at)
    days = (period.end - period.start).days + 1
    end = period.start - timedelta(days=1)
    return AnalysisPeriod(start=end - timedelta(days=days - 1), end=end)
