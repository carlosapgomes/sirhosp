"""Views for Gestão de Leitos portal (Slice 001)."""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from apps.bed_management.available_beds import list_available_beds
from apps.bed_management.sectors import (
    MODE_ADULTO,
    MODE_MATERNO_INFANTIL,
    normalize_mode,
)

TAB_AVAILABLE = "disponiveis"
TAB_TRANSFERS = "solicitacoes"


def _normalize_tab(raw: str | None) -> str:
    if (raw or "").strip().lower() == TAB_TRANSFERS:
        return TAB_TRANSFERS
    return TAB_AVAILABLE


@login_required
def bed_management_index(request: HttpRequest) -> HttpResponse:
    """Render Gestão de Leitos with Materno-Infantil/Adulto toggle and tabs."""
    mode = normalize_mode(request.GET.get("mode"))
    active_tab = _normalize_tab(request.GET.get("tab"))
    selected_situation = (request.GET.get("situacao") or "").strip()
    selected_unit = (request.GET.get("unidade") or "").strip()

    available_result = None
    if active_tab == TAB_AVAILABLE:
        available_result = list_available_beds(
            mode=mode,
            situation=selected_situation or None,
            unit=selected_unit or None,
        )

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
        "available_result": available_result,
    }
    return render(request, "bed_management/index.html", context)
