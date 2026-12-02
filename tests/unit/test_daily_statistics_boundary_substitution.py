"""DSBS-S2 unit evidence: substitution cap setting and deploy wiring.

- R1: ``STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS`` is an integer in
  ``0..11`` (default 6); ``0`` disables substitution and every invalid
  value (negative, non-integer, non-numeric, >= 12) is refused fail-closed
  at materialization with an explicit error, never silently defaulted.
- R5: the setting is propagated through ``config/settings.py``,
  ``compose.hospital.yml`` (shared ``x-app-environment``), the systemd
  fallback unit (``Environment=...=6`` before ``EnvironmentFile`` and a
  by-reference ``-e`` repass) and ``.env.example``.

The setting reaches Django as the raw environment string, so importing the
settings never fails on a misconfigured value: validation and refusal happen
only at materialization time (P1-1). The Compose interpolation likewise
applies its default only when the variable is absent, never when it is
defined empty (P1-2).

Only synthetic values; no real extraction data and no production access.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from django.test import override_settings

from apps.statistics_reports.materialization import (
    InvalidBoundarySubstitutionCapError,
    validate_boundary_substitution_cap,
)

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_HOSPITAL = ROOT / "compose.hospital.yml"
ENV_EXAMPLE = ROOT / ".env.example"
SETTINGS_SOURCE = ROOT / "config" / "settings.py"
SERVICE = ROOT / "deploy" / "systemd" / "sirhosp-daily-statistics.service"

CAP_VAR = "STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS"


# ---------------------------------------------------------------------------
# R1 - cap validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("configured", [0, 1, 6, 11])
def test_valid_cap_values_are_accepted(configured: int) -> None:
    with override_settings(**{CAP_VAR: configured}):
        assert validate_boundary_substitution_cap() == configured


@pytest.mark.parametrize("configured", ["0", "6", "11", " 6 "])
def test_valid_raw_string_cap_values_are_accepted(configured: str) -> None:
    """The environment reaches Django as a raw string; it is parsed here."""
    with override_settings(**{CAP_VAR: configured}):
        assert validate_boundary_substitution_cap() == int(configured.strip())


@pytest.mark.parametrize(
    "configured",
    [-1, -6, 12, 18, "12", "-1", "abc", "", "6.5", 6.5, 0.0, True, False, None],
)
def test_invalid_cap_values_are_refused_fail_closed(configured) -> None:
    with override_settings(**{CAP_VAR: configured}):
        with pytest.raises(
            InvalidBoundarySubstitutionCapError, match=CAP_VAR
        ):
            validate_boundary_substitution_cap()


# ---------------------------------------------------------------------------
# P1-1 - real environment path: invalid raw values never break settings import
# ---------------------------------------------------------------------------


def _import_settings_raw_env(value: str | None) -> subprocess.CompletedProcess:
    """Import ``config.settings`` in a fresh interpreter with a raw env value."""
    env = {k: v for k, v in os.environ.items() if k != CAP_VAR}
    if value is not None:
        env[CAP_VAR] = value
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import config.settings as s; "
            f"print(repr(s.{CAP_VAR}))",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("value", ["abc", "6.5", "", "12", "-1"])
def test_settings_import_tolerates_invalid_raw_cap_values(value: str) -> None:
    """A misconfigured cap must not prevent Django from starting at all."""
    result = _import_settings_raw_env(value)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr(value)


def test_settings_import_defaults_the_raw_cap_to_six_when_absent() -> None:
    result = _import_settings_raw_env(None)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("6")


def test_default_cap_is_six_hours() -> None:
    source = SETTINGS_SOURCE.read_text(encoding="utf-8")

    assert f'os.getenv(\n    "{CAP_VAR}", "6"\n)' in source


# ---------------------------------------------------------------------------
# R5 - deploy wiring
# ---------------------------------------------------------------------------


def test_hospital_compose_shared_environment_exposes_the_cap() -> None:
    text = COMPOSE_HOSPITAL.read_text(encoding="utf-8")
    shared = text.split("x-app-environment: &app-environment", 1)[1].split(
        "x-app-service:", 1
    )[0]

    # Default only when the variable is ABSENT: a defined-but-empty value
    # must flow through untouched so materialization refuses it fail-closed
    # instead of silently publishing with cap 6 (P1-2).
    assert f'{CAP_VAR}: "${{{CAP_VAR}-6}}"' in shared
    assert f"{CAP_VAR}:-6" not in shared


def _interpolate_cap(value: str | None) -> str:
    """Resolve the Compose interpolation of the cap under bash semantics."""
    env = {k: v for k, v in os.environ.items() if k != CAP_VAR}
    if value is not None:
        env[CAP_VAR] = value
    result = subprocess.run(
        ["bash", "-c", f'printf "%s" "${{{CAP_VAR}-6}}"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_compose_interpolation_defaults_to_six_only_when_absent() -> None:
    assert _interpolate_cap(None) == "6"
    assert _interpolate_cap("3") == "3"


def test_compose_interpolation_preserves_a_defined_empty_value() -> None:
    assert _interpolate_cap("") == ""


def test_systemd_unit_defaults_the_cap_before_the_environment_file() -> None:
    text = SERVICE.read_text(encoding="utf-8")
    default_index = text.index(f"Environment={CAP_VAR}=6")
    env_file_index = text.index("EnvironmentFile=-/srv/apps/prisma/.env")

    assert default_index < env_file_index


def test_systemd_unit_forwards_the_cap_by_reference() -> None:
    text = SERVICE.read_text(encoding="utf-8")
    exec_start = next(
        line for line in text.splitlines() if line.startswith("ExecStart=")
    )

    assert f"-e {CAP_VAR}" in exec_start
    assert f"-e {CAP_VAR}=" not in exec_start


def test_env_example_documents_the_cap() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")

    assert f"{CAP_VAR}=" in text


def test_settings_source_declares_the_cap_name() -> None:
    source = SETTINGS_SOURCE.read_text(encoding="utf-8")

    assert re.search(rf"^{CAP_VAR}\b", source, re.MULTILINE)
