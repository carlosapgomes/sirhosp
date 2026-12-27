"""Views for Gestão de Leitos portal."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.bed_management import policy
from apps.bed_management.available_beds import list_available_beds
from apps.bed_management.forms import (
    STATUS_FILTER_ALL,
    STATUS_FILTER_CHOICES,
    TransferObservationForm,
    TransferRequestFilterForm,
)
from apps.bed_management.models import (
    TransferRequest,
    TransferRequestRevision,
    TransferRequestRevisionAction,
    TransferRequestStatus,
)
from apps.bed_management.sectors import (
    MODE_ADULTO,
    MODE_MATERNO_INFANTIL,
    classify_sector_mode,
    normalize_mode,
)
from apps.bed_management.suggestions import (
    TransferSuggestionResult,
    WardMappingLookup,
    load_census_reserva_interna_beds,
    load_ward_mapping_lookup,
    suggest_beds_for_request,
)
from apps.census.models import Specialty

TAB_AVAILABLE = "disponiveis"
TAB_TRANSFERS = "solicitacoes"
BAHIA_TZ = ZoneInfo("America/Bahia")

_STATUS_LABEL_MAP: dict[str, str] = {
    value: label for value, label in TransferRequestStatus.choices
}


@dataclass(frozen=True)
class TransferRevisionViewRow:
    """Presentation row for a single TransferRequestRevision."""

    revision: TransferRequestRevision
    previous_status_label: str
    new_status_label: str
    actor_label: str


@dataclass(frozen=True)
class TransferRequestRow:
    """Presentation row for one TransferRequest on the portal tab."""

    request: TransferRequest
    specialty_name: str
    mode: str
    revisions: list[TransferRevisionViewRow]
    suggestions: TransferSuggestionResult | None
    attend_url: str
    cancel_url: str
    observation_url: str
    reopen_url: str
    history_url: str


@dataclass(frozen=True)
class TransferRequestsResult:
    """Aggregated result payload for the Solicitações de Transferência Interna tab."""

    rows: list[TransferRequestRow]
    unit_options: list[str]
    specialty_options: list[tuple[str, str]]
    selected_status: str
    date_from: str
    date_to: str
    selected_unit: str
    selected_specialty: str
    search_query: str
    filter_warnings: list[str]


def _private_no_store(view_func):
    @wraps(view_func)
    def _wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        response = view_func(request, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    return _wrapped


def _is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request", "") == "true"


def _normalize_tab(raw: str | None) -> str:
    if (raw or "").strip().lower() == TAB_TRANSFERS:
        return TAB_TRANSFERS
    return TAB_AVAILABLE


def _norm_upper(value: str | None) -> str:
    return " ".join((value or "").split()).upper()


def _safe_next(value: str | None) -> str:
    if (
        value
        and value.startswith("/gestao-leitos/")
        and "://" not in value
        and "\\" not in value
        and "\n" not in value
        and "\r" not in value
    ):
        return value
    return f"{reverse('bed_management:index')}?tab={TAB_TRANSFERS}"


def _status_label(status_value: str) -> str:
    if not status_value:
        return "—"
    return _STATUS_LABEL_MAP.get(status_value, status_value)


def _format_revisions(
    revisions: list[TransferRequestRevision],
) -> list[TransferRevisionViewRow]:
    formatted: list[TransferRevisionViewRow] = []
    for rev in revisions:
        if rev.actor is None:
            actor_label = "Sistema"
        else:
            full_name = rev.actor.get_full_name().strip()
            actor_label = full_name or rev.actor.username
        formatted.append(
            TransferRevisionViewRow(
                revision=rev,
                previous_status_label=_status_label(rev.previous_status),
                new_status_label=_status_label(rev.new_status),
                actor_label=actor_label,
            )
        )
    return formatted


def _classify_transfer_mode(
    *,
    origin_group_key: str,
    specialty_code: str,
    accommodation: str,
    mapping_lookup: WardMappingLookup,
) -> str:
    if (
        origin_group_key
        and classify_sector_mode(stable_key=origin_group_key)
        == MODE_MATERNO_INFANTIL
    ):
        return MODE_MATERNO_INFANTIL

    target_keys = mapping_lookup.resolve_targets(specialty_code, accommodation)
    if any(
        classify_sector_mode(stable_key=key) == MODE_MATERNO_INFANTIL
        for key in target_keys
    ):
        return MODE_MATERNO_INFANTIL
    return MODE_ADULTO


def _clean_optional_field(
    field: forms.Field, raw_value: str | None
) -> tuple[object, bool]:
    text = (raw_value or "").strip()
    if not text:
        return None, False
    try:
        return field.clean(text), False
    except ValidationError:
        return None, True


def _list_transfer_requests(request: HttpRequest, *, mode: str) -> TransferRequestsResult:
    valid_statuses = {choice[0] for choice in STATUS_FILTER_CHOICES}
    raw_status = (request.GET.get("status") or "").strip()
    filter_warnings: list[str] = []
    selected_status: str
    if raw_status and raw_status not in valid_statuses:
        selected_status = TransferRequestStatus.PENDING
        filter_warnings.append("Status de filtro inválido; exibindo pendentes.")
    else:
        selected_status = raw_status or TransferRequestStatus.PENDING

    filter_form = TransferRequestFilterForm()
    date_values: dict[str, date | None] = {}
    for field_name, warning in (
        ("data_inicio", "Data inicial inválida (ignorada)."),
        ("data_fim", "Data final inválida (ignorada)."),
    ):
        cleaned, invalid = _clean_optional_field(
            filter_form.fields[field_name], request.GET.get(field_name)
        )
        if invalid:
            filter_warnings.append(warning)
        date_values[field_name] = cleaned if isinstance(cleaned, date) else None

    date_from_val = date_values["data_inicio"]
    date_to_val = date_values["data_fim"]

    text_values: dict[str, str] = {}
    for field_name, warning in (
        ("unidade", "Unidade inválida (ignorada)."),
        ("especialidade", "Especialidade inválida (ignorada)."),
        ("q", "Termo de busca inválido (ignorado)."),
    ):
        cleaned, invalid = _clean_optional_field(
            filter_form.fields[field_name], request.GET.get(field_name)
        )
        if invalid:
            filter_warnings.append(warning)
        text_values[field_name] = str(cleaned or "").strip()

    selected_unit = text_values["unidade"]
    selected_specialty = _norm_upper(text_values["especialidade"])
    search_query = text_values["q"]

    specialty_names: dict[str, str] = {}
    for code, name in Specialty.objects.values_list("code", "name"):
        norm_code = _norm_upper(code)
        if norm_code:
            specialty_names[norm_code] = name.strip()

    mapping_lookup = load_ward_mapping_lookup()

    # Load mode-wide dropdown options in one constant query.
    option_rows = TransferRequest.objects.values_list(
        "origin_unit_name", "specialty_code", "origin_group_key", "accommodation"
    ).distinct()
    unit_set: set[str] = set()
    spec_set: set[str] = set()
    for unit_name, spec_code, origin_key, accom in option_rows:
        row_mode = _classify_transfer_mode(
            origin_group_key=origin_key,
            specialty_code=spec_code,
            accommodation=accom,
            mapping_lookup=mapping_lookup,
        )
        if row_mode != mode:
            continue
        if unit_name:
            unit_set.add(unit_name)
        norm_spec = _norm_upper(spec_code)
        if norm_spec:
            spec_set.add(norm_spec)

    unit_options = sorted(unit_set)
    specialty_options = [
        (
            code,
            f"{code} — {specialty_names[code]}" if code in specialty_names else code,
        )
        for code in sorted(spec_set)
    ]

    qs = TransferRequest.objects.select_related("updated_by").prefetch_related(
        "revisions__actor"
    )
    if selected_status != STATUS_FILTER_ALL:
        qs = qs.filter(local_status=selected_status)
    if date_from_val is not None:
        start_dt = datetime.combine(date_from_val, time.min, tzinfo=BAHIA_TZ)
        qs = qs.filter(requested_at__gte=start_dt)
    if date_to_val is not None:
        end_dt = datetime.combine(
            date_to_val + timedelta(days=1), time.min, tzinfo=BAHIA_TZ
        )
        qs = qs.filter(requested_at__lt=end_dt)
    if selected_unit:
        qs = qs.filter(
            Q(origin_unit_name=selected_unit) | Q(origin_group_key=selected_unit)
        )
    if selected_specialty:
        qs = qs.filter(specialty_code__iexact=selected_specialty)
    if search_query:
        qs = qs.filter(
            Q(patient_name__icontains=search_query)
            | Q(patient_record__icontains=search_query)
            | Q(professor__icontains=search_query)
            | Q(origin_unit_name__icontains=search_query)
            | Q(current_bed__icontains=search_query)
            | Q(granted_bed__icontains=search_query)
            | Q(observation__icontains=search_query)
            | Q(specialty_code__icontains=search_query)
        )

    filtered_requests: list[tuple[TransferRequest, str]] = []
    for req in qs.order_by("-requested_at", "-pk"):
        row_mode = _classify_transfer_mode(
            origin_group_key=req.origin_group_key,
            specialty_code=req.specialty_code,
            accommodation=req.accommodation,
            mapping_lookup=mapping_lookup,
        )
        if row_mode != mode:
            continue
        filtered_requests.append((req, row_mode))

    has_mapped_pending = any(
        req.local_status == TransferRequestStatus.PENDING
        and bool(mapping_lookup.resolve_targets(req.specialty_code, req.accommodation))
        for req, _ in filtered_requests
    )
    if has_mapped_pending:
        census_available, reserva_beds = load_census_reserva_interna_beds()
    else:
        census_available, reserva_beds = False, []

    rows: list[TransferRequestRow] = []
    for req, row_mode in filtered_requests:
        spec_name = specialty_names.get(_norm_upper(req.specialty_code), "")
        revisions = _format_revisions(list(req.revisions.all()))
        suggestions = (
            suggest_beds_for_request(
                specialty_code=req.specialty_code,
                accommodation=req.accommodation,
                patient_sex=req.patient_sex,
                mapping_lookup=mapping_lookup,
                reserva_beds=reserva_beds,
                census_available=census_available,
            )
            if req.local_status == TransferRequestStatus.PENDING
            else None
        )
        rows.append(
            TransferRequestRow(
                request=req,
                specialty_name=spec_name,
                mode=row_mode,
                revisions=revisions,
                suggestions=suggestions,
                attend_url=reverse("bed_management:transfer_attend", args=[req.pk]),
                cancel_url=reverse("bed_management:transfer_cancel", args=[req.pk]),
                observation_url=reverse(
                    "bed_management:transfer_observation", args=[req.pk]
                ),
                reopen_url=reverse("bed_management:transfer_reopen", args=[req.pk]),
                history_url=reverse("bed_management:transfer_history", args=[req.pk]),
            )
        )

    return TransferRequestsResult(
        rows=rows,
        unit_options=unit_options,
        specialty_options=specialty_options,
        selected_status=selected_status,
        date_from=date_from_val.isoformat() if date_from_val else "",
        date_to=date_to_val.isoformat() if date_to_val else "",
        selected_unit=selected_unit,
        selected_specialty=selected_specialty,
        search_query=search_query,
        filter_warnings=filter_warnings,
    )


def _mutation_response(
    request: HttpRequest, *, next_url: str, message: str
) -> HttpResponse:
    messages.success(request, message)
    if _is_htmx(request):
        return HttpResponse("", headers={"HX-Redirect": next_url})
    return redirect(next_url)


def _parse_observation_and_next(
    request: HttpRequest,
) -> tuple[bool, str, str] | HttpResponse:
    form = TransferObservationForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Observação inválida.", status=400)
    has_observation = "observation" in request.POST
    observation = (
        (form.cleaned_data.get("observation") or "") if has_observation else ""
    )
    next_url = _safe_next(form.cleaned_data.get("next"))
    return has_observation, observation, next_url


def _execute_status_transition(
    request: HttpRequest,
    *,
    request_id: int,
    target_status: str,
    success_message: str,
) -> HttpResponse:
    try:
        policy.require_can_write(request.user)
    except PermissionDenied:
        return HttpResponseForbidden(policy.WRITE_DENIED_MESSAGE)

    parsed = _parse_observation_and_next(request)
    if isinstance(parsed, HttpResponse):
        return parsed
    has_observation, observation, next_url = parsed
    actor = request.user if request.user.is_authenticated else None

    with transaction.atomic():
        transfer_req = get_object_or_404(
            TransferRequest.objects.select_for_update(), pk=request_id
        )
        if transfer_req.local_status != TransferRequestStatus.PENDING:
            return HttpResponse(
                "Apenas solicitações pendentes podem receber esta ação.",
                status=400,
            )
        prev_status = transfer_req.local_status
        new_observation = (
            observation if has_observation else transfer_req.observation
        )
        transfer_req.local_status = target_status
        transfer_req.observation = new_observation
        transfer_req.updated_by = actor  # type: ignore[assignment]
        transfer_req.save(
            update_fields=["local_status", "observation", "updated_by", "updated_at"]
        )
        TransferRequestRevision.objects.create(
            transfer_request=transfer_req,
            action=TransferRequestRevisionAction.STATUS_CHANGED,
            previous_status=prev_status,
            new_status=target_status,
            observation=new_observation,
            actor=actor,  # type: ignore[arg-type]
        )

    return _mutation_response(request, next_url=next_url, message=success_message)


@login_required
@_private_no_store
@require_GET
def bed_management_index(request: HttpRequest) -> HttpResponse:
    """Render Gestão de Leitos with Materno-Infantil/Adulto toggle and tabs."""
    mode = normalize_mode(request.GET.get("mode"))
    active_tab = _normalize_tab(request.GET.get("tab"))
    selected_situation = (request.GET.get("situacao") or "").strip()
    selected_unit = (request.GET.get("unidade") or "").strip()
    overdue_only = (request.GET.get("prazo") or "").strip().lower() == "vencido"

    available_result = None
    transfers_result = None
    can_write = False
    if active_tab == TAB_AVAILABLE:
        available_result = list_available_beds(
            mode=mode,
            situation=selected_situation or None,
            unit=selected_unit or None,
            overdue_only=overdue_only,
        )
    else:
        can_write = policy.can_write_bed_management(request.user)
        transfers_result = _list_transfer_requests(request, mode=mode)

    context = {
        "page_title": "Gestão de Leitos",
        "active_menu": "gestao_leitos",
        "mode": mode,
        "mode_materno_infantil": MODE_MATERNO_INFANTIL,
        "mode_adulto": MODE_ADULTO,
        "active_tab": active_tab,
        "tab_available": TAB_AVAILABLE,
        "tab_transfers": TAB_TRANSFERS,
        "selected_situation": selected_situation,
        "selected_unit": selected_unit,
        "overdue_only": overdue_only,
        "available_result": available_result,
        "transfers_result": transfers_result,
        "status_choices": STATUS_FILTER_CHOICES,
        "status_filter_all": STATUS_FILTER_ALL,
        "can_write": can_write,
        "current_path": request.get_full_path(),
    }
    return render(request, "bed_management/index.html", context)


@login_required
@_private_no_store
@require_POST
def transfer_request_attend(request: HttpRequest, request_id: int) -> HttpResponse:
    """Mark a pending transfer request as Atendida with destination-bed observation."""
    return _execute_status_transition(
        request,
        request_id=request_id,
        target_status=TransferRequestStatus.ATTENDED,
        success_message="Solicitação marcada como Atendida.",
    )


@login_required
@_private_no_store
@require_POST
def transfer_request_cancel(request: HttpRequest, request_id: int) -> HttpResponse:
    """Mark a pending transfer request as Cancelada with cancellation reason."""
    return _execute_status_transition(
        request,
        request_id=request_id,
        target_status=TransferRequestStatus.CANCELLED,
        success_message="Solicitação marcada como Cancelada.",
    )


@login_required
@_private_no_store
@require_POST
def transfer_request_observation(
    request: HttpRequest, request_id: int
) -> HttpResponse:
    """Update the observation on a transfer request and append an audit revision."""
    try:
        policy.require_can_write(request.user)
    except PermissionDenied:
        return HttpResponseForbidden(policy.WRITE_DENIED_MESSAGE)

    parsed = _parse_observation_and_next(request)
    if isinstance(parsed, HttpResponse):
        return parsed
    has_observation, observation, next_url = parsed
    actor = request.user if request.user.is_authenticated else None

    with transaction.atomic():
        transfer_req = get_object_or_404(
            TransferRequest.objects.select_for_update(), pk=request_id
        )
        new_observation = (
            observation if has_observation else transfer_req.observation
        )
        transfer_req.observation = new_observation
        transfer_req.updated_by = actor  # type: ignore[assignment]
        transfer_req.save(update_fields=["observation", "updated_by", "updated_at"])
        TransferRequestRevision.objects.create(
            transfer_request=transfer_req,
            action=TransferRequestRevisionAction.OBSERVATION_UPDATED,
            previous_status=transfer_req.local_status,
            new_status=transfer_req.local_status,
            observation=new_observation,
            actor=actor,  # type: ignore[arg-type]
        )

    return _mutation_response(
        request, next_url=next_url, message="Observação atualizada com sucesso."
    )


@login_required
@_private_no_store
@require_POST
def transfer_request_reopen(request: HttpRequest, request_id: int) -> HttpResponse:
    """Reopen a non-pending transfer request back to Pendente."""
    try:
        policy.require_can_write(request.user)
    except PermissionDenied:
        return HttpResponseForbidden(policy.WRITE_DENIED_MESSAGE)

    parsed = _parse_observation_and_next(request)
    if isinstance(parsed, HttpResponse):
        return parsed
    has_observation, observation, next_url = parsed
    actor = request.user if request.user.is_authenticated else None

    with transaction.atomic():
        transfer_req = get_object_or_404(
            TransferRequest.objects.select_for_update(), pk=request_id
        )
        if transfer_req.local_status == TransferRequestStatus.PENDING:
            return HttpResponse("Solicitação já está pendente.", status=400)
        prev_status = transfer_req.local_status
        new_observation = (
            observation if has_observation else transfer_req.observation
        )
        transfer_req.local_status = TransferRequestStatus.PENDING
        transfer_req.observation = new_observation
        transfer_req.missing_since_at = None
        transfer_req.updated_by = actor  # type: ignore[assignment]
        transfer_req.save(
            update_fields=[
                "local_status",
                "observation",
                "missing_since_at",
                "updated_by",
                "updated_at",
            ]
        )
        TransferRequestRevision.objects.create(
            transfer_request=transfer_req,
            action=TransferRequestRevisionAction.REOPENED,
            previous_status=prev_status,
            new_status=TransferRequestStatus.PENDING,
            observation=new_observation,
            actor=actor,  # type: ignore[arg-type]
        )

    return _mutation_response(
        request, next_url=next_url, message="Solicitação reaberta para Pendente."
    )


@login_required
@_private_no_store
@require_GET
def transfer_request_history(request: HttpRequest, request_id: int) -> HttpResponse:
    """Return chronological immutable revision history (HTMX fragment or full page)."""
    transfer_req = get_object_or_404(TransferRequest, pk=request_id)
    revisions = _format_revisions(
        list(transfer_req.revisions.select_related("actor").order_by("created_at", "pk"))
    )
    raw_mode = request.GET.get("mode", "")
    active_mode = (
        raw_mode
        if raw_mode in (MODE_MATERNO_INFANTIL, MODE_ADULTO)
        else ""
    )
    context = {
        "transfer_request": transfer_req,
        "revisions": revisions,
        "mode": active_mode,
        "page_title": f"Histórico da Solicitação #{transfer_req.pk}",
        "active_menu": "gestao_leitos",
    }
    if _is_htmx(request):
        return render(request, "bed_management/_transfer_history.html", context)
    return render(request, "bed_management/transfer_history.html", context)
