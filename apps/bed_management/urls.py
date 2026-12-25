"""URL routes for Gestão de Leitos."""

from __future__ import annotations

from django.urls import path

from apps.bed_management import views

app_name = "bed_management"

urlpatterns = [
    path("gestao-leitos/", views.bed_management_index, name="index"),
    path(
        "gestao-leitos/solicitacoes/<int:request_id>/atender/",
        views.transfer_request_attend,
        name="transfer_attend",
    ),
    path(
        "gestao-leitos/solicitacoes/<int:request_id>/cancelar/",
        views.transfer_request_cancel,
        name="transfer_cancel",
    ),
    path(
        "gestao-leitos/solicitacoes/<int:request_id>/observacao/",
        views.transfer_request_observation,
        name="transfer_observation",
    ),
    path(
        "gestao-leitos/solicitacoes/<int:request_id>/reabrir/",
        views.transfer_request_reopen,
        name="transfer_reopen",
    ),
    path(
        "gestao-leitos/solicitacoes/<int:request_id>/historico/",
        views.transfer_request_history,
        name="transfer_history",
    ),
]
