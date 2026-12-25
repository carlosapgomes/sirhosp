"""Forms for Gestão de Leitos transfer-request filters and mutations."""

from __future__ import annotations

from django import forms

from apps.bed_management.models import TransferRequestStatus

STATUS_FILTER_ALL = "all"

STATUS_FILTER_CHOICES: tuple[tuple[str, str], ...] = (
    (TransferRequestStatus.PENDING, "Pendentes"),
    (STATUS_FILTER_ALL, "Todas (Histórico)"),
    (TransferRequestStatus.ATTENDED, "Atendidas"),
    (TransferRequestStatus.CANCELLED, "Canceladas"),
    (TransferRequestStatus.CLOSED_IN_SOURCE, "Encerradas no sistema de origem"),
)

DATE_INPUT_FORMATS = ["%Y-%m-%d", "%d/%m/%Y"]


class TransferRequestFilterForm(forms.Form):
    """Query filter form for the Solicitações de Transferência Interna tab."""

    status = forms.ChoiceField(
        choices=STATUS_FILTER_CHOICES,
        required=False,
    )
    data_inicio = forms.DateField(
        required=False,
        input_formats=DATE_INPUT_FORMATS,
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"type": "date", "class": "form-control form-control-sm"},
        ),
    )
    data_fim = forms.DateField(
        required=False,
        input_formats=DATE_INPUT_FORMATS,
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"type": "date", "class": "form-control form-control-sm"},
        ),
    )
    unidade = forms.CharField(required=False)
    especialidade = forms.CharField(required=False)
    q = forms.CharField(required=False)


class TransferObservationForm(forms.Form):
    """Observation and return-URL payload for transfer-request mutations."""

    observation = forms.CharField(
        required=False,
        strip=True,
        widget=forms.TextInput(attrs={"class": "form-control form-control-sm"}),
    )
    next = forms.CharField(required=False, widget=forms.HiddenInput())
