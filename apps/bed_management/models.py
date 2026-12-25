"""Persistence models for Gestão de Leitos (Bed Management)."""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

GROUP_NAME = "Gestão de Leitos"
"""Django group whose effective membership authorizes transfer-request mutations."""


class TransferRequestStatus(models.TextChoices):
    """Local lifecycle status for an extracted internal transfer request."""

    PENDING = "pending", "Pendente"
    ATTENDED = "attended", "Atendida"
    CANCELLED = "cancelled", "Cancelada"
    CLOSED_IN_SOURCE = "closed_in_source", "Encerrada no sistema de origem"


class TransferRequestRevisionAction(models.TextChoices):
    """Append-only audit actions recorded on TransferRequestRevision."""

    CREATED = "created", "Criada"
    REFRESHED_CLOSED_IN_SOURCE = (
        "refreshed_closed_in_source",
        "Encerrada na origem",
    )
    STATUS_CHANGED = "status_changed", "Status alterado"
    OBSERVATION_UPDATED = "observation_updated", "Observação atualizada"
    REOPENED = "reopened", "Reaberta"


class SpecialtyWardMapping(models.Model):
    """Maps (specialty_code, accommodation) to an official destination ward group."""

    specialty_code = models.CharField(
        max_length=32,
        db_index=True,
        help_text="Código da especialidade no sistema fonte (ex.: NEU, PED).",
    )
    accommodation = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Acomodação normalizada em caixa alta (vazio = qualquer acomodação).",
    )
    target_group_key = models.CharField(
        max_length=100,
        help_text="stable_key do grupo oficial no catálogo de capacidade (ex.: ENF-4B).",
    )
    priority = models.PositiveSmallIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["specialty_code", "accommodation", "priority", "target_group_key"]
        verbose_name = "Mapeamento Especialidade → Setor"
        verbose_name_plural = "Mapeamentos Especialidade → Setor"
        constraints = [
            models.UniqueConstraint(
                fields=["specialty_code", "accommodation", "target_group_key"],
                name="uq_specialty_ward_mapping_spec_accom_group",
            ),
        ]

    def __str__(self) -> str:
        accom = self.accommodation or "*"
        return f"{self.specialty_code} [{accom}] → {self.target_group_key}"

    def clean(self) -> None:
        super().clean()
        self.specialty_code = " ".join((self.specialty_code or "").split()).upper()
        self.accommodation = " ".join((self.accommodation or "").split()).upper()
        self.target_group_key = " ".join((self.target_group_key or "").split()).upper()

    def save(self, *args, **kwargs) -> None:
        self.clean()
        super().save(*args, **kwargs)


class TransferRequest(models.Model):
    """Mirrored internal transfer request with local audited management state."""

    natural_key = models.CharField(max_length=64, unique=True)
    source_status = models.CharField(max_length=64)
    requested_at = models.DateTimeField()
    accommodation = models.CharField(max_length=64, blank=True, default="")
    has_infection = models.BooleanField(default=False)
    specialty_code = models.CharField(max_length=32)
    professor = models.CharField(max_length=255, blank=True, default="")
    origin_unit_name = models.CharField(max_length=255, blank=True, default="")
    origin_group_key = models.CharField(max_length=100, blank=True, default="")
    current_bed = models.CharField(max_length=64, blank=True, default="")
    granted_bed = models.CharField(max_length=64, blank=True, default="")
    patient_record = models.CharField(max_length=64)
    patient_name = models.CharField(max_length=255)
    patient_sex = models.CharField(max_length=16, blank=True, default="")

    local_status = models.CharField(
        max_length=32,
        choices=TransferRequestStatus.choices,
        default=TransferRequestStatus.PENDING,
    )
    observation = models.TextField(blank=True, default="")
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    missing_since_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_transfer_requests",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-requested_at", "-pk"]
        verbose_name = "Solicitação de Transferência"
        verbose_name_plural = "Solicitações de Transferência"
        indexes = [
            models.Index(
                fields=["local_status", "requested_at"],
                name="idx_tr_req_status_requested",
            ),
            models.Index(
                fields=["specialty_code"],
                name="idx_tr_req_specialty_code",
            ),
            models.Index(
                fields=["patient_record"],
                name="idx_tr_req_patient_record",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(local_status__in=TransferRequestStatus.values),
                name="ck_transfer_request_local_status",
            ),
        ]

    def __str__(self) -> str:
        return f"Solicitação #{self.pk} [{self.specialty_code}] ({self.local_status})"


class TransferRequestRevision(models.Model):
    """Append-only audit trail for TransferRequest lifecycle transitions."""

    transfer_request = models.ForeignKey(
        TransferRequest,
        on_delete=models.CASCADE,
        related_name="revisions",
    )
    action = models.CharField(
        max_length=40,
        choices=TransferRequestRevisionAction.choices,
    )
    previous_status = models.CharField(max_length=32, blank=True, default="")
    new_status = models.CharField(max_length=32)
    observation = models.TextField(blank=True, default="")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transfer_request_revisions",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = "Revisão de Solicitação de Transferência"
        verbose_name_plural = "Revisões de Solicitações de Transferência"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action__in=TransferRequestRevisionAction.values),
                name="ck_transfer_request_revision_action",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Revisão #{self.pk} ({self.action}: "
            f"{self.previous_status} -> {self.new_status})"
        )

    def save(self, *args, **kwargs) -> None:
        if self.pk is not None:
            raise ValidationError("Revisões de transferência são somente leitura.")
        super().save(*args, **kwargs)
