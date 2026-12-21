"""Services portal views: dashboard, census, risk monitor, ingestion metrics.

Slice S2: Dashboard with operational stats (demo data).
Slice DRD-S1: Dashboard with real DB queries.
Slice IRMD-S6: Ingestion metric cards on dashboard and metrics page route.
Slice RPSA-S6: Permission-protected reconciliation review (queue, detail,
ephemeral streamed CSV). Patient name and record number appear only in the
authorized rendering/CSV lookup — never in logs or persisted files.
"""

from __future__ import annotations

import csv
import logging
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from io import BytesIO
from itertools import groupby
from typing import Any, Iterator
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import openpyxl
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, Paginator
from django.db.models import (
    CharField,
    Count,
    F,
    Func,
    IntegerField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Cast, Coalesce, ExtractHour, TruncDate
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.admissions.models import DailyAdmissionCount
from apps.census.models import (
    BedStatus,
    CensusSnapshot,
    OfficialCensusRecord,
    PatientMovement,
    Specialty,
    Ward,
)
from apps.census.services import MINIMUM_CENSUS_SECTORS
from apps.deaths.models import DailyDeathCount, DeathRecord
from apps.discharges.indicators import hospital_indicators, previous_complete_month
from apps.discharges.models import DischargeRecord
from apps.discharges.periods import (
    DEFAULT_GROUPING,
    DEFAULT_PRESET,
    GROUPING_LABELS,
    GROUPING_PARAM,
    PERIOD_PARAM,
    PERIOD_PARAM_NAMES,
    PRESET_LABELS,
    PRESET_PREVIOUS_MONTH,
    PeriodSelectionError,
    comparison_window,
    parse_period_selection,
)
from apps.discharges.sector_indicators import (
    UNKNOWN_SECTOR_KEY,
    UnknownSectorError,
    build_sector_projection,
    load_attributed_exits,
    resolve_sector_selection,
    sector_projection,
)
from apps.discharges.trends import (
    build_scope_comparison,
    build_trend,
    trend_chart_data,
)
from apps.ingestion.extractors.patient_flow_snapshot import (
    OUTCOME_RECENT_ENCOUNTER_WITHOUT_ADMISSION,
)
from apps.ingestion.models import (
    CensusExecutionBatch,
    FinalRunFailure,
    IngestionRun,
    IngestionRunAttempt,
    IngestionRunStageMetric,
)
from apps.ingestion.patient_flow_findings import (
    CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE,
    CODE_SUSPECTED_LEGACY_RESIDUAL,
    PatientFindingInput,
    build_patient_flow_findings,
)
from apps.ingestion.pipeline_health import (
    ENCOUNTER_FALLBACK_STAGE,
    STALE_ENQUEUE_OUTCOME_LABELS,
    STALE_SUSPICION_KIND_LABELS,
)
from apps.patients.models import (
    EXIT_HOSPITAL_DISCHARGE,
    RECONCILIATION_STATUS_ALREADY_RECONCILED,
    RECONCILIATION_STATUS_AMBIGUOUS,
    RECONCILIATION_STATUS_CONFLICT,
    RECONCILIATION_STATUS_INVALID_EXIT_DATETIME,
    RECONCILIATION_STATUS_PATIENT_NOT_FOUND,
    RECONCILIATION_STATUS_PENDING,
    RECONCILIATION_STATUS_RECONCILED,
    Admission,
    Patient,
    ReconciliationEvent,
    StaleAdmissionCase,
)
from apps.patients.reconciliation import (
    EVIDENCE_SOURCE_DEATH_RECORD,
    EVIDENCE_SOURCE_DISCHARGE_RECORD,
    admission_has_date_only_closure,
    event_is_date_only_exit,
    event_undoes_date_only_exit,
)

logger = logging.getLogger(__name__)

# RPSA-S8: discharge/exit indicators are always evaluated on explicit
# America/Bahia local dates — never an inherited default timezone.
BAHIA_TZ = ZoneInfo("America/Bahia")

# SCPED-S1: the primary chart shows one management series — effective
# patient exits captured by DischargeRecord.saida_em.
EXIT_SERIES_LABEL = "Saídas efetivas (saida_em)"

# SCPED-S2: the per-date exit list labels each row's reconciliation
# outcome with the same vocabulary the protected review queue uses.
_DISCHARGE_STATUS_LABELS: dict[str, str] = {
    RECONCILIATION_STATUS_PENDING: "Pendente",
    RECONCILIATION_STATUS_RECONCILED: "Reconciliada",
    RECONCILIATION_STATUS_ALREADY_RECONCILED: "Já reconciliada",
    RECONCILIATION_STATUS_PATIENT_NOT_FOUND: "Paciente não localizado",
    RECONCILIATION_STATUS_AMBIGUOUS: "Ambíguo",
    RECONCILIATION_STATUS_CONFLICT: "Conflito",
    RECONCILIATION_STATUS_INVALID_EXIT_DATETIME: "Data de saída inválida",
}


def _captured_exits_on(day: date) -> int:
    """Count source-captured effective exits (``saida_em``) on one Bahia date.

    SCPED-S2: the management card reads discharge evidence directly,
    regardless of reconciliation status — never the canonical aggregate
    and never ``alta_em`` without an effective exit.
    """
    return (
        DischargeRecord.objects.filter(saida_em__isnull=False)
        .annotate(exit_day=TruncDate("saida_em", tzinfo=BAHIA_TZ))
        .filter(exit_day=day)
        .count()
    )


@require_GET
def census_sync_badge(request: HttpRequest) -> HttpResponse:
    """Serve the self-rearming topbar census badge fragment (TCF-S2).

    Manual auth instead of ``@login_required``: the decorator would 302 to
    the login page, HTMX would follow the redirect via AJAX and swap the
    whole login page inside the badge. A plain 401 (empty body) makes HTMX
    skip the swap (4xx), leaving the badge frozen until the next full
    navigation — which then leads to the login flow as usual.
    """
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    # RequestContext runs the context processors, so the fragment consumes
    # the census_sync_* keys with the same single aggregate query as the
    # page render (no presentation logic duplicated).
    return render(request, "includes/topbar_sync.html")


@login_required
def dashboard(request: HttpRequest) -> HttpResponse:
    """Main dashboard with operational indicators from real DB queries.

    Displays current inpatient census from latest CensusSnapshot,
    total registered patients, today's captured exits, and data collection
    status. SCPED-S2: the exit card counts ``DischargeRecord.saida_em`` on
    today's Bahia date regardless of reconciliation — medical summaries
    and canonical comparisons live on the protected quality surface.
    """
    latest = CensusSnapshot.objects.aggregate(latest=Max("captured_at"))["latest"]

    if latest is not None:
        snapshots = CensusSnapshot.objects.filter(captured_at=latest)
        internados = snapshots.filter(bed_status=BedStatus.OCCUPIED).count()
        setores = snapshots.values("setor").distinct().count()
        ultima_varredura = timezone.localtime(latest).strftime("%d/%m/%Y %H:%M")
    else:
        internados = 0
        setores = 0
        ultima_varredura = "Nenhum dado disponível"

    cadastrados = Patient.objects.count()
    today = timezone.localdate(timezone=BAHIA_TZ)
    saidas_hoje = _captured_exits_on(today)

    # Daily stats (collected retroactively — latest available date)
    adm_entry = DailyAdmissionCount.objects.order_by("-date").first()
    death_entry = DailyDeathCount.objects.order_by("-date").first()
    ofcensus_entry = OfficialCensusRecord.objects.order_by("-date").first()

    stats = {
        "internados": internados,
        "cadastrados": cadastrados,
        "saidas_hoje": saidas_hoje,
        "admissoes": adm_entry.count if adm_entry else 0,
        "admissoes_date": adm_entry.date if adm_entry else today,
        "obitos": death_entry.count if death_entry else 0,
        "obitos_date": death_entry.date if death_entry else today,
        "censo_oficial": (
            OfficialCensusRecord.objects.filter(
                date=ofcensus_entry.date
            ).count() if ofcensus_entry else 0
        ),
        "censo_oficial_date": ofcensus_entry.date if ofcensus_entry else today,
    }

    # ── IRMD-S6: Ingestion metrics for last 24h ──────────────────────
    ingestion_stats = _compute_ingestion_stats()

    context = {
        "page_title": "Dashboard",
        "stats": stats,
        "coleta": {
            "setores": setores,
            "ultima_varredura": ultima_varredura,
        },
        "ingestion_stats": ingestion_stats,
    }
    return render(request, "services_portal/dashboard.html", context)


@login_required
def discharge_list(request: HttpRequest) -> HttpResponse:
    """Per-date list of captured patient exits for one Bahia local date.

    SCPED-S2: rows come from ``DischargeRecord.saida_em`` on the selected
    ``America/Bahia`` date (default: today) regardless of reconciliation
    status, so the list count matches the management chart for the same
    date. The legacy ``DailyDischargeCount`` count/records/raw_data link is
    intentionally gone.
    """
    date_str = request.GET.get("date", "").strip()
    selected_date = None
    if date_str:
        try:
            selected_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            selected_date = None
    if selected_date is None:
        selected_date = timezone.localdate(timezone=BAHIA_TZ)

    # Explicit America/Bahia day boundaries; Bahia has no DST so the
    # wall-clock slice is unambiguous. Rows become plain dicts so the
    # template never receives the legacy daily_count/records/raw_data
    # relationship (R5).
    day_start = datetime(
        selected_date.year, selected_date.month, selected_date.day,
        tzinfo=BAHIA_TZ,
    )
    day_end = day_start + timedelta(days=1)
    rows_qs = (
        DischargeRecord.objects.filter(
            saida_em__isnull=False,
            saida_em__gte=day_start,
            saida_em__lt=day_end,
        ).order_by("saida_em", "pk")
    )
    records: list[dict[str, str]] = [
        {
            "prontuario": r.prontuario,
            "nome": r.nome,
            "data_internacao": r.data_internacao,
            # Local Bahia wall-clock exit instant, formatted for the table.
            "saida_em_display": timezone.localtime(
                r.saida_em, timezone=BAHIA_TZ
            ).strftime("%d/%m/%Y %H:%M"),
            "leito": r.leito,
            "especialidade": r.especialidade,
            "reconciliation_display": _DISCHARGE_STATUS_LABELS.get(
                r.reconciliation_status, r.reconciliation_status
            ),
        }
        for r in rows_qs
    ]

    return render(request, "services_portal/discharge_list.html", {
        "page_title": "Altas",
        "date": selected_date,
        "count": len(records),
        "records": records,
    })


@login_required
def admission_list(request: HttpRequest) -> HttpResponse:
    date_str = request.GET.get("date", "").strip()
    if date_str:
        try:
            selected_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            selected_date = None
    else:
        selected_date = None

    if selected_date:
        entry = DailyAdmissionCount.objects.filter(date=selected_date).first()
    else:
        entry = DailyAdmissionCount.objects.order_by("-date").first()
        selected_date = entry.date if entry else timezone.localdate()

    records, columns = _admission_records_for_template(entry)
    return render(request, "services_portal/admission_list.html", {
        "page_title": "Admissões",
        "date": selected_date,
        "count": entry.count if entry else 0,
        "records": records,
        "columns": columns,
    })


@login_required
def death_list(request: HttpRequest) -> HttpResponse:
    date_str = request.GET.get("date", "").strip()
    if date_str:
        try:
            selected_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            selected_date = None
    else:
        selected_date = None

    if selected_date:
        entry = DailyDeathCount.objects.filter(date=selected_date).first()
    else:
        entry = DailyDeathCount.objects.order_by("-date").first()
        selected_date = entry.date if entry else timezone.localdate()

    records, columns = _death_records_for_template(entry)
    return render(request, "services_portal/death_list.html", {
        "page_title": "Óbitos",
        "date": selected_date,
        "count": entry.count if entry else 0,
        "records": records,
        "columns": columns,
    })


@login_required
def admission_chart(request: HttpRequest) -> HttpResponse:
    """Admission chart page with daily bars and weekday averages.

    Query parameter:
        ?dias=N  — number of days to display (default: 90)

    Data is sourced from DailyAdmissionCount and excludes today
    (in-progress day).
    """
    dias = _parse_dias_param(request)
    context = _daily_count_chart_context(
        model=DailyAdmissionCount,
        dias=dias,
        dataset_label="Admissões",
        page_title="Admissões por Dia",
        daily_chart_title="Admissões por Dia",
        weekday_chart_title="Média de Admissões por Dia da Semana",
        list_url_name="services_portal:admission_list",
        list_link_label="Ver lista de admissões",
    )
    return render(request, "services_portal/daily_event_chart.html", context)


@login_required
def death_chart(request: HttpRequest) -> HttpResponse:
    """Death chart page with daily bars and weekday averages.

    Query parameter:
        ?dias=N  — number of days to display (default: 90)

    Data is sourced from DailyDeathCount and excludes today
    (in-progress day).
    """
    dias = _parse_dias_param(request)
    context = _daily_count_chart_context(
        model=DailyDeathCount,
        dias=dias,
        dataset_label="Óbitos",
        page_title="Óbitos por Dia",
        daily_chart_title="Óbitos por Dia",
        weekday_chart_title="Média de Óbitos por Dia da Semana",
        list_url_name="services_portal:death_list",
        list_link_label="Ver lista de óbitos",
    )
    return render(request, "services_portal/daily_event_chart.html", context)


@login_required
def official_census_list(request: HttpRequest) -> HttpResponse:
    date_str = request.GET.get("date", "").strip()
    if date_str:
        try:
            selected_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            selected_date = None
    else:
        selected_date = None

    if selected_date:
        records = OfficialCensusRecord.objects.filter(date=selected_date)
    else:
        latest = OfficialCensusRecord.objects.order_by("-date").first()
        if latest:
            selected_date = latest.date
            records = OfficialCensusRecord.objects.filter(date=selected_date)
        else:
            selected_date = timezone.localdate()
            records = OfficialCensusRecord.objects.none()

    # ── Filter by unidade (setor) ────────────────────────────────────
    unidade_filter = request.GET.get("unidade", "").strip()
    if unidade_filter:
        records = records.filter(unidade=unidade_filter)

    # ── Filter by especialidade ──────────────────────────────────────
    especialidade_filter = request.GET.get("especialidade", "").strip()
    if especialidade_filter:
        records = records.filter(especialidade=especialidade_filter)

    # ── Annotate numeric tempo_internacao for proper integer ordering ─
    # The raw field is a string like "5 dias". We extract digits via
    # regexp_replace, NULLIF empty -> NULL, CAST to integer, COALESCE to 0.
    tempo_numeric = Coalesce(
        Cast(
            Func(
                Func(
                    F("tempo_internacao"),
                    Value(r"\D"),
                    Value(""),
                    Value("g"),
                    function="regexp_replace",
                ),
                Value(""),
                function="NULLIF",
            ),
            output_field=IntegerField(),
        ),
        Value(0),
        output_field=IntegerField(),
    )
    records = records.annotate(tempo_internacao_numeric=tempo_numeric)

    # ── Ordering ─────────────────────────────────────────────────────
    ordering = request.GET.get("ordenar", "").strip()
    if ordering == "tempo_asc":
        records = records.order_by("tempo_internacao_numeric")
    elif ordering == "tempo_desc":
        records = records.order_by("-tempo_internacao_numeric")
    elif ordering == "unidade":
        records = records.order_by("unidade", "quarto_leito")
    elif ordering == "especialidade":
        records = records.order_by("especialidade", "unidade")
    else:
        records = records.order_by("id")

    # ── Distinct values for filter dropdowns ─────────────────────────
    # Build ward name map from the bed catalog
    ward_map: dict[str, str] = {
        w.source_code: w.name
        for w in Ward.objects.all()
    }

    unidade_codes = list(
        OfficialCensusRecord.objects.filter(date=selected_date)
        .values_list("unidade", flat=True)
        .distinct()
        .order_by("unidade")
    )
    unidade_options = [
        {
            "value": code,
            "label": ward_map.get(code, code),
        }
        for code in unidade_codes
    ]
    especialidade_options = list(
        OfficialCensusRecord.objects.filter(date=selected_date)
        .values_list("especialidade", flat=True)
        .distinct()
        .order_by("especialidade")
    )

    # ── Resolve specialty codes ←→ full names ───────────────────────
    specialty_code_to_name: dict[str, str] = {
        s.code: s.name
        for s in Specialty.objects.all()
    }
    specialty_name_to_code: dict[str, str] = {
        s.name: s.code
        for s in Specialty.objects.all()
    }

    def _resolve_especialidade(raw: str) -> tuple[str, str]:
        """Return (sigla, nome_completo) given either a code or full name."""
        if raw in specialty_code_to_name:
            return raw, specialty_code_to_name[raw]
        if raw in specialty_name_to_code:
            return specialty_name_to_code[raw], raw
        return raw, raw

    # Annotate each record with ward name and specialty sigla/name for display
    records_list: list[Any] = list(records)
    for r in records_list:
        r.unidade_nome = ward_map.get(r.unidade, r.unidade)
        sigla, nome = _resolve_especialidade(r.especialidade)
        r.especialidade_sigla = sigla
        r.especialidade_nome = nome

    # ── Look up internal Patient IDs for direct linking ──────────────
    prontuarios = [r.prontuario for r in records_list if r.prontuario]
    patient_map: dict[str, int] = {}
    if prontuarios:
        patient_map = {
            p.patient_source_key: p.pk
            for p in Patient.objects.filter(patient_source_key__in=prontuarios)
        }
    for r in records_list:
        r.patient_id = patient_map.get(r.prontuario)

    columns = [
        "prontuario", "nome", "unidade", "quarto_leito",
        "data_internacao", "tempo_internacao", "especialidade",
    ]

    return render(request, "services_portal/official_census_list.html", {
        "page_title": "Censo Oficial",
        "date": selected_date,
        "count": len(records_list),
        "records": records_list,
        "columns": columns,
        "unidade_options": unidade_options,
        "unidade_filter": unidade_filter,
        "especialidade_options": especialidade_options,
        "especialidade_filter": especialidade_filter,
        "ordering": ordering,
    })


@login_required
def discharge_chart(request: HttpRequest) -> HttpResponse:
    """Discharge chart page with one daily exit series and moving averages.

    Query parameter:
        ?dias=N  — number of consecutive calendar days (default: 90).

    SCPED-S1: the single management series counts ``DischargeRecord.saida_em``
    on explicit ``America/Bahia`` local dates, regardless of reconciliation
    status. The axis is the full requested calendar window ending yesterday;
    days without captured exits stay on the axis as zero and participate in
    the moving/weekday averages. Medical summaries (``alta_em``) no longer
    appear on this primary chart.
    """
    dias = _parse_dias_param(request)

    request_as_of = timezone.now()
    today = timezone.localdate(request_as_of, timezone=BAHIA_TZ)
    window_start = today - timedelta(days=dias)
    axis_dates = [
        window_start + timedelta(days=i)
        for i in range(dias)
    ]

    exits_by_day = dict(
        DischargeRecord.objects
        .filter(saida_em__isnull=False)
        .annotate(exit_day=TruncDate("saida_em", tzinfo=BAHIA_TZ))
        .filter(exit_day__gte=window_start, exit_day__lt=today)
        .values("exit_day")
        .annotate(total=Count("id"))
        .values_list("exit_day", "total")
    )
    counts = [exits_by_day.get(day, 0) for day in axis_dates]

    # DWI-S1: weekend flags and weekday abbreviations for per-bar coloring.
    _WEEKDAY_ABBR = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
    weekend_flags = [day.weekday() >= 5 for day in axis_dates]
    weekday_short = [_WEEKDAY_ABBR[day.weekday()] for day in axis_dates]

    chart_data = {
        "labels": [day.strftime("%d/%m/%Y") for day in axis_dates],
        "counts": counts,
        "exit_series_label": EXIT_SERIES_LABEL,
        "has_data": any(c > 0 for c in counts),
        "sma7": _moving_average(counts, 7),
        "ema7": _exponential_moving_average(counts, 7),
        "sma30": _moving_average(counts, 30),
        "weekend_flags": weekend_flags,
        "weekday_short": weekday_short,
    }

    weekday_avg = _weekday_average_for_axis(axis_dates, counts)

    # ── Distribuicao horaria por especialidade ─────────────────────
    # Parse separate date range for hourly data. R5: the analysis uses the
    # effective-exit time (``saida_em``) with explicit America/Bahia days.
    raw_hour_start = request.GET.get("h_start", "")
    raw_hour_end = request.GET.get("h_end", "")

    try:
        h_start = (
            datetime.strptime(raw_hour_start, "%Y-%m-%d").date()
            if raw_hour_start else None
        )
    except (ValueError, TypeError):
        h_start = None

    try:
        h_end = (
            datetime.strptime(raw_hour_end, "%Y-%m-%d").date()
            if raw_hour_end else None
        )
    except (ValueError, TypeError):
        h_end = None

    if not h_start:
        h_start = today - timedelta(days=14)
    if not h_end:
        h_end = today

    # Format for the date inputs
    h_start_str = h_start.isoformat()
    h_end_str = h_end.isoformat()

    hourly_qs = (
        DischargeRecord.objects
        .filter(saida_em__isnull=False)
        .annotate(
            exit_day=TruncDate("saida_em", tzinfo=BAHIA_TZ),
            hora=ExtractHour("saida_em", tzinfo=BAHIA_TZ),
        )
        .filter(exit_day__gte=h_start, exit_day__lte=h_end)
        .values("hora", "especialidade")
        .annotate(total=Count("id"))
        .order_by("hora", "especialidade")
    )

    # Build hour × specialty matrix
    specialties: set[str] = set()
    hour_data: list[dict] = list(hourly_qs)
    for row in hour_data:
        if row["especialidade"]:
            specialties.add(row["especialidade"])

    sorted_specialties = sorted(specialties)
    hour_dist: dict[str, list[int]] = {esp: [0] * 24 for esp in sorted_specialties}
    for row in hour_data:
        esp = row["especialidade"]
        h = row["hora"]
        if esp and h is not None and 0 <= h <= 23:
            hour_dist[esp][h] = row["total"]

    # Hour labels
    hour_labels = [f"{h:02d}h" for h in range(24)]

    # Build table: total, after 16h, % after 16h
    hourly_table: list[dict[str, Any]] = []
    for esp in sorted_specialties:
        vals = hour_dist[esp]
        total = sum(vals)
        after_16 = sum(vals[16:])
        pct = round(after_16 / total * 100, 1) if total else 0.0
        hourly_table.append({
            "especialidade": esp,
            "total": total,
            "after_16": after_16,
            "pct": pct,
        })
    hourly_table.sort(key=lambda r: -r["pct"])

    # PMDS-S3: compact entry to the dedicated analysis. It repeats only the
    # PMDS-S1 temporal projection of the previous complete month (no census
    # attribution, no sector resolver) and never inherits ``?dias=``.
    summary_period = previous_complete_month(request_as_of)
    summary = hospital_indicators(summary_period)

    context = {
        "page_title": "Altas por Dia",
        "chart_data": chart_data,
        "weekday_avg": weekday_avg,
        "dias": dias,
        "period_options": [30, 60, 90, 180, 365],
        "hour_labels": hour_labels,
        "hour_dist": hour_dist,
        "sorted_specialties": sorted_specialties,
        "hourly_table": hourly_table,
        "h_start": h_start_str,
        "h_end": h_end_str,
        "previous_month_summary": {
            "period": summary_period,
            "median_hours": summary.median_hours,
            "captured": summary.partition.captured,
            "valid": summary.partition.valid,
            "has_valid": summary.has_valid_intervals,
            "url": reverse("services_portal:post_medical_discharge_indicators")
            + "?"
            + urlencode({"periodo": PRESET_PREVIOUS_MONTH}),
        },
    }
    return render(request, "services_portal/discharge_chart.html", context)


@login_required
@require_GET
def post_medical_discharge_indicators(request: HttpRequest) -> HttpResponse:
    """Hospital and historical-sector indicators for one selected period.

    PMDS-S1 provides the temporal hospital projection and PMDS-S2 the
    conservative last-census sector attribution. PMDS-S3 adds the period
    presets/custom window, the preceding-window comparison and the weekly or
    monthly trend, all over the same cohort and the same ``as_of``.

    The request is validated before any analytical query: a malformed period
    or grouping returns an actionable form error, and a sector that does not
    exist in the selected cohort returns an actionable error with a link that
    clears only the sector filter while keeping the period. Nothing here
    writes, contacts the legacy system or renders patient identity.
    """
    as_of = timezone.now()
    form_values = {
        name: (request.GET.get(name) or "").strip() for name in PERIOD_PARAM_NAMES
    }
    period_query = urlencode(
        {name: value for name, value in form_values.items() if value}
    )
    clear_sector_url = request.path + (f"?{period_query}" if period_query else "")
    sector_link_prefix = request.path + (
        f"?{period_query}&" if period_query else "?"
    )
    context: dict[str, Any] = {
        "page_title": "Permanência após alta médica",
        "unknown_sector_key": UNKNOWN_SECTOR_KEY,
        "minimum_census_sectors": MINIMUM_CENSUS_SECTORS,
        # Only aggregated indicators reach the template; the frozen
        # instant is shown so a later source correction stays traceable.
        "as_of_local": timezone.localtime(as_of, BAHIA_TZ),
        "preset_options": tuple(PRESET_LABELS.items()),
        "grouping_options": tuple(GROUPING_LABELS.items()),
        "form_values": form_values,
        "selected_preset": form_values[PERIOD_PARAM] or DEFAULT_PRESET,
        "selected_grouping": form_values[GROUPING_PARAM] or DEFAULT_GROUPING,
        "analysis_url": request.path,
        "clear_sector_url": clear_sector_url,
        "sector_link_prefix": sector_link_prefix,
    }

    try:
        selection = parse_period_selection(request.GET, as_of)
    except PeriodSelectionError as error:
        context["period_error"] = str(error)
        context["period_error_field"] = error.field
        return _render_indicators_page(request, context, status=400)

    attributed = load_attributed_exits(selection.period)
    projection = build_sector_projection(selection.period, attributed)
    context.update(
        {
            "selection": selection,
            "indicators": projection.hospital,
            "projection": projection,
        }
    )

    try:
        selected_row = resolve_sector_selection(
            projection, request.GET.get("setor", "")
        )
    except UnknownSectorError as error:
        context["sector_error"] = str(error)
        return _render_indicators_page(request, context, status=400)

    comparison_period = comparison_window(selection)
    selected_comparison = None
    hospital_comparison = None
    if comparison_period is not None:
        previous = sector_projection(comparison_period)
        selected_comparison = build_scope_comparison(
            comparison_period, previous, selected_row
        )
        hospital_comparison = build_scope_comparison(
            comparison_period, previous, projection.hospital_row
        )

    trend = build_trend(selection, attributed, selected_row)
    context.update(
        {
            "selected_row": selected_row,
            "trend": trend,
            "trend_data": trend_chart_data(trend),
            "comparison_period": comparison_period,
            "selected_comparison": selected_comparison,
            "hospital_comparison": hospital_comparison,
        }
    )
    return _render_indicators_page(request, context)


def _render_indicators_page(
    request: HttpRequest, context: dict[str, Any], *, status: int = 200
) -> HttpResponse:
    """Render the dedicated page as a private, non-cacheable response."""
    response = render(
        request,
        "services_portal/post_medical_discharge_indicators.html",
        context,
        status=status,
    )
    response["Cache-Control"] = "private, no-store"
    return response


def _moving_average(values: list[int], window: int) -> list[float | None]:
    """Calculate simple moving average over `window` days.

    First (window-1) positions are None (insufficient history).
    """
    result: list[float | None] = []
    for i in range(len(values)):
        if i < window - 1:
            result.append(None)
        else:
            window_slice = values[i - window + 1 : i + 1]
            result.append(round(sum(window_slice) / window, 1))
    return result


def _exponential_moving_average(
    values: list[int], span: int
) -> list[float | None]:
    """Calculate exponential moving average with the given span.

    Uses α = 2/(span+1), the common convention that matches pandas.
    The EMA is seeded at position (span-1) with the SMA of the first
    `span` values. Positions before that are None.
    """
    n = len(values)
    result: list[float | None] = [None] * n

    if n < span or span < 1:
        return result

    alpha = 2.0 / (span + 1.0)

    # Seed: SMA of first `span` values at index span-1
    seed_slice = values[:span]
    seed = sum(seed_slice) / len(seed_slice)
    result[span - 1] = round(seed, 1)

    # Compute EMA forward
    ema = seed
    for i in range(span, n):
        ema = alpha * values[i] + (1 - alpha) * ema
        result[i] = round(ema, 1)

    return result


def _parse_dias_param(request: HttpRequest) -> int:
    """Parse ?dias=N from request, defaulting to 90.

    Returns an integer between 1 and 365 (inclusive). Non-numeric,
    zero/negative and above-365 values fall back to 90; the 365-day cap
    keeps the calendar axis, lists and aggregate payload bounded.
    """
    dias_str = request.GET.get("dias", "90").strip()
    try:
        dias = int(dias_str)
        if dias < 1 or dias > 365:
            dias = 90
    except (ValueError, TypeError):
        dias = 90
    return dias


def _daily_count_chart_context(
    model,
    dias: int,
    dataset_label: str,
    page_title: str,
    daily_chart_title: str,
    weekday_chart_title: str,
    list_url_name: str,
    list_link_label: str,
) -> dict:
    """Build shared chart context for admission/death daily event charts.

    Args:
        model: Django model class with date, count fields (DailyAdmissionCount
               or DailyDeathCount).
        dias: Number of days to include (excludes today).
        dataset_label: Label for the chart dataset ("Admissões" or "Óbitos").
        page_title: HTML page title.
        daily_chart_title: Title for the daily bar chart card.
        weekday_chart_title: Title for the weekday average card.
        list_url_name: Named URL for the corresponding list page.
        list_link_label: Button label for the back-to-list link.

    Returns:
        Dict with chart_data, weekday_avg, period_options, and metadata.
    """
    today = timezone.localdate()

    entries = list(
        model.objects.filter(date__lt=today)
        .order_by("-date")[:dias]
    )
    entries.reverse()  # chronological order

    labels = [e.date.strftime("%d/%m/%Y") for e in entries]
    counts = [e.count for e in entries]

    _WEEKDAY_ABBR = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
    weekend_flags = []
    weekday_short = []
    for e in entries:
        wd = e.date.weekday()  # 0=Mon … 6=Sun
        weekend_flags.append(wd >= 5)
        weekday_short.append(_WEEKDAY_ABBR[wd])

    chart_data = {
        "labels": labels,
        "counts": counts,
        "dataset_label": dataset_label,
        "weekend_flags": weekend_flags,
        "weekday_short": weekday_short,
    }

    weekday_avg = _weekday_average(entries)

    from django.urls import reverse
    context = {
        "page_title": page_title,
        "daily_chart_title": daily_chart_title,
        "weekday_chart_title": weekday_chart_title,
        "chart_data": chart_data,
        "weekday_avg": weekday_avg,
        "dias": dias,
        "period_options": [30, 60, 90, 180, 365],
        "list_url": reverse(list_url_name),
        "list_link_label": list_link_label,
        "dataset_label": dataset_label,
    }
    return context


def _weekday_average(entries: list) -> dict:
    """Compute average discharge count per weekday (Seg..Dom).

    Args:
        entries: list of DailyDischargeCount (already filtered for period).

    Returns:
        dict with keys:
            labels: ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom']
            values: [float] average count per weekday (0.0 if no data).
            counts: [int] number of observations per weekday.
    """
    weekday_labels = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
    sums = [0] * 7
    n_days: list[int] = [0] * 7

    for entry in entries:
        wd = entry.date.weekday()  # 0=Mon … 6=Sun
        sums[wd] += entry.count
        n_days[wd] += 1

    values = [
        round(sums[i] / n_days[i], 1) if n_days[i] > 0 else 0.0
        for i in range(7)
    ]

    return {
        "labels": weekday_labels,
        "values": values,
        "counts": n_days,
        "has_data": any(n > 0 for n in n_days),
    }


def _weekday_average_for_axis(dates: list[date], counts: list[int]) -> dict:
    """Weekday averages over a full calendar axis, zero days included.

    SCPED-S1: every axis date contributes one observation to its weekday
    bucket; dates without captured exits contribute zero to the average.
    Only the discharge chart uses this, because its axis is always the full
    requested calendar window rather than database rows.
    """
    weekday_labels = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
    sums = [0] * 7
    n_days: list[int] = [0] * 7

    for day, count in zip(dates, counts, strict=True):
        wd = day.weekday()  # 0=Mon … 6=Sun
        sums[wd] += count
        n_days[wd] += 1

    values = [
        round(sums[i] / n_days[i], 1) if n_days[i] > 0 else 0.0
        for i in range(7)
    ]

    return {
        "labels": weekday_labels,
        "values": values,
        "counts": n_days,
        "has_data": any(c > 0 for c in counts),
    }


def _build_filtered_queryset(
    periodo: str = "24h",
    status: str = "",
    intent: str = "",
    failure_reason: str = "",
):
    """Build a filtered IngestionRun queryset and its aggregated stats.

    Returns a dict with keys:
        runs: the filtered queryset
        stats: dict with total_finished, success_rate, timeout_rate,
               avg_duration_seconds
    """
    now = timezone.now()
    periodo_hours = {"24h": 24, "7d": 7 * 24, "30d": 30 * 24}
    hours = periodo_hours.get(periodo, 24)
    window_start = now - timedelta(hours=hours)

    qs = IngestionRun.objects.filter(finished_at__gte=window_start)

    if status:
        qs = qs.filter(status=status)
    if intent:
        qs = qs.filter(intent=intent)
    if failure_reason:
        qs = qs.filter(failure_reason=failure_reason)

    total = qs.count()

    if total == 0:
        return {
            "runs": IngestionRun.objects.none(),
            "stats": {
                "total_finished": 0,
                "success_rate": 0.0,
                "timeout_rate": 0.0,
                "avg_duration_seconds": 0,
            },
        }

    success_count = qs.filter(status="succeeded").count()
    timeout_count = qs.filter(timed_out=True).count()

    success_rate = round(success_count / total * 100, 1)
    timeout_rate = round(timeout_count / total * 100, 1)

    runs_with_duration = qs.exclude(processing_started_at__isnull=True)
    if runs_with_duration.exists():
        durations: list[float] = []
        for run in runs_with_duration:
            if run.processing_started_at and run.finished_at:
                durations.append(
                    (run.finished_at - run.processing_started_at).total_seconds()
                )
        avg_seconds = round(sum(durations) / len(durations)) if durations else 0
    else:
        avg_seconds = 0

    return {
        "runs": qs.order_by("-finished_at"),
        "stats": {
            "total_finished": total,
            "success_rate": success_rate,
            "timeout_rate": timeout_rate,
            "avg_duration_seconds": avg_seconds,
        },
    }


def _compute_ingestion_stats() -> dict:
    """Compute ingestion operational metrics for the last 24 hours.

    Returns a dict with:
        total_finished, success_rate, timeout_rate, avg_duration_seconds.
    All values are zero when no runs exist in the window.

    Delegates to _build_filtered_queryset for consistency.
    """
    return _build_filtered_queryset(periodo="24h")["stats"]


_CENSO_FINDING_FILTER_CODES: dict[str, str] = {
    "residual": CODE_SUSPECTED_LEGACY_RESIDUAL,
    "sem_internacao": CODE_CENSUS_WITHOUT_ADMISSION_OVERDUE,
}


def _build_censo_context(
    request: HttpRequest, include_findings: bool = True
) -> dict[str, Any]:
    """Build the context dict for the censo page.

    Centralizes snapshot lookup, filtering, patient/admission resolution,
    specialty resolution, ordering and dropdown options.
    Reusable by the HTML view and the XLSX export endpoint.

    When ``include_findings`` is true, each patient dict also carries
    ``finding`` — the current patient-flow finding (PFIF-S3) or ``None``
    — computed in bulk with a fixed query budget. The XLSX export passes
    ``False`` to skip the classifier cost: the workbook contract has no
    finding column.

    ``finding=residual`` (CRF-S1) and ``finding=sem_internacao`` (HCAF-S2)
    restrict the list to patients whose current finding matches the mapped
    code; an empty or unrecognized value keeps the full list. The recorte
    is applied in Python between the finding attach and the ordering, so it
    costs no extra query and the export stays WYSIWYG (D3): findings are
    computed whenever ``include_findings`` is true or a recognized finding
    filter is active.

    Returns a dict with keys:
        page_title, busca, pacientes, total, captured_at,
        unidade_options, unidade_filter, especialidade_options,
        especialidade_filter, finding_filter, ordering.
    """
    finding_filter = request.GET.get("finding", "").strip()
    target_finding_code = _CENSO_FINDING_FILTER_CODES.get(finding_filter)

    latest = CensusSnapshot.objects.aggregate(latest=Max("captured_at"))["latest"]

    if latest is None:
        return {
            "page_title": "Censo Hospitalar",
            "busca": "",
            "pacientes": [],
            "total": 0,
            "captured_at": None,
            "unidade_options": [],
            "unidade_filter": "",
            "especialidade_options": [],
            "especialidade_filter": "",
            "finding_filter": finding_filter,
            "ordering": "",
        }

    # Base queryset: only occupied beds from the most recent snapshot
    qs = CensusSnapshot.objects.filter(
        captured_at=latest,
        bed_status=BedStatus.OCCUPIED,
    ).order_by("setor", "leito")

    # Free-text search
    busca = request.GET.get("q", "").strip()
    if busca:
        qs = qs.filter(
            Q(nome__icontains=busca) | Q(prontuario__icontains=busca)
        )

    # Filter by unidade (setor)
    unidade_filter = request.GET.get("unidade", "").strip()
    if unidade_filter:
        qs = qs.filter(setor=unidade_filter)

    # Filter by especialidade
    especialidade_filter = request.GET.get("especialidade", "").strip()
    if especialidade_filter:
        qs = qs.filter(especialidade=especialidade_filter)

    snapshots = list(qs)

    # Look up internal Patient IDs for direct linking to admission_list
    prontuarios = [s.prontuario for s in snapshots if s.prontuario]
    patient_map: dict[str, int] = {}
    if prontuarios:
        patient_map = {
            p.patient_source_key: p.pk
            for p in Patient.objects.filter(patient_source_key__in=prontuarios)
        }

    # Look up admission dates for current inpatients (no discharge yet)
    patient_ids = list(patient_map.values())
    admission_date_map: dict[int, date] = {}
    if patient_ids:
        admissions = (
            Admission.objects
            .filter(patient_id__in=patient_ids, discharge_date__isnull=True)
            .order_by("patient_id", "-admission_date")
        )
        seen: set[int] = set()
        for adm in admissions:
            if adm.patient_id not in seen:
                seen.add(adm.patient_id)
                if adm.admission_date:
                    admission_date_map[adm.patient_id] = (
                        adm.admission_date.date()
                        if hasattr(adm.admission_date, "date")
                        else adm.admission_date
                    )

    today = timezone.localdate()

    # ── Resolve specialty codes ←→ full names ───────────────────────
    specialty_code_to_name: dict[str, str] = {
        s.code: s.name
        for s in Specialty.objects.all()
    }
    specialty_name_to_code: dict[str, str] = {
        s.name: s.code
        for s in Specialty.objects.all()
    }

    def _resolve_especialidade(raw: str) -> tuple[str, str]:
        """Return (sigla, nome_completo) given either a code or full name."""
        if raw in specialty_code_to_name:
            return raw, specialty_code_to_name[raw]
        if raw in specialty_name_to_code:
            return specialty_name_to_code[raw], raw
        return raw, raw

    pacientes: list[dict[str, Any]] = []
    for s in snapshots:
        pid = patient_map.get(s.prontuario)
        adm_date = admission_date_map.get(pid) if pid else None

        # Use data from XLSX census when available (preferred), fallback to Admission
        if s.tempo_internacao is not None:
            # Direct from XLSX — numeric, formatted for display
            dias = s.tempo_internacao
            tempo_internacao = f"{dias} dia{'s' if dias != 1 else ''}"
            tempo_numeric = dias
            data_internacao = s.data_internacao or ""
        elif adm_date:
            data_internacao = adm_date.strftime("%d/%m/%Y")
            dias = (today - adm_date).days
            tempo_internacao = f"{dias} dia{'s' if dias != 1 else ''}"
            tempo_numeric = dias
        else:
            data_internacao = ""
            tempo_internacao = ""
            tempo_numeric = 0

        esp_sigla, esp_nome = _resolve_especialidade(s.especialidade)

        pacientes.append({
            "prontuario": s.prontuario,
            "nome": s.nome,
            "unidade": s.setor,
            "unidade_codigo": getattr(s, "setor_codigo", ""),
            "unidade_nome": s.setor,
            "quarto_leito": s.leito,
            "especialidade": esp_sigla,
            "especialidade_nome": esp_nome,
            "data_internacao": data_internacao,
            "tempo_internacao": tempo_internacao,
            "tempo_numeric": tempo_numeric,
            "patient_id": pid,
        })

    # ── PFIF-S3: current patient-flow finding per patient (bulk) ─────
    # A recognized finding filter needs the finding even on the export path.
    if (include_findings or target_finding_code is not None) and pacientes:
        finding_map = build_patient_flow_findings(
            [
                PatientFindingInput(
                    prontuario=p["prontuario"],
                    patient_id=p["patient_id"],
                    sector=p["unidade"],
                    sector_code=p["unidade_codigo"],
                )
                for p in pacientes
            ],
            now=timezone.now(),
        )
        for p in pacientes:
            p["finding"] = finding_map.get(p["prontuario"])

    # ── CRF-S1 / HCAF-S2: finding recorte (in memory, pre-ordering) ──
    if target_finding_code is not None:
        pacientes = [
            p
            for p in pacientes
            if p.get("finding") and p["finding"].code == target_finding_code
        ]

    # ── Ordering ─────────────────────────────────────────────────────
    ordering = request.GET.get("ordenar", "").strip()
    if ordering == "tempo_asc":
        pacientes.sort(key=lambda p: p["tempo_numeric"])
    elif ordering == "tempo_desc":
        pacientes.sort(key=lambda p: -p["tempo_numeric"])
    elif ordering == "unidade":
        pacientes.sort(key=lambda p: (p["unidade"], p["quarto_leito"]))
    elif ordering == "especialidade":
        pacientes.sort(key=lambda p: (p["especialidade"], p["unidade"]))

    # ── Distinct values for filter dropdowns ─────────────────────────
    base_dropdown = CensusSnapshot.objects.filter(
        captured_at=latest,
        bed_status=BedStatus.OCCUPIED,
    )
    unidade_options = list(
        base_dropdown.values_list("setor", flat=True)
        .distinct()
        .order_by("setor")
    )
    raw_especialidade_options = list(
        base_dropdown.values_list("especialidade", flat=True)
        .exclude(especialidade="")
        .distinct()
        .order_by("especialidade")
    )
    # CES-S1: Build options with value (for filtering) and label (for display).
    # Uses specialty_code_to_name dict already built above for resolution.
    especialidade_options = [
        {
            "value": raw,
            "label": specialty_code_to_name.get(raw, raw),
            "code": raw,
        }
        for raw in raw_especialidade_options
    ]

    return {
        "page_title": "Censo Hospitalar",
        "busca": busca,
        "pacientes": pacientes,
        "total": len(pacientes),
        "captured_at": latest,
        "unidade_options": unidade_options,
        "unidade_filter": unidade_filter,
        "especialidade_options": especialidade_options,
        "especialidade_filter": especialidade_filter,
        "finding_filter": finding_filter,
        "ordering": ordering,
    }


@login_required
def censo(request: HttpRequest) -> HttpResponse:
    """Hospital census: filter by ward/sector, specialty, and search patients.

    Displays a table of current inpatients (occupied beds only)
    from the latest CensusSnapshot. Standardized column order and
    filter structure matching the official census page.
    """
    context = _build_censo_context(request)
    return render(request, "services_portal/censo.html", context)


@login_required
def censo_export_xlsx(request: HttpRequest) -> HttpResponse:
    """Export current census to XLSX.

    Reuses _build_censo_context to share filtering, ordering and
    specialty resolution with the HTML view. Returns a workbook in
    memory with no temporary files written to disk.

    Query parameters: q, unidade, especialidade, finding, ordenar.
    """
    from openpyxl.styles import Font

    # No finding column in the workbook contract; skip classifier cost
    # unless a finding filter needs the recorte (WYSIWYG, D3).
    context = _build_censo_context(request, include_findings=False)
    pacientes = context["pacientes"]
    captured_at = context["captured_at"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Censo Hospitalar"

    # Headers
    headers = [
        "Registro", "Nome", "Setor / Unidade", "Leito",
        "Especialidade", "Data Internação", "Tempo Internação",
        "Capturado em",
    ]
    header_font = Font(bold=True)
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font

    # Format captured_at for the last column
    if captured_at:
        captured_str = timezone.localtime(captured_at).strftime("%d/%m/%Y %H:%M")
    else:
        captured_str = timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M")

    # Data rows
    for row_idx, p in enumerate(pacientes, start=2):
        ws.cell(row=row_idx, column=1, value=p["prontuario"])
        ws.cell(row=row_idx, column=2, value=p["nome"])
        ws.cell(row=row_idx, column=3, value=p["unidade_nome"])
        ws.cell(row=row_idx, column=4, value=p["quarto_leito"])
        ws.cell(row=row_idx, column=5, value=p["especialidade_nome"])
        ws.cell(row=row_idx, column=6, value=p["data_internacao"])
        ws.cell(row=row_idx, column=7, value=p["tempo_internacao"])
        ws.cell(row=row_idx, column=8, value=captured_str)

    # Auto-fit column widths (approximate)
    for col_idx, header in enumerate(headers, start=1):
        max_len = len(header)
        for row in ws.iter_rows(min_row=2, min_col=col_idx, max_col=col_idx):
            for cell in row:
                if cell.value:
                    max_len = max(max_len, len(str(cell.value)))
        ws.column_dimensions[
            openpyxl.utils.get_column_letter(col_idx)
        ].width = max_len + 3

    # Build filename
    if captured_at:
        file_ts = timezone.localtime(captured_at).strftime("%Y%m%d-%H%M")
    else:
        file_ts = timezone.localtime(timezone.now()).strftime("%Y%m%d-%H%M")
    filename = f"censo-hospitalar-{file_ts}.xlsx"

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    response = HttpResponse(
        output.getvalue(),
        content_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def ingestion_metrics(request: HttpRequest) -> HttpResponse:
    """Ingestion operational metrics page with filters and run table (S7).

    Supports filtering by period (24h/7d/30d), status, intent and
    failure_reason via querystring. Renders aggregated summary cards
    and a detailed run table, both coherent with the filtered dataset.

    CQM-S5: Also delivers batch_failure_stats for the latest finished
    census execution batch.

    IWBO-S3: Batch detail mode via ?batch_id=<id>. When batch_id is
    present and valid, renders run table only for that batch. Without
    batch_id, no global runs table is shown — only batch history.

    IRMPP-S1: aggregates are computed only for the tab/mode that renders
    them — no final-failure aggregate outside the patients tab, and no
    global run-window/filter-option scans outside the batch detail mode.
    """
    periodo = request.GET.get("periodo", "24h").strip()
    status = request.GET.get("status", "").strip()
    intent = request.GET.get("intent", "").strip()
    failure_reason = request.GET.get("failure_reason", "").strip()
    tab = request.GET.get("tab", "runs").strip()
    if tab not in ("runs", "patients"):
        tab = "runs"

    # IWBO-S3: Parse batch_id for detail mode
    batch_id_raw = request.GET.get("batch_id", "").strip()
    selected_batch = None
    show_batch_detail = False
    batch_not_found = False
    selected_batch_runs_page = None
    selected_batch_runs_page_range: list[int | str] = []
    selected_batch_stats = None

    if batch_id_raw:
        try:
            batch_id_val = int(batch_id_raw)
            selected_batch = CensusExecutionBatch.objects.filter(pk=batch_id_val).first()
        except (ValueError, TypeError):
            selected_batch = None

        if selected_batch is not None:
            show_batch_detail = True

            # Build filtered queryset within the batch (no period filter —
            # batch detail must show all runs of the batch regardless of
            # the default 24h window).
            qs = IngestionRun.objects.filter(batch=selected_batch)
            if status:
                qs = qs.filter(status=status)
            if intent:
                qs = qs.filter(intent=intent)
            if failure_reason:
                qs = qs.filter(failure_reason=failure_reason)

            # Stats for the batch's filtered runs
            total = qs.count()
            success_count = qs.filter(status="succeeded").count()
            timeout_count = qs.filter(timed_out=True).count()
            success_rate = round(success_count / total * 100, 1) if total else 0.0
            timeout_rate = round(timeout_count / total * 100, 1) if total else 0.0

            runs_with_duration = qs.exclude(processing_started_at__isnull=True)
            durations: list[float] = []
            for run in runs_with_duration:
                if run.processing_started_at and run.finished_at:
                    durations.append(
                        (run.finished_at - run.processing_started_at).total_seconds()
                    )
            avg_seconds = round(sum(durations) / len(durations)) if durations else 0

            selected_batch_stats = {
                "total_finished": total,
                "success_rate": success_rate,
                "timeout_rate": timeout_rate,
                "avg_duration_seconds": avg_seconds,
            }

            # Paginate runs within the batch
            run_page_size = 50
            run_paginator = Paginator(qs.order_by("-finished_at"), run_page_size)
            run_page_number = request.GET.get("run_page", 1)
            try:
                run_page_number = int(run_page_number)
            except (ValueError, TypeError):
                run_page_number = 1
            try:
                selected_batch_runs_page = run_paginator.page(run_page_number)
            except EmptyPage:
                selected_batch_runs_page = run_paginator.page(
                    run_paginator.num_pages
                )
            # IRMPP-S3: long ranges collapse to first/last + window + ellipsis.
            selected_batch_runs_page_range = list(
                run_paginator.get_elided_page_range(selected_batch_runs_page.number)
            )
        else:
            batch_not_found = True

    batch_findings = None
    batch_efficiency = None
    if show_batch_detail and selected_batch is not None:
        findings_map = _summarize_batch_findings([selected_batch.pk])
        technical_failures = IngestionRun.objects.filter(
            batch=selected_batch, status="failed"
        ).count()
        batch_findings = _batch_findings_presentation(
            selected_batch.status,
            findings_map.get(selected_batch.pk, {}),
            technical_failures,
        )
        # IRMPP-S2: worker efficiency lives in the detail mode now (one
        # batch per view), reusing the findings aggregate computed above.
        batch_efficiency = _compute_batch_metrics(
            selected_batch,
            findings_map.get(selected_batch.pk, {}),
        )

    # D1: only the batch detail mode renders the run filters, so the
    # global run-window aggregation and the global filter-option scans are
    # computed only there. The aggregation's rendered consumers were the
    # dead `runs`/`ingestion_stats` context keys removed below; scoping it
    # to the detail mode (instead of deleting it) is what this slice
    # decides.
    filter_options: dict[str, list[str]] = {
        "statuses": [],
        "intents": [],
        "failure_reasons": [],
    }
    if show_batch_detail:
        _build_filtered_queryset(
            periodo=periodo,
            status=status,
            intent=intent,
            failure_reason=failure_reason,
        )

        # Collect distinct values for filter dropdowns from the full dataset
        # (not filtered by status/intent so dropdowns always have options).
        # .order_by() clears Meta.ordering so .distinct() works correctly;
        # otherwise DISTINCT applies to (field, started_at) tuples.
        all_finished = IngestionRun.objects.filter(finished_at__isnull=False)
        filter_options = {
            "statuses": sorted(
                all_finished.order_by().values_list("status", flat=True).distinct()
            ),
            "intents": sorted(
                t for t in
                all_finished.order_by().values_list("intent", flat=True).distinct()
                if t
            ),
            "failure_reasons": sorted(
                r for r in
                all_finished.order_by().exclude(failure_reason="")
                .values_list("failure_reason", flat=True).distinct()
            ),
        }

    # D1: the latest-batch failure aggregate is rendered only by the
    # patients tab, so no other tab/mode pays for it.
    batch_failure_stats = (
        _get_latest_batch_failure_stats() if tab == "patients" else None
    )

    # IWBO-S2: Batch history table (paginated)
    batch_history_context = _get_batch_history_context(request)

    context: dict[str, Any] = {
        "page_title": "Métricas de Ingestão",
        "filters": {
            "periodo": periodo,
            "status": status,
            "intent": intent,
            "failure_reason": failure_reason,
        },
        "filter_options": filter_options,
        "batch_failure_stats": batch_failure_stats,
        "active_tab": tab,
        **batch_history_context,
        # IWBO-S3: Batch detail keys
        "show_batch_detail": show_batch_detail,
        "selected_batch": selected_batch,
        "selected_batch_runs_page": selected_batch_runs_page,
        "selected_batch_runs_page_range": selected_batch_runs_page_range,
        "selected_batch_stats": selected_batch_stats,
        "batch_not_found": batch_not_found,
        # PFIF-S5: derived (read-only) findings presentation for detail mode.
        "batch_findings": batch_findings,
        # IRMPP-S2: worker efficiency of the selected batch (detail mode).
        "batch_efficiency": batch_efficiency,
        "run_filters": {
            "status": status,
            "intent": intent,
            "failure_reason": failure_reason,
        },
    }
    return render(request, "services_portal/ingestion_metrics.html", context)


# ── PFIF-S5: derived (read-only) patient-flow findings presentation ────

# Closed allowlist of operational outcomes recognized on batch runs.
# Source of truth for the values is the S1/S2 stage contract (outcome
# constant and stage name come from the shared health module); labels
# mirror the S3 classifier presentation (guarded by a test).
_FINDING_OUTCOME_LABELS = {
    OUTCOME_RECENT_ENCOUNTER_WITHOUT_ADMISSION: (
        "Atendimento recente sem internação"
    ),
}

_DERIVED_STATUS_CONCLUDED_WITH_FINDINGS = "Concluído com achados"
_DERIVED_STATUS_PARTIAL_FAILURE = "Falha parcial"


def _summarize_batch_findings(
    batch_ids: list[int],
) -> dict[int, dict[str, int]]:
    """Aggregate allowlisted finding outcomes per batch in ONE query.

    Returns ``{batch_id: {outcome_code: count}}``. Strictly aggregate:
    only closed outcome codes and counts cross this boundary — never run,
    patient or stage identifiers, dates or details payloads.
    """
    if not batch_ids:
        return {}
    rows = (
        IngestionRunStageMetric.objects.filter(
            run__batch_id__in=batch_ids,
            stage_name=ENCOUNTER_FALLBACK_STAGE,
            status="succeeded",
            details_json__outcome__in=_FINDING_OUTCOME_LABELS,
        )
        .values("run__batch_id", "details_json__outcome")
        .annotate(total=Count("pk"))
    )
    summary: dict[int, dict[str, int]] = {}
    for row in rows:
        by_code = summary.setdefault(row["run__batch_id"], {})
        by_code[row["details_json__outcome"]] = row["total"]
    return summary


def _batch_findings_presentation(
    batch_status: str | None,
    findings_by_code: dict[str, int],
    technical_failures: int,
) -> dict[str, Any]:
    """Derive aggregate presentation keys from already-persisted state.

    ``Concluído com achados`` for a succeeded batch with findings;
    ``Falha parcial`` when a failed batch has both findings and technical
    failures; otherwise ``None`` keeps the existing presentation. The
    persisted ``CensusExecutionBatch.status`` is never read as writable
    here and never changed.
    """
    total = sum(findings_by_code.values())
    derived_status = None
    if total > 0:
        if batch_status == "succeeded":
            derived_status = _DERIVED_STATUS_CONCLUDED_WITH_FINDINGS
        elif (
            batch_status == "failed" and technical_failures > 0
        ):
            derived_status = _DERIVED_STATUS_PARTIAL_FAILURE
    return {
        "has_findings": total > 0,
        "findings_total": total,
        "findings_items": [
            {
                "code": code,
                "label": _FINDING_OUTCOME_LABELS[code],
                "count": count,
            }
            for code, count in sorted(findings_by_code.items())
        ],
        "derived_status": derived_status,
        "technical_failures": technical_failures,
    }


def _attach_current_findings(failure_patients: list[dict]) -> None:
    """MSA-S2: attach each row's current patient-flow finding (bulk).

    Resolves the distinct failure records against the latest census
    snapshot and classifies the whole cohort once via the shared bulk
    classifier (fixed internal budget of five queries) — no per-row
    query. A record absent from the current census gets no finding:
    the projection is current, so leaving the census resolves it.
    """
    records = sorted({
        row["patient_record"]
        for row in failure_patients
        if row["patient_record"]
    })
    if not records:
        return

    latest = CensusSnapshot.objects.aggregate(
        latest=Max("captured_at")
    )["latest"]
    if latest is None:
        return

    snapshot_map = {
        snap.prontuario: snap
        for snap in CensusSnapshot.objects.filter(
            captured_at=latest,
            prontuario__in=records,
        ).only("prontuario", "setor", "setor_codigo")
    }
    if not snapshot_map:
        return

    patient_map = {
        patient.patient_source_key: patient.pk
        for patient in Patient.objects.filter(
            patient_source_key__in=snapshot_map
        )
    }
    finding_map = build_patient_flow_findings(
        [
            PatientFindingInput(
                prontuario=pront,
                patient_id=patient_map.get(pront),
                sector=snap.setor,
                sector_code=snap.setor_codigo,
            )
            for pront, snap in snapshot_map.items()
        ],
        now=timezone.now(),
    )
    for row in failure_patients:
        row["finding"] = finding_map.get(row["patient_record"])


def _get_latest_batch_failure_stats() -> dict:
    """Aggregate final-failure stats for the latest finished census batch.

    IWBO-S1: Also computes observed worker efficiency metrics from
    the batch's runs and attempt records.

    Returns a dict with keys:
        has_batch: bool — False when no finished batch exists.
        batch_id, status, total_duration_seconds, started_at,
        enqueue_finished_at, finished_at — batch metadata.
        final_failures_total: int — number of FinalRunFailure rows.
        failures_by_intent: dict[str, int] — count per operational intent.
        failure_patients: list[dict] — sorted by failed_at descending;
            each dict has patient_record, intent, failed_at,
            attempts_exhausted, finding (current PatientFlowFinding DTO
            or None — MSA-S2, bulk-resolved once per render).
        runs_total, runs_succeeded, runs_failed, runs_active — job counts.
        observed_worker_count, observed_worker_labels — worker identity.
        observed_peak_concurrency, observed_avg_concurrency — concurrency.
        throughput_jobs_per_minute — jobs / drain minutes.
        avg_processing_duration_seconds, avg_attempt_duration_seconds.
        has_findings, findings_total, findings_items, derived_status,
        technical_failures — PFIF-S5 derived findings presentation
        (aggregate only).

    CQM-S5: Safe fallback to empty structure when no batch is available.
    """
    batch = (
        CensusExecutionBatch.objects
        .filter(finished_at__isnull=False)
        .order_by("-finished_at")
        .first()
    )

    if batch is None:
        return _empty_batch_stats()

    failures = FinalRunFailure.objects.filter(
        batch=batch,
    ).order_by("-failed_at")

    failures_by_intent: dict[str, int] = {}
    failure_patients: list[dict] = []

    for f in failures:
        failures_by_intent[f.intent] = (
            failures_by_intent.get(f.intent, 0) + 1
        )
        failure_patients.append({
            "patient_record": f.patient_record,
            "intent": f.intent,
            "failed_at": f.failed_at,
            "attempts_exhausted": f.attempts_exhausted,
            "finding": None,
        })

    # MSA-S2: current patient-flow finding per failure patient
    # (bulk, bounded — no query per row).
    _attach_current_findings(failure_patients)

    total_duration_hours: float | None = None
    if batch.total_duration_seconds is not None:
        total_duration_hours = round(batch.total_duration_seconds / 3600, 1)

    # ── IWBO-S1: Batch run and attempt metrics ───────────────────────
    batch_runs = IngestionRun.objects.filter(batch=batch)
    runs_total = batch_runs.count()
    runs_succeeded = batch_runs.filter(status="succeeded").count()
    runs_failed = batch_runs.filter(status="failed").count()
    runs_active = batch_runs.filter(status__in=["queued", "running"]).count()

    # Worker labels distinct non-empty
    worker_labels_qs = (
        batch_runs
        .exclude(worker_label="")
        .values_list("worker_label", flat=True)
        .distinct()
        .order_by("worker_label")
    )
    observed_worker_labels = list(worker_labels_qs)
    observed_worker_count = len(observed_worker_labels)

    # Attempt-level metrics
    attempts = IngestionRunAttempt.objects.filter(run__batch=batch)

    # Sweep-line for peak concurrency
    events: list[tuple] = []
    for attempt in attempts.iterator():
        if attempt.started_at is not None:
            events.append((attempt.started_at, 1))
        if attempt.finished_at is not None:
            events.append((attempt.finished_at, -1))

    # Sort: finished_at (-1) before started_at (+1) for equal timestamps
    events.sort(key=lambda e: (e[0], e[1]))

    peak_concurrency = 0
    current = 0
    for _ts, delta in events:
        current += delta
        if current > peak_concurrency:
            peak_concurrency = current

    # Drain window
    drain_seconds: float | None = None
    if batch.enqueue_finished_at and batch.finished_at:
        drain_seconds = (
            batch.finished_at - batch.enqueue_finished_at
        ).total_seconds()

    # Average concurrency = sum(attempt_durations) / drain_seconds
    total_attempt_duration: float = 0.0
    attempt_durations: list[float] = []
    for attempt in attempts.iterator():
        if attempt.started_at is not None and attempt.finished_at is not None:
            secs = (attempt.finished_at - attempt.started_at).total_seconds()
            total_attempt_duration += secs
            attempt_durations.append(secs)

    avg_concurrency = 0.0
    if drain_seconds and drain_seconds > 0:
        avg_concurrency = round(total_attempt_duration / drain_seconds, 1)

    # Throughput: terminal runs / minutes of drain
    throughput = 0.0
    if drain_seconds and drain_seconds > 0:
        terminal_runs = runs_succeeded + runs_failed
        drain_minutes = drain_seconds / 60.0
        if drain_minutes > 0:
            throughput = round(terminal_runs / drain_minutes, 1)

    # Average processing duration (from run timestamps)
    runs_with_duration = batch_runs.exclude(
        processing_started_at__isnull=True
    ).exclude(finished_at__isnull=True)
    processing_durations: list[float] = []
    for run in runs_with_duration.iterator():
        if run.finished_at is not None and run.processing_started_at is not None:
            pd = (run.finished_at - run.processing_started_at).total_seconds()
            processing_durations.append(pd)
    avg_processing = (
        round(sum(processing_durations) / len(processing_durations))
        if processing_durations else 0
    )

    # Average attempt duration
    avg_attempt = (
        round(sum(attempt_durations) / len(attempt_durations))
        if attempt_durations else 0
    )

    # PFIF-S5: aggregate findings for this batch (one bounded query).
    findings_map = _summarize_batch_findings([batch.pk])
    findings_presentation = _batch_findings_presentation(
        batch.status,
        findings_map.get(batch.pk, {}),
        runs_failed,
    )

    return {
        "has_batch": True,
        "batch_id": batch.pk,
        "status": batch.status,
        "total_duration_seconds": batch.total_duration_seconds,
        "total_duration_hours": total_duration_hours,
        "started_at": batch.started_at,
        "enqueue_finished_at": batch.enqueue_finished_at,
        "finished_at": batch.finished_at,
        "final_failures_total": len(failure_patients),
        "failures_by_intent": failures_by_intent,
        "failure_patients": failure_patients,
        # IWBO-S1: Worker efficiency metrics
        "runs_total": runs_total,
        "runs_succeeded": runs_succeeded,
        "runs_failed": runs_failed,
        "runs_active": runs_active,
        "observed_worker_count": observed_worker_count,
        "observed_worker_labels": observed_worker_labels,
        "observed_peak_concurrency": peak_concurrency,
        "observed_avg_concurrency": avg_concurrency,
        "throughput_jobs_per_minute": throughput,
        "avg_processing_duration_seconds": avg_processing,
        "avg_attempt_duration_seconds": avg_attempt,
        # PFIF-S5: derived findings presentation (aggregate only).
        **findings_presentation,
    }


def _empty_batch_stats() -> dict:
    """Return fully zeroed batch stats structure.

    Used when no finished batch exists or as safe fallback.
    Includes all keys from CQM-S5 and IWBO-S1.
    """
    return {
        "has_batch": False,
        "batch_id": None,
        "status": None,
        "total_duration_seconds": None,
        "total_duration_hours": None,
        "started_at": None,
        "enqueue_finished_at": None,
        "finished_at": None,
        "final_failures_total": 0,
        "failures_by_intent": {},
        "failure_patients": [],
        "runs_total": 0,
        "runs_succeeded": 0,
        "runs_failed": 0,
        "runs_active": 0,
        "observed_worker_count": 0,
        "observed_worker_labels": [],
        "observed_peak_concurrency": 0,
        "observed_avg_concurrency": 0.0,
        "throughput_jobs_per_minute": 0.0,
        "avg_processing_duration_seconds": 0,
        "avg_attempt_duration_seconds": 0,
        # IWBO-S2: Batch history table fields
        "drain_duration_seconds": None,
        # PFIF-S5: derived findings presentation defaults (no batch).
        "has_findings": False,
        "findings_total": 0,
        "findings_items": [],
        "derived_status": None,
        "technical_failures": 0,
    }


# ── IWBO-S2: Batch history helpers ──────────────────────────────────────


_BATCH_PAGE_SIZE = 20


def _compute_batch_metrics(
    batch: CensusExecutionBatch,
    findings_by_code: dict[str, int] | None = None,
) -> dict:
    """Compute derived metrics for a single CensusExecutionBatch.

    Calculates run counts, worker identity, concurrency, throughput,
    and average durations from the batch's IngestionRun and
    IngestionRunAttempt records.

    ``findings_by_code`` is an optional precomputed aggregate (PFIF-S5)
    so the batch detail mode can reuse the findings query it already
    runs; when omitted, it is computed for this single batch.

    Returns dict with keys:
        batch_id, status, started_at, enqueue_finished_at, finished_at,
        drain_duration_seconds, runs_total, runs_succeeded, runs_failed,
        runs_active, observed_worker_count, observed_worker_labels,
        observed_peak_concurrency, observed_avg_concurrency,
        throughput_jobs_per_minute, avg_processing_duration_seconds,
        avg_attempt_duration_seconds, has_findings, findings_total,
        findings_items, derived_status, technical_failures.
    """
    batch_runs = IngestionRun.objects.filter(batch=batch)
    runs_total = batch_runs.count()
    runs_succeeded = batch_runs.filter(status="succeeded").count()
    runs_failed = batch_runs.filter(status="failed").count()
    runs_active = batch_runs.filter(status__in=["queued", "running"]).count()

    # Worker labels distinct non-empty
    worker_labels_qs = (
        batch_runs
        .exclude(worker_label="")
        .values_list("worker_label", flat=True)
        .distinct()
        .order_by("worker_label")
    )
    observed_worker_labels = list(worker_labels_qs)
    observed_worker_count = len(observed_worker_labels)

    # Attempt-level metrics
    attempts = IngestionRunAttempt.objects.filter(run__batch=batch)

    # Sweep-line for peak concurrency
    events: list[tuple] = []
    for attempt in attempts.iterator():
        if attempt.started_at is not None:
            events.append((attempt.started_at, 1))
        if attempt.finished_at is not None:
            events.append((attempt.finished_at, -1))

    events.sort(key=lambda e: (e[0], e[1]))

    peak_concurrency = 0
    current = 0
    for _ts, delta in events:
        current += delta
        if current > peak_concurrency:
            peak_concurrency = current

    # Drain window
    drain_seconds: float | None = None
    if batch.enqueue_finished_at and batch.finished_at:
        drain_seconds = (
            batch.finished_at - batch.enqueue_finished_at
        ).total_seconds()

    # Average concurrency = sum(attempt_durations) / drain_seconds
    total_attempt_duration: float = 0.0
    attempt_durations: list[float] = []
    for attempt in attempts.iterator():
        if attempt.started_at is not None and attempt.finished_at is not None:
            secs = (attempt.finished_at - attempt.started_at).total_seconds()
            total_attempt_duration += secs
            attempt_durations.append(secs)

    avg_concurrency = 0.0
    if drain_seconds and drain_seconds > 0:
        avg_concurrency = round(total_attempt_duration / drain_seconds, 1)

    # Throughput: terminal runs / minutes of drain
    throughput = 0.0
    if drain_seconds and drain_seconds > 0:
        terminal_runs = runs_succeeded + runs_failed
        drain_minutes = drain_seconds / 60.0
        if drain_minutes > 0:
            throughput = round(terminal_runs / drain_minutes, 1)

    # Average processing duration (from run timestamps)
    runs_with_duration = batch_runs.exclude(
        processing_started_at__isnull=True
    ).exclude(finished_at__isnull=True)
    processing_durations: list[float] = []
    for run in runs_with_duration.iterator():
        if run.finished_at is not None and run.processing_started_at is not None:
            pd = (run.finished_at - run.processing_started_at).total_seconds()
            processing_durations.append(pd)
    avg_processing = (
        round(sum(processing_durations) / len(processing_durations))
        if processing_durations else 0
    )

    # Average attempt duration
    avg_attempt = (
        round(sum(attempt_durations) / len(attempt_durations))
        if attempt_durations else 0
    )

    # PFIF-S5: aggregate findings (precomputed per page or one query).
    resolved_findings = (
        findings_by_code
        if findings_by_code is not None
        else _summarize_batch_findings([batch.pk]).get(batch.pk, {})
    )
    findings_presentation = _batch_findings_presentation(
        batch.status,
        resolved_findings,
        runs_failed,
    )

    return {
        "batch_id": batch.pk,
        "status": batch.status,
        "started_at": batch.started_at,
        "enqueue_finished_at": batch.enqueue_finished_at,
        "finished_at": batch.finished_at,
        "drain_duration_seconds": drain_seconds,
        "drain_duration_hours": round(drain_seconds / 3600, 1) if drain_seconds else None,
        "runs_total": runs_total,
        "runs_succeeded": runs_succeeded,
        "runs_failed": runs_failed,
        "runs_active": runs_active,
        "observed_worker_count": observed_worker_count,
        "observed_worker_labels": observed_worker_labels,
        "observed_peak_concurrency": peak_concurrency,
        "observed_avg_concurrency": avg_concurrency,
        "throughput_jobs_per_minute": throughput,
        "avg_processing_duration_seconds": avg_processing,
        "avg_attempt_duration_seconds": avg_attempt,
        # PFIF-S5: derived findings presentation (aggregate only).
        **findings_presentation,
    }


def _page_run_counts(batch_ids: list[int]) -> dict[int, dict[str, int]]:
    """Count runs by status for a whole history page in ONE query.

    IRMPP-S2: replaces the per-batch run counts the history used to
    issue. Bounded in query count (one for the page) and limited to the
    page's batch ids; the database work for the aggregate itself grows
    with the matching run rows.

    Returns ``{batch_id: {"total": n, "succeeded": n, "failed": n}}``
    with zeroed counts for batches that have no runs.
    """
    counts = {
        batch_id: {"total": 0, "succeeded": 0, "failed": 0}
        for batch_id in batch_ids
    }
    if not counts:
        return counts
    rows = (
        IngestionRun.objects.filter(batch_id__in=batch_ids)
        .values("batch_id", "status")
        .annotate(status_total=Count("pk"))
    )
    for row in rows:
        entry = counts[row["batch_id"]]
        entry["total"] += row["status_total"]
        if row["status"] in ("succeeded", "failed"):
            entry[row["status"]] += row["status_total"]
    return counts


def _batch_history_entry(
    batch: CensusExecutionBatch,
    run_counts: dict[str, int],
    findings_by_code: dict[str, int],
) -> dict:
    """Build one history row from cheap batch columns + page aggregates.

    IRMPP-S2: no run or attempt record is read per batch here — the
    efficiency metrics moved to the batch detail view.
    """
    drain_seconds: float | None = None
    if batch.enqueue_finished_at and batch.finished_at:
        drain_seconds = (
            batch.finished_at - batch.enqueue_finished_at
        ).total_seconds()
    findings_presentation = _batch_findings_presentation(
        batch.status,
        findings_by_code,
        run_counts["failed"],
    )
    return {
        "batch_id": batch.pk,
        "status": batch.status,
        "started_at": batch.started_at,
        "finished_at": batch.finished_at,
        "drain_duration_seconds": drain_seconds,
        "drain_duration_hours": (
            round(drain_seconds / 3600, 1) if drain_seconds else None
        ),
        "runs_total": run_counts["total"],
        "runs_succeeded": run_counts["succeeded"],
        "runs_failed": run_counts["failed"],
        # PFIF-S5: derived findings presentation (aggregate only).
        **findings_presentation,
    }


def _get_batch_history_context(request: HttpRequest) -> dict:
    """Build context for the paginated batch history table.

    Queries finished CensusExecutionBatch records ordered by
    -finished_at, -id, paginates using batch_page param, and derives the
    row values only from the batches themselves plus two aggregates for
    the whole page: run counts by status and findings (IRMPP-S2: no
    per-batch run or attempt scan).

    Returns dict with keys:
        batch_history: list of batch history dicts for current page.
        batch_page: django Page object (for template pagination).
        batch_page_range: elided page range (IRMPP-S3: long ranges collapse
            to first/last + window around the current page + ellipsis).
    """
    batches_qs = (
        CensusExecutionBatch.objects
        .filter(finished_at__isnull=False)
        .order_by("-finished_at", "-id")
    )

    page_size = _BATCH_PAGE_SIZE
    page_param = "batch_page"

    paginator = Paginator(batches_qs, page_size)

    page_number = request.GET.get(page_param, 1)
    try:
        page_number = int(page_number)
    except (ValueError, TypeError):
        page_number = 1

    try:
        page = paginator.page(page_number)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)

    # Derive the page's row values from two bounded aggregates (run
    # counts and findings) — never per batch row, never per finding.
    page_batches = list(page.object_list)
    page_batch_ids = [batch.pk for batch in page_batches]
    run_counts = _page_run_counts(page_batch_ids)
    findings_map = _summarize_batch_findings(page_batch_ids)
    batch_history = [
        _batch_history_entry(
            batch,
            run_counts[batch.pk],
            findings_map.get(batch.pk, {}),
        )
        for batch in page_batches
    ]

    return {
        "batch_history": batch_history,
        "batch_page": page,
        "batch_page_range": list(paginator.get_elided_page_range(page.number)),
    }


@login_required
def monitor_risco(request: HttpRequest) -> HttpResponse:
    """Risk monitor: search keywords in clinical events.

    Supports multiple comma-separated terms and a time period
    dropdown (24h, 48h, 7 days). Results are grouped by patient
    in Bootstrap accordion cards with highlighted snippets.

    Uses the existing search service (SearchQueryParams) when
    real data is available, with fallback demo results.
    """
    termos = request.GET.get("q", "").strip()
    periodo = request.GET.get("periodo", "48h").strip()

    resultados: list[dict] = []

    if termos:
        # Try real search first, fall back to demo if no results
        resultados = _search_clinical_events_html(termos, periodo)
        if not resultados:
            resultados = _demo_resultados(termos)

    context = {
        "page_title": "Monitor de Risco",
        "termos": termos,
        "periodo": periodo,
        "resultados": resultados,
        "total_pacientes": len(resultados),
        "total_ocorrencias": sum(r["ocorrencias"] for r in resultados),
    }
    return render(request, "services_portal/monitor_risco.html", context)


def _search_clinical_events_html(termos: str, periodo: str) -> list[dict]:
    """Attempt real clinical event search, return empty if backend unavailable."""
    try:
        from apps.search.services import SearchQueryParams, search_clinical_events

        # Calculate date_from based on period
        days_map = {"24h": 1, "48h": 2, "7d": 7}
        days = days_map.get(periodo, 2)
        from datetime import datetime as dt_mod

        date_from = dt_mod.combine(
            date.today() - timedelta(days=days),
            dt_mod.min.time(),
        )

        params = SearchQueryParams(
            query=termos,
            date_from=date_from,
        )
        qs = search_clinical_events(params)[:50]

        # Group results by patient
        grouped: dict[int, dict] = {}
        for event in qs:
            pid = event.patient_id
            if pid not in grouped:
                grouped[pid] = {
                    "patient_id": pid,
                    "patient_name": event.patient.name,
                    "patient_record": event.patient.patient_source_key,
                    "admission_ward": "",
                    "ocorrencias": 0,
                    "eventos": [],
                }
            grouped[pid]["ocorrencias"] += 1
            grouped[pid]["eventos"].append({
                "texto": event.content_text[:200],
                "data": event.happened_at.strftime("%d/%m %H:%M"),
                "autor": event.author_name or "",
            })

        return list(grouped.values())
    except Exception:
        return []


def _demo_resultados(termos: str) -> list[dict]:
    """Generate demo results for risk monitor visualization."""
    t = termos.split(",")[0].strip().lower() if termos else "queda"
    return [
        {
            "patient_id": 1,
            "patient_name": "Fulano de Tal",
            "patient_record": "00123",
            "admission_ward": "202-A",
            "ocorrencias": 2,
            "eventos": [
                {
                    "texto": (
                        f"Paciente com risco de {t} alto,"
                        " orientado a manter grades elevadas"
                        " e campainha ao alcance."
                    ),
                    "data": "23/01 10:00",
                    "autor": "Enfermeiro Carlos",
                },
                {
                    "texto": (
                        f"Reavaliado risco de {t}."
                        " Mantida escala de Morse em 45 pontos."
                    ),
                    "data": "23/01 16:30",
                    "autor": "Fisioterapeuta Ana",
                },
            ],
        },
        {
            "patient_id": 2,
            "patient_name": "Beltrano de Souza",
            "patient_record": "00456",
            "admission_ward": "UTI-05",
            "ocorrencias": 1,
            "eventos": [
                {
                    "texto": (
                        f"Paciente apresentou episódio de {t}"
                        " durante a madrugada. Realizado"
                        " curativo em região frontal."
                    ),
                    "data": "24/01 03:15",
                    "autor": "Enfermeira Julia",
                },
            ],
        },
    ]


# ── Template record helpers (normalized → dict fallback) ──────────────


def _admission_records_for_template(entry) -> tuple[list[dict], list[str]]:
    """Build template-friendly records from AdmissionRecord or raw_data."""
    if entry and hasattr(entry, "records"):
        record_objs = list(entry.records.all())
        if record_objs:
            recs = []
            for r in record_objs:
                d = {
                    "prontuario": r.prontuario,
                    "nome": r.nome,
                    "data_internacao": r.data_internacao,
                }
                d.update(r.raw_extra)
                recs.append(d)
            return recs, list(recs[0].keys())
    # Fallback to raw_data
    records = entry.raw_data if entry else []
    columns = list(records[0].keys()) if records else []
    return records, columns


def _death_records_for_template(entry) -> tuple[list[dict], list[str]]:
    """Build template-friendly records from DeathRecord or raw_data."""
    if entry and hasattr(entry, "records"):
        record_objs = list(entry.records.all())
        if record_objs:
            recs = []
            for r in record_objs:
                d = {
                    "prontuario": r.prontuario,
                    "nome": r.nome,
                    "data_obito": r.data_obito,
                }
                d.update(r.raw_extra)
                recs.append(d)
            return recs, list(recs[0].keys())
    records = entry.raw_data if entry else []
    columns = list(records[0].keys()) if records else []
    return records, columns


_HIGH_TURNOVER_KEYWORDS = (
    "CRPA", "SALA", "OBSERVACAO", "OBSERVAÇÃO",
    "PS", "EMERGENCIA", "EMERGÊNCIA", "PRONTO",
)


def _is_high_turnover_sector(sector: str) -> bool:
    """Check if a sector name indicates high patient turnover."""
    if not sector:
        return False
    upper = sector.upper()
    return any(kw in upper for kw in _HIGH_TURNOVER_KEYWORDS)


@login_required
def sector_passage_history(request: HttpRequest) -> HttpResponse:
    """Setores > Histórico de Passagem: patients who passed through a sector.

    Shows patients whose movement through the selected sector was captured
    by census snapshots within the period.  Ground-truth for "currently in
    sector" is the latest CensusSnapshot, not PatientMovement flags.

    GET params:
        setor — sector name (default: first sector from movements)
        dias  — period in days: 7, 30, 90 (default: 7)
    """
    dias_str = request.GET.get("dias", "7").strip()
    try:
        dias = int(dias_str)
        if dias not in (7, 30, 90):
            dias = 7
    except (ValueError, TypeError):
        dias = 7

    cutoff = timezone.now() - timedelta(days=dias)

    # ── Sectors dropdown ────────────────────────────────────────────
    sectors_list = list(
        PatientMovement.objects.values_list("sector", flat=True)
        .distinct()
        .order_by("sector")
    )

    sector = request.GET.get("setor", "").strip()
    if not sector and sectors_list:
        sector = sectors_list[0]

    # ── Base queryset ───────────────────────────────────────────────
    qs = PatientMovement.objects.filter(
        last_seen_at__gte=cutoff,
    )

    if sector:
        qs = qs.filter(sector=sector)

    qs = qs.select_related("patient")

    # ── Annotate with is_latest flag ─────────────────────────────────
    patient_max_seq = PatientMovement.objects.filter(
        patient=OuterRef("patient")
    ).values("patient").annotate(
        max_seq=Max("sequence")
    ).values("max_seq")

    qs = qs.annotate(
        is_latest=Q(sequence=Subquery(patient_max_seq))
    )

    # ── Ground truth: who is in this sector RIGHT NOW? ───────────────
    latest_census = CensusSnapshot.objects.aggregate(
        latest=Max("captured_at")
    )["latest"]

    current_patient_ids: set[int] = set()
    if latest_census and sector:
        current_prontuarios = CensusSnapshot.objects.filter(
            captured_at=latest_census,
            setor=sector,
            bed_status=BedStatus.OCCUPIED,
        ).values_list("prontuario", flat=True)

        current_pront_list = [p for p in current_prontuarios if p]
        if current_pront_list:
            current_patient_ids = set(
                Patient.objects.filter(
                    patient_source_key__in=current_pront_list
                ).values_list("id", flat=True)
            )

    # ── Summary cards ────────────────────────────────────────────────
    total = qs.count()
    still_in = qs.filter(patient_id__in=current_patient_ids).count()
    left = total - still_in

    today = timezone.localdate()

    # Average stay: separate current patients vs those who left
    avg_current_stay: float | None = None
    avg_completed_stay: float | None = None

    if still_in > 0:
        current_qs = qs.filter(patient_id__in=current_patient_ids)
        current_days = [
            max((today - m.movement_date).days, 0)
            for m in current_qs.iterator()
        ]
        if current_days:
            avg_current_stay = round(
                sum(current_days) / len(current_days), 1
            )

    if left > 0:
        left_qs = qs.exclude(patient_id__in=current_patient_ids)
        left_days = [
            max((today - m.movement_date).days, 0)
            for m in left_qs.iterator()
        ]
        if left_days:
            avg_completed_stay = round(
                sum(left_days) / len(left_days), 1
            )

    # ── Patient table ────────────────────────────────────────────────
    movements = qs.order_by("-movement_date")

    patients: list[dict[str, Any]] = []
    for m in movements:
        if m.discharge_type:
            destination = m.discharge_type
        elif m.patient_id in current_patient_ids:
            destination = "(no setor)"
        else:
            destination = "(não está mais no setor)"

        days_in_sector = (today - m.movement_date).days
        if days_in_sector < 0:
            days_in_sector = 0

        patients.append({
            "name": m.patient.name,
            "prontuario": m.patient.patient_source_key,
            "entry_date": m.movement_date,
            "days": days_in_sector,
            "destination": destination,
        })

    context = {
        "page_title": "Setores — Histórico de Passagem",
        "sectors": sectors_list,
        "selected_sector": sector,
        "period_days": dias,
        "period_options": [7, 30, 90],
        "summary": {
            "total": total,
            "still_in": still_in,
            "left": left,
            "avg_current_stay": avg_current_stay,
            "avg_completed_stay": avg_completed_stay,
        },
        "patients": patients,
        "active_tab": "setores",
        "high_turnover_warning": (
            _is_high_turnover_sector(sector) if sector else False
        ),
    }
    return render(
        request,
        "services_portal/sector_passage_history.html",
        context,
    )


@login_required
def sector_occupation(request: HttpRequest) -> HttpResponse:
    """Redirect to renamed Histórico de Passagem page."""
    from django.shortcuts import redirect
    return redirect("services_portal:sector_passage_history")


@login_required
def sector_indicators(request: HttpRequest) -> HttpResponse:
    """Setores > Indicadores: aggregated analytics from PatientMovement.

    GET params:
        dias — period in days: 7, 30, 90, 180 (default: 30)
        origem — optional origin sector to filter Card 2 (flow)

    Provides 4 analytical cards in context:
        avg_stay, destinations, long_stay, bottlenecks

    Cards now use CensusSnapshot as ground truth for current occupancy
    and next-movement dates for actual stay calculation.
    """
    dias_str = request.GET.get("dias", "30").strip()
    try:
        dias = int(dias_str)
        if dias not in (7, 30, 90, 180):
            dias = 30
    except (ValueError, TypeError):
        dias = 30

    cutoff = timezone.now() - timedelta(days=dias)
    today = timezone.localdate()

    # ── Shared: latest census ground truth ──────────────────────────
    latest_census = CensusSnapshot.objects.aggregate(
        latest=Max("captured_at")
    )["latest"]

    current_by_sector: dict[str, set[str]] = {}
    if latest_census:
        for snap in CensusSnapshot.objects.filter(
            captured_at=latest_census,
            bed_status=BedStatus.OCCUPIED,
        ):
            pront = snap.prontuario.strip()
            if pront:
                current_by_sector.setdefault(snap.setor, set()).add(pront)

    # ── Card 1: Average stay by sector ──────────────────────────────
    # Correct calculation: for each movement, stay = next movement_date
    # minus this movement_date (or today minus movement_date for the
    # last movement).  Assumes movements are ordered by sequence.
    sector_stays: dict[str, list[int]] = {}
    movements_all = list(
        PatientMovement.objects
        .filter(first_seen_at__gte=cutoff)
        .order_by("patient", "sequence")
    )
    # Group consecutive movements per patient
    for _patient_id, group in groupby(
        movements_all, key=lambda m: m.patient_id
    ):
        mvts = list(group)
        for i, m in enumerate(mvts):
            if i + 1 < len(mvts):
                nxt = mvts[i + 1].movement_date
                days = (nxt - m.movement_date).days
            else:
                days = (today - m.movement_date).days
            if days < 0:
                days = 0
            sector_stays.setdefault(m.sector, []).append(days)

    avg_stay: list[dict[str, Any]] = []
    for sector, stays in sector_stays.items():
        if stays:
            avg_stay.append({
                "sector": sector,
                "avg_days": round(sum(stays) / len(stays), 1),
            })
    avg_stay.sort(key=lambda x: -x["avg_days"])

    # ── Card 2: Top destination sectors from origin ─────────────────
    # Filters by PREVIOUS movement's sector (actual clinical origin),
    # not the census 'origin' field (which contains bed codes).
    origem = request.GET.get("origem", "").strip()

    dest_qs: QuerySet
    if origem:
        # Find movements whose previous movement was in sector `origem`
        prev_sector_subq = PatientMovement.objects.filter(
            patient=OuterRef("patient"),
            sequence=OuterRef("sequence") - 1,
        ).values("sector")[:1]

        dest_qs = (
            PatientMovement.objects
            .filter(first_seen_at__gte=cutoff)
            .annotate(prev_sector=Subquery(prev_sector_subq))
            .filter(prev_sector=origem)
        )
    else:
        dest_qs = PatientMovement.objects.filter(first_seen_at__gte=cutoff)

    destinations = list(
        dest_qs
        .values("sector")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    )

    # Origin dropdown: now shows actual sector names (not bed codes)
    origin_options = sorted(
        PatientMovement.objects
        .order_by()  # clear Meta.ordering so distinct() works on sector alone
        .values_list("sector", flat=True)
        .distinct()
    )

    # ── Card 3: Long-stay patients (>15 days) ───────────────────────
    # Only counts patients who are STILL in the sector (per latest
    # census), not just anyone with discharge_type="".
    long_stay_threshold = timezone.now() - timedelta(days=15)
    long_stay_counts: dict[str, int] = {}

    long_movements = PatientMovement.objects.filter(
        first_seen_at__lte=long_stay_threshold,
    ).select_related("patient")

    for m in long_movements.iterator():
        pront = m.patient.patient_source_key
        if pront and pront in current_by_sector.get(m.sector, set()):
            long_stay_counts[m.sector] = (
                long_stay_counts.get(m.sector, 0) + 1
            )

    long_stay: list[dict[str, Any]] = sorted(
        [{"sector": s, "count": c} for s, c in long_stay_counts.items()],
        key=lambda x: -x["count"],
    )

    # ── Card 4: Bottlenecks (entries > exits) ───────────────────────
    # Entry: movement first seen in period.
    # Exit:  movement last seen in period AND patient NOT in latest
    #        census for that sector (they left).
    entries_qs = (
        PatientMovement.objects
        .filter(first_seen_at__gte=cutoff)
        .values("sector")
        .annotate(entry_count=Count("id"))
    )
    entries_map: dict[str, int] = {
        e["sector"]: e["entry_count"] for e in entries_qs
    }

    exits_map: dict[str, int] = {}
    exit_movements = PatientMovement.objects.filter(
        last_seen_at__gte=cutoff,
    ).select_related("patient")
    for m in exit_movements.iterator():
        pront = m.patient.patient_source_key
        if pront and pront not in current_by_sector.get(m.sector, set()):
            exits_map[m.sector] = exits_map.get(m.sector, 0) + 1

    all_sectors = set(list(entries_map.keys()) + list(exits_map.keys()))
    bottlenecks: list[dict[str, Any]] = []
    for sector in sorted(all_sectors):
        entry_count = entries_map.get(sector, 0)
        exit_count = exits_map.get(sector, 0)
        net = entry_count - exit_count
        if net > 0:
            bottlenecks.append({
                "sector": sector,
                "entries": entry_count,
                "exits": exit_count,
                "net": net,
            })
    bottlenecks.sort(key=lambda b: -b["net"])

    context = {
        "page_title": "Setores — Indicadores",
        "period_days": dias,
        "period_options": [7, 30, 90, 180],
        "avg_stay": avg_stay,
        "origin_filter": origem,
        "origin_options": origin_options,
        "destinations": destinations,
        "long_stay": long_stay,
        "bottlenecks": bottlenecks,
    }
    return render(
        request, "services_portal/sector_indicators.html", context
    )


# ---------------------------------------------------------------------------
# RPSA-S6: Permission-protected reconciliation review (queue, detail, CSV).
#
# Identity rules: patient name and record number are read here only to
# render the protected pages and build the streamed CSV for users holding
# ``patients.review_reconciliation_cases``. No logger call and no persisted
# file may receive them. Export logging carries aggregate outcome metadata
# only (row count, filter summary, success/failure).
# ---------------------------------------------------------------------------

RECONCILIATION_REVIEW_PERMISSION = "patients.review_reconciliation_cases"
"""Dedicated review permission created by RPSA-S5 migration 0005."""

_QUEUE_PAGE_SIZE = 25
_QUEUE_EVIDENCE_STATUSES = (
    RECONCILIATION_STATUS_PENDING,
    RECONCILIATION_STATUS_AMBIGUOUS,
    RECONCILIATION_STATUS_CONFLICT,
)
_QUEUE_STATUS_LABELS = {
    "open": "Aberto",
    RECONCILIATION_STATUS_PENDING: "Pendente",
    RECONCILIATION_STATUS_AMBIGUOUS: "Ambíguo",
    RECONCILIATION_STATUS_CONFLICT: "Conflito",
    StaleAdmissionCase.ResolutionReason.REAPPEARED: "Reapareceu no censo",
    StaleAdmissionCase.ResolutionReason.EXIT_CONFIRMED: "Saída confirmada",
}
_QUEUE_TIPO_LABELS = {
    "case": "Caso de ausência",
    "discharge": "Evidência de alta",
    "death": "Evidência de óbito",
}
_QUEUE_STATUS_OPTIONS = [
    ("", "Todos (fila ativa)"),
    ("open", "Casos abertos"),
    (
        StaleAdmissionCase.EnqueueOutcome.CONCLUSIVE_NO_EXIT,
        "Casos abertos — aberta na fonte (AGHU)",
    ),
    (
        StaleAdmissionCase.EnqueueOutcome.MISSING_FROM_SOURCE,
        "Casos abertos — ausente na fonte (possível estorno)",
    ),
    (
        StaleAdmissionCase.EnqueueOutcome.INCONCLUSIVE,
        "Casos abertos — confirmação inconclusiva",
    ),
    (RECONCILIATION_STATUS_PENDING, "Evidência pendente"),
    (RECONCILIATION_STATUS_AMBIGUOUS, "Evidência ambígua"),
    (RECONCILIATION_STATUS_CONFLICT, "Evidência em conflito"),
    (
        StaleAdmissionCase.ResolutionReason.REAPPEARED,
        "Resolvidos — reapareceu no censo",
    ),
    (
        StaleAdmissionCase.ResolutionReason.EXIT_CONFIRMED,
        "Resolvidos — saída confirmada",
    ),
]
_QUEUE_SUSPICION_OPTIONS = [
    ("", "Todas as suspeitas"),
    (
        StaleAdmissionCase.SuspicionKind.CENSUS_ABSENCE,
        STALE_SUSPICION_KIND_LABELS[
            StaleAdmissionCase.SuspicionKind.CENSUS_ABSENCE
        ],
    ),
    (
        StaleAdmissionCase.SuspicionKind.SUPERSEDED_BY_NEWER_OPEN_ADMISSION,
        STALE_SUSPICION_KIND_LABELS[
            StaleAdmissionCase.SuspicionKind.SUPERSEDED_BY_NEWER_OPEN_ADMISSION
        ],
    ),
]
_QUEUE_CASE_OUTCOME_STATUSES = (
    StaleAdmissionCase.EnqueueOutcome.CONCLUSIVE_NO_EXIT,
    StaleAdmissionCase.EnqueueOutcome.MISSING_FROM_SOURCE,
    StaleAdmissionCase.EnqueueOutcome.INCONCLUSIVE,
)
_QUEUE_SUSPICION_KINDS = (
    StaleAdmissionCase.SuspicionKind.CENSUS_ABSENCE,
    StaleAdmissionCase.SuspicionKind.SUPERSEDED_BY_NEWER_OPEN_ADMISSION,
)
_QUEUE_TIPO_OPTIONS = [
    ("", "Todas as origens"),
    ("case", "Caso de ausência (censo)"),
    ("discharge", "Evidência de alta"),
    ("death", "Evidência de óbito"),
]
_QUEUE_IDADE_OPTIONS = [
    ("", "Qualquer idade"),
    ("7", "Até 7 dias"),
    ("30", "Até 30 dias"),
    ("90", "Até 90 dias"),
]
_QUEUE_EVIDENCE_KINDS: dict[str, dict[str, Any]] = {
    "alta": {
        "model": DischargeRecord,
        "source_kind": EVIDENCE_SOURCE_DISCHARGE_RECORD,
        "tipo_label": _QUEUE_TIPO_LABELS["discharge"],
    },
    "obito": {
        "model": DeathRecord,
        "source_kind": EVIDENCE_SOURCE_DEATH_RECORD,
        "tipo_label": _QUEUE_TIPO_LABELS["death"],
    },
}
_MIN_SORT_TIME = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
_CSV_HEADERS = [
    "Tipo",
    "Status",
    "Prontuario",
    "Nome",
    "Referencia",
    "Detalhe",
    "Suspeita",
    "Confirmacao",
]


def _case_status_label(case: StaleAdmissionCase) -> str:
    """Return Portuguese sentence-case queue status label for a case."""
    if case.resolution_reason:
        return _QUEUE_STATUS_LABELS.get(case.resolution_reason, "Aberto")
    if case.last_enqueue_outcome:
        return STALE_ENQUEUE_OUTCOME_LABELS.get(
            case.last_enqueue_outcome, "Aberto"
        )
    return "Aberto"


class _CsvEcho:
    """csv.writer sink that returns each serialized row for streaming."""

    def write(self, value: str) -> str:
        return value


def _require_reconciliation_review(request: HttpRequest) -> None:
    """Deny non-reviewers with 403 and no disclosure of case existence.

    Anonymous requests never reach this check: ``@login_required`` keeps
    the portal's existing login-redirect behavior. Authenticated users
    without the dedicated permission get ``PermissionDenied`` (403).
    """
    if not request.user.has_perm(RECONCILIATION_REVIEW_PERMISSION):
        raise PermissionDenied


# ---------------------------------------------------------------------------
# SCPED-S3: aggregate-only quality comparison on the protected review page.
#
# Identity rules: the comparison payload is built exclusively from daily
# counts — labels and integer totals. No logger call, payload field or
# template fragment below may carry a patient name, record number,
# admission key or clinical text. The view is read-only (R5): it never
# updates a rule, status, reconciliation event or admission.
# ---------------------------------------------------------------------------

_QUALITY_PERIOD_OPTIONS = (30, 60, 90, 180, 365)
_QUALITY_SERIES_LABELS = {
    "captured": "Saídas capturadas (saida_em)",
    "reconciled": "Saídas canônicas reconciliadas",
    "summary": "Sumários médicos (alta_em)",
}


def _captured_exit_day_counts(
    window_start: date, window_end_exclusive: date
) -> dict[date, int]:
    """Counts of evidence rows with ``saida_em`` per America/Bahia day.

    SCPED-S1/S3: captured exits count regardless of reconciliation
    status, mirroring the primary management chart series.
    """
    rows = (
        DischargeRecord.objects.filter(saida_em__isnull=False)
        .annotate(exit_day=TruncDate("saida_em", tzinfo=BAHIA_TZ))
        .filter(exit_day__gte=window_start, exit_day__lt=window_end_exclusive)
        .values("exit_day")
        .annotate(total=Count("id"))
        .values_list("exit_day", "total")
    )
    return dict(rows)


def _reconciled_exit_day_counts(
    window_start: date, window_end_exclusive: date
) -> dict[date, int]:
    """Canonical reconciled hospital exits per America/Bahia day.

    Same domain semantics as the ``DailyDischargeCount`` refresh
    (ADR-0009/RPSA-S8): canonical admissions with ``discharge_date`` set
    whose latest reconciled ``ReconciliationEvent`` carries the
    ``hospital_discharge`` exit type. Death exits and merged duplicates
    are excluded. The read is aggregate-only and never mutates state.
    """
    latest_reconciled_exit_type = ReconciliationEvent.objects.filter(
        admission=OuterRef("pk"),
        status=RECONCILIATION_STATUS_RECONCILED,
    ).order_by("-created_at", "-pk").values("exit_type")[:1]
    rows = (
        Admission.objects.filter(discharge_date__isnull=False)
        .annotate(
            latest_exit_type=Subquery(
                latest_reconciled_exit_type,
                output_field=CharField(),
            )
        )
        .filter(latest_exit_type=EXIT_HOSPITAL_DISCHARGE)
        .annotate(exit_day=TruncDate("discharge_date", tzinfo=BAHIA_TZ))
        .filter(exit_day__gte=window_start, exit_day__lt=window_end_exclusive)
        .values("exit_day")
        .annotate(total=Count("pk"))
        .values_list("exit_day", "total")
    )
    return dict(rows)


def _summary_day_counts(
    window_start: date, window_end_exclusive: date
) -> dict[date, int]:
    """Counts of medical summaries (``alta_em``) per America/Bahia day."""
    rows = (
        DischargeRecord.objects.filter(alta_em__isnull=False)
        .annotate(summary_day=TruncDate("alta_em", tzinfo=BAHIA_TZ))
        .filter(summary_day__gte=window_start, summary_day__lt=window_end_exclusive)
        .values("summary_day")
        .annotate(total=Count("id"))
        .values_list("summary_day", "total")
    )
    return dict(rows)


def _quality_comparison_payload(request: HttpRequest) -> dict[str, Any]:
    """Aggregate-only three-series payload over an explicit window.

    Axis: ``?dias=N`` (default 90, 1..365) consecutive ``America/Bahia``
    calendar days ending yesterday, zero-filled. The payload never
    contains patient identity (R4) and is produced by read-only queries
    (R5).
    """
    dias = _parse_dias_param(request)
    today = timezone.localdate(timezone=BAHIA_TZ)
    window_start = today - timedelta(days=dias)
    axis_dates = [window_start + timedelta(days=i) for i in range(dias)]

    captured = _captured_exit_day_counts(window_start, today)
    reconciled = _reconciled_exit_day_counts(window_start, today)
    summaries = _summary_day_counts(window_start, today)

    counts = {
        "captured_counts": [captured.get(day, 0) for day in axis_dates],
        "reconciled_counts": [reconciled.get(day, 0) for day in axis_dates],
        "summary_counts": [summaries.get(day, 0) for day in axis_dates],
    }
    has_data = any(
        value > 0
        for series in counts.values()
        for value in series
    )
    return {
        "labels": [day.strftime("%d/%m/%Y") for day in axis_dates],
        **counts,
        "has_data": has_data,
        "dias": dias,
        "period_start": window_start.isoformat(),
        "period_end": axis_dates[-1].isoformat(),
    }


def _queue_filter_values(request: HttpRequest) -> tuple[str, str, str, str]:
    return (
        request.GET.get("status", "").strip(),
        request.GET.get("tipo", "").strip(),
        request.GET.get("idade", "").strip(),
        request.GET.get("suspicion_kind", "").strip(),
    )


def _reconciliation_queue_rows(
    status: str, tipo: str, idade: str, suspicion_kind: str = ""
) -> list[dict[str, object]]:
    """One coherent review surface: open cases UNION review evidence.

    - Cases: open by default; resolved cases only when the status filter
      explicitly asks for ``reappeared``/``exit_confirmed``.
    - Evidence: ``DischargeRecord``/``DeathRecord`` rows whose
      reconciliation status is ``pending``/``ambiguous``/``conflict``.
      ``patient_not_found`` and ``admission_not_found`` rows are NOT queue
      items (extraction already enqueues bounded sync for them).
    Filters narrow by status, source type, suspicion kind, and age (anchor
    within the last N days). Output is oldest-anchor first (deterministic).
    """
    show_cases = tipo in ("", "case")
    show_discharges = tipo in ("", "discharge")
    show_deaths = tipo in ("", "death")
    evidence_statuses: tuple[str, ...] = _QUEUE_EVIDENCE_STATUSES
    resolved_case_status = ""
    open_case_outcome = ""
    if status == "open":
        evidence_statuses = ()
    elif status in _QUEUE_CASE_OUTCOME_STATUSES:
        open_case_outcome = status
        evidence_statuses = ()
    elif status in (
        StaleAdmissionCase.ResolutionReason.REAPPEARED,
        StaleAdmissionCase.ResolutionReason.EXIT_CONFIRMED,
    ):
        resolved_case_status = status
        evidence_statuses = ()
    elif status in _QUEUE_EVIDENCE_STATUSES:
        show_cases = False
        evidence_statuses = (status,)

    if suspicion_kind in _QUEUE_SUSPICION_KINDS:
        evidence_statuses = ()

    rows: list[dict[str, Any]] = []
    if show_cases:
        case_qs = StaleAdmissionCase.objects.select_related("admission__patient")
        if resolved_case_status:
            case_qs = case_qs.filter(
                resolved_at__isnull=False,
                resolution_reason=resolved_case_status,
            )
        else:
            case_qs = case_qs.filter(resolved_at__isnull=True)
            if open_case_outcome:
                case_qs = case_qs.filter(
                    last_enqueue_outcome=open_case_outcome
                )
        if suspicion_kind in _QUEUE_SUSPICION_KINDS:
            case_qs = case_qs.filter(suspicion_kind=suspicion_kind)
        for case in case_qs:
            rows.append(
                {
                    "kind": "case",
                    "pk": case.pk,
                    "status_label": _case_status_label(case),
                    "tipo_label": _QUEUE_TIPO_LABELS["case"],
                    "suspicion_kind": case.suspicion_kind,
                    "suspicion_kind_label": STALE_SUSPICION_KIND_LABELS.get(
                        case.suspicion_kind, "-"
                    ),
                    "enqueue_outcome": case.last_enqueue_outcome,
                    "enqueue_outcome_label": STALE_ENQUEUE_OUTCOME_LABELS.get(
                        case.last_enqueue_outcome, "-"
                    ),
                    "anchor_at": case.first_absence_at,
                    "patient_name": case.admission.patient.name,
                    "patient_record": case.admission.patient.patient_source_key,
                    "detail_url": reverse(
                        "services_portal:reconciliation_case_detail",
                        args=[case.pk],
                    ),
                }
            )
    if evidence_statuses:
        if show_discharges:
            for record in DischargeRecord.objects.filter(
                reconciliation_status__in=evidence_statuses
            ):
                rows.append(
                    {
                        "kind": "discharge",
                        "pk": record.pk,
                        "status_label": _QUEUE_STATUS_LABELS.get(
                            record.reconciliation_status, "Pendente"
                        ),
                        "tipo_label": _QUEUE_TIPO_LABELS["discharge"],
                        "suspicion_kind": "",
                        "suspicion_kind_label": "-",
                        "enqueue_outcome": "",
                        "enqueue_outcome_label": "-",
                        "anchor_at": record.saida_em or record.alta_em,
                        "patient_name": record.nome,
                        "patient_record": record.prontuario,
                        "detail_url": reverse(
                            "services_portal:reconciliation_evidence_detail",
                            args=["alta", record.pk],
                        ),
                    }
                )
        if show_deaths:
            for death_record in DeathRecord.objects.filter(
                reconciliation_status__in=evidence_statuses
            ):
                anchor = death_record.obito_em or datetime.combine(
                    death_record.date, datetime.min.time(), tzinfo=dt_timezone.utc
                )
                rows.append(
                    {
                        "kind": "death",
                        "pk": death_record.pk,
                        "status_label": _QUEUE_STATUS_LABELS.get(
                            death_record.reconciliation_status, "Pendente"
                        ),
                        "tipo_label": _QUEUE_TIPO_LABELS["death"],
                        "suspicion_kind": "",
                        "suspicion_kind_label": "-",
                        "enqueue_outcome": "",
                        "enqueue_outcome_label": "-",
                        "anchor_at": anchor,
                        "patient_name": death_record.nome,
                        "patient_record": death_record.prontuario,
                        "detail_url": reverse(
                            "services_portal:reconciliation_evidence_detail",
                            args=["obito", death_record.pk],
                        ),
                    }
                )

    if idade in {"7", "30", "90"}:
        cutoff = timezone.now() - timedelta(days=int(idade))
        rows = [
            row
            for row in rows
            if isinstance(row["anchor_at"], datetime)
            and row["anchor_at"] >= cutoff
        ]
    rows.sort(
        key=lambda row: (
            row["anchor_at"] or _MIN_SORT_TIME,
            str(row["kind"]),
            int(row["pk"]),
        )
    )
    return rows


def _reconciliation_csv_lines(
    rows: list[dict[str, Any]],
) -> Iterator[str]:
    """Stream the queue rows as CSV lines — never a server-side file."""
    writer = csv.writer(_CsvEcho())
    yield writer.writerow(_CSV_HEADERS)
    for row in rows:
        anchor = row["anchor_at"]
        anchor_label = (
            timezone.localtime(anchor).strftime("%d/%m/%Y %H:%M")
            if isinstance(anchor, datetime)
            else ""
        )
        yield writer.writerow(
            [
                row["tipo_label"],
                row["status_label"],
                row["patient_record"],
                row["patient_name"],
                anchor_label,
                row["detail_url"],
                row.get("suspicion_kind_label", "-"),
                row.get("enqueue_outcome_label", "-"),
            ]
        )


def _format_review_dt(value: datetime | None) -> str:
    if value is None:
        return "-"
    return timezone.localtime(value).strftime("%d/%m/%Y %H:%M")


def _format_review_date(value: datetime | None) -> str:
    """Date-only rendering for date-only death closures (D2): the D
    00:00 carrier hour is never displayed as source information."""
    if value is None:
        return "-"
    return timezone.localtime(value).strftime("%d/%m/%Y")


def _merged_state(admission: Admission | None) -> dict[str, object] | None:
    """Merged/canonical maintenance labels for the linked admission.

    Forward FK access uses the base manager and reverse lookups use
    ``all_objects``, so merged rows stay visible for authorized
    maintenance display.
    """
    if admission is None:
        return None
    merged_into = admission.merged_into
    merged_from = list(
        Admission.all_objects.filter(merged_into_id=admission.pk).order_by("pk")
    )
    if merged_into is None and not merged_from:
        return None
    return {"merged_into": merged_into, "merged_from": merged_from}


def _event_view(event: ReconciliationEvent) -> dict[str, str]:
    """Structural audit display — never clinical text.

    A date-only death closure (D2) renders its new exit at date
    precision, and a rollback of such a closure renders the undone
    carrier the same way; every other value keeps date and hour.
    """
    if event_is_date_only_exit(event):
        new_label = _format_review_date(event.new_discharge_date)
    else:
        new_label = _format_review_dt(event.new_discharge_date)
    if event_undoes_date_only_exit(event):
        prior_label = _format_review_date(event.prior_discharge_date)
    else:
        prior_label = _format_review_dt(event.prior_discharge_date)
    return {
        "when": _format_review_dt(event.created_at),
        "status_label": event.get_status_display(),
        "exit_type_label": event.get_exit_type_display(),
        "reason_code": event.reason_code or "-",
        "prior": prior_label,
        "new": new_label,
        "source_label": f"{event.source_kind}#{event.source_id}",
        "operation_uuid": str(event.operation_uuid),
    }


@login_required
@require_GET
def reconciliation_queue(request: HttpRequest) -> HttpResponse:
    """Protected review queue: open cases plus review-set evidence."""
    _require_reconciliation_review(request)
    status, tipo, idade, suspicion_kind = _queue_filter_values(request)
    rows = _reconciliation_queue_rows(status, tipo, idade, suspicion_kind)
    paginator = Paginator(rows, _QUEUE_PAGE_SIZE)
    try:
        page_number = int(request.GET.get("page", 1))
    except (TypeError, ValueError):
        page_number = 1
    try:
        page_obj = paginator.page(page_number)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    params = request.GET.copy()
    params.pop("page", None)
    context = {
        "page_title": "Revisão de Reconciliação",
        "page_obj": page_obj,
        "total": paginator.count,
        "status_filter": status,
        "tipo_filter": tipo,
        "idade_filter": idade,
        "suspicion_kind_filter": suspicion_kind,
        "status_options": _QUEUE_STATUS_OPTIONS,
        "tipo_options": _QUEUE_TIPO_OPTIONS,
        "idade_options": _QUEUE_IDADE_OPTIONS,
        "suspicion_options": _QUEUE_SUSPICION_OPTIONS,
        "querystring": params.urlencode(),
        # SCPED-S3: aggregate-only quality comparison (same permission).
        "quality_comparison": _quality_comparison_payload(request),
        "quality_period_options": _QUALITY_PERIOD_OPTIONS,
        "quality_series_labels": _QUALITY_SERIES_LABELS,
    }
    return render(request, "services_portal/reconciliation_queue.html", context)


@login_required
@require_GET
def reconciliation_case_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Protected detail of one stale-admission case and its audit trail."""
    _require_reconciliation_review(request)
    case = get_object_or_404(
        StaleAdmissionCase.objects.select_related("admission__patient"), pk=pk
    )
    admission = case.admission
    if admission_has_date_only_closure(admission):
        recorded_exit = _format_review_date(admission.discharge_date)
    else:
        recorded_exit = _format_review_dt(admission.discharge_date)
    context = {
        "page_title": "Reconciliação — caso de ausência",
        "kind_label": _QUEUE_TIPO_LABELS["case"],
        "status_label": _case_status_label(case),
        "patient_name": admission.patient.name,
        "patient_record": admission.patient.patient_source_key,
        "fields": [
            (
                "Tipo de suspeita",
                STALE_SUSPICION_KIND_LABELS.get(
                    case.suspicion_kind, case.get_suspicion_kind_display()
                ),
            ),
            ("Chave da internação", admission.source_admission_key),
            ("Sistema de origem", admission.source_system),
            ("Internação", _format_review_dt(admission.admission_date)),
            ("Saída registrada", recorded_exit),
            ("Setor / leito", admission.ward or "-"),
            ("Leito", admission.bed or "-"),
            ("Primeira ausência", _format_review_dt(case.first_absence_at)),
            ("Última ausência", _format_review_dt(case.last_absence_at)),
            ("Run da primeira ausência", case.first_absence_run_id),
            ("Run da última ausência", case.last_absence_run_id),
            ("Resolvido em", _format_review_dt(case.resolved_at)),
            (
                "Motivo da resolução",
                case.get_resolution_reason_display() or "-",
            ),
            (
                "Última confirmação solicitada",
                _format_review_dt(case.last_enqueued_at),
            ),
            (
                "Resultado da confirmação",
                STALE_ENQUEUE_OUTCOME_LABELS.get(
                    case.last_enqueue_outcome, "-"
                ),
            ),
        ],
        "merged_state": _merged_state(admission),
        "events": [
            _event_view(event)
            for event in admission.reconciliation_events.all()
        ],
        "back_url": reverse("services_portal:reconciliation_queue"),
    }
    return render(request, "services_portal/reconciliation_detail.html", context)


@login_required
@require_GET
def reconciliation_evidence_detail(
    request: HttpRequest, kind: str, pk: int
) -> HttpResponse:
    """Protected detail of one discharge/death evidence row."""
    _require_reconciliation_review(request)
    spec = _QUEUE_EVIDENCE_KINDS.get(kind)
    if spec is None:
        raise Http404("Unknown reconciliation evidence kind")
    record = get_object_or_404(spec["model"], pk=pk)
    patient_name = str(record.nome)
    patient_record = str(record.prontuario)
    if record.admission is not None:
        patient_name = patient_name or record.admission.patient.name
        patient_record = patient_record or record.admission.patient.patient_source_key
    if kind == "alta":
        fields: list[tuple[str, object]] = [
            ("Saída efetiva (saida_em)", _format_review_dt(record.saida_em)),
            ("Registro de alta (alta_em)", _format_review_dt(record.alta_em)),
            ("Data de internação (fonte)", record.data_internacao or "-"),
            ("Leito", record.leito or "-"),
            ("Especialidade", record.especialidade or "-"),
        ]
    else:
        fields = [
            ("Óbito (data e hora completas)", _format_review_dt(record.obito_em)),
            ("Data do óbito (fonte)", record.data_obito or "-"),
            ("Data do registro", record.date.strftime("%d/%m/%Y")),
        ]
    fields = [
        ("Status de reconciliação", record.get_reconciliation_status_display()),
        ("Reconciliado em", _format_review_dt(record.reconciled_at)),
        *fields,
        (
            "Internação vinculada",
            record.admission_id if record.admission_id is not None else "-",
        ),
    ]
    context = {
        "page_title": "Reconciliação — evidência de saída",
        "kind_label": spec["tipo_label"],
        "status_label": record.get_reconciliation_status_display(),
        "patient_name": patient_name,
        "patient_record": patient_record,
        "fields": fields,
        "merged_state": _merged_state(record.admission),
        "events": [
            _event_view(event)
            for event in ReconciliationEvent.objects.filter(
                source_kind=spec["source_kind"], source_id=record.pk
            )
        ],
        "back_url": reverse("services_portal:reconciliation_queue"),
    }
    return render(request, "services_portal/reconciliation_detail.html", context)


@login_required
@require_GET
def reconciliation_export_csv(request: HttpRequest) -> HttpResponseBase:
    """Ephemeral streamed CSV of the filtered queue — no server-side file.

    Same permission as the queue. Export logging records actor-independent
    aggregate outcome metadata only (row count, filter summary); never a
    patient name, record number or CSV body.
    """
    _require_reconciliation_review(request)
    status, tipo, idade, suspicion_kind = _queue_filter_values(request)
    try:
        rows = _reconciliation_queue_rows(status, tipo, idade, suspicion_kind)
    except Exception:
        logger.error(
            "reconciliation export failed: rows unknown, status=%s tipo=%s "
            "idade=%s suspicion_kind=%s",
            status or "*",
            tipo or "*",
            idade or "*",
            suspicion_kind or "*",
        )
        raise
    logger.info(
        "reconciliation export ok: rows=%d status=%s tipo=%s idade=%s "
        "suspicion_kind=%s",
        len(rows),
        status or "*",
        tipo or "*",
        idade or "*",
        suspicion_kind or "*",
    )
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
    response = StreamingHttpResponse(
        _reconciliation_csv_lines(rows), content_type="text/csv"
    )
    response["Content-Disposition"] = (
        f'attachment; filename="reconciliacao-{stamp}.csv"'
    )
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Pragma"] = "no-cache"
    return response
