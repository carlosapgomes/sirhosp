"""URL routes for Gestão de Leitos."""

from __future__ import annotations

from django.urls import path

from apps.bed_management import views

app_name = "bed_management"

urlpatterns = [
    path("gestao-leitos/", views.bed_management_index, name="index"),
]
