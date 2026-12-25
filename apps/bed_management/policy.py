"""Write policy for Gestão de Leitos transfer-request mutations.

Mutations require effective membership in the ``Gestão de Leitos`` Django
group. Staff and superuser flags never substitute for group membership.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.exceptions import PermissionDenied

from apps.bed_management.models import GROUP_NAME

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser, AnonymousUser

WRITE_DENIED_MESSAGE = (
    "A alteração de solicitações exige associação ao grupo Gestão de Leitos."
)


def can_write_bed_management(user: AbstractUser | AnonymousUser) -> bool:
    """Return True only for authenticated effective members of Gestão de Leitos."""
    if not getattr(user, "is_authenticated", False):
        return False
    return user.groups.filter(name=GROUP_NAME).exists()  # type: ignore[union-attr]


def require_can_write(user: AbstractUser | AnonymousUser) -> None:
    """Raise PermissionDenied unless the user belongs to Gestão de Leitos."""
    if not can_write_bed_management(user):
        raise PermissionDenied(WRITE_DENIED_MESSAGE)
