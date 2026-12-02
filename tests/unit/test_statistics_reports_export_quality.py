"""Unit tests for the DSBS-S3 export quality header.

Each XLSX of the sector ZIP carries, after Data/Revisão, the quality line:
every quality code of the revision, with the substitution gap (one decimal)
read from the dedicated ``boundary_substitutions_json`` field, or an explicit
marker when the day carries no degradation. The header never counts as a
data row (R3).
"""

from __future__ import annotations

import zipfile
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from typing import cast

from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from apps.statistics_reports.export import build_sector_zip
from apps.statistics_reports.models import DailyStatisticsReport
from apps.statistics_reports.presentation import (
    DailyReportProjection,
    ReportGroup,
)

DAY = date(2026, 11, 29)


def _report(
    *,
    quality_warnings_json: list[str],
    boundary_substitutions_json: list[dict[str, object]],
) -> DailyStatisticsReport:
    return cast(
        DailyStatisticsReport,
        SimpleNamespace(
            local_date=DAY,
            revision=1,
            quality_warnings_json=quality_warnings_json,
            boundary_substitutions_json=boundary_substitutions_json,
        ),
    )


def _group(key: str, title: str) -> ReportGroup:
    return ReportGroup(
        key=key,
        stable_key=key,
        title=title,
        is_unknown_section=False,
        header_badges=(),
    )


def _sheets(
    projection: DailyReportProjection,
) -> list[tuple[str, Worksheet]]:
    """Every worksheet of the ZIP, reopened from the archive bytes."""
    archive = build_sector_zip(projection)
    with zipfile.ZipFile(BytesIO(archive.content)) as zip_file:
        sheets = []
        for name in zip_file.namelist():
            workbook = load_workbook(BytesIO(zip_file.read(name)))
            sheets.append((name, workbook[workbook.sheetnames[0]]))
    return sheets


def test_substitution_codes_carry_gap_from_dedicated_field() -> None:
    projection = DailyReportProjection(
        report=_report(
            quality_warnings_json=[
                "boundary_opening_substituted",
                "boundary_closing_substituted",
                "missing_accepted_anchor_census",
            ],
            boundary_substitutions_json=[
                {"boundary": "opening", "run_id": 11, "gap_hours": 2.0},
                {"boundary": "closing", "run_id": 22, "gap_hours": 5.3},
            ],
        ),
        groups=(_group("geral", "Gerais"), _group("uti", "UTI")),
    )
    sheets = _sheets(projection)
    assert len(sheets) == 2
    for _, worksheet in sheets:
        assert worksheet.cell(row=3, column=1).value == (
            "Qualidade do período: boundary_opening_substituted (gap 2.0h), "
            "boundary_closing_substituted (gap 5.3h), "
            "missing_accepted_anchor_census"
        )


def test_day_without_codes_shows_explicit_no_degradation_marker() -> None:
    projection = DailyReportProjection(
        report=_report(
            quality_warnings_json=[],
            boundary_substitutions_json=[],
        ),
        groups=(_group("geral", "Gerais"),),
    )
    for _, worksheet in _sheets(projection):
        assert worksheet.cell(row=3, column=1).value == (
            "Qualidade do período: sem degradação registrada"
        )


def test_quality_header_does_not_count_as_data_row() -> None:
    projection = DailyReportProjection(
        report=_report(
            quality_warnings_json=["boundary_closing_substituted"],
            boundary_substitutions_json=[
                {"boundary": "closing", "run_id": 22, "gap_hours": 5.3},
            ],
        ),
        groups=(_group("geral", "Gerais"), _group("uti", "UTI")),
    )
    archive = build_sector_zip(projection)
    assert archive.row_count == 0
    assert archive.file_count == 2
