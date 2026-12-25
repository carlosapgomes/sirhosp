"""Unit tests for Materno-Infantil vs. Adulto sector partitioning (Slice 001 R2)."""

from __future__ import annotations

import pytest

from apps.bed_management.sectors import (
    MATERNO_INFANTIL_SOURCE_CODES,
    MATERNO_INFANTIL_STABLE_KEYS,
    MODE_ADULTO,
    MODE_MATERNO_INFANTIL,
    classify_sector_mode,
    normalize_mode,
)


@pytest.mark.parametrize(
    "stable_key",
    [
        "CO",
        "EM-PED-AMAR",
        "EM-PED-LAR",
        "EM-PED-VERM",
        "EM-PED-OBS",
        "UNRATED-MED-PED",
        "UTI-PED",
        "UTI-NEO",
        "UCINCA",
        "UCINCO",
        "OBST-3A-ADULTO",
        "OBST-3A-INFANTIL",
        "OBST-3B",
        "ENF-4C",
    ],
)
def test_materno_infantil_stable_keys(stable_key: str) -> None:
    assert classify_sector_mode(stable_key=stable_key) == MODE_MATERNO_INFANTIL
    assert stable_key in MATERNO_INFANTIL_STABLE_KEYS


@pytest.mark.parametrize(
    "source_code",
    [
        "20",
        "1110",
        "1112",
        "1114",
        "1116",
        "738",
        "1004",
        "732",
        "747",
        "1002",
        "631",
        "636",
        "655",
        "635",
        "654",
        "653",
        "659",
    ],
)
def test_materno_infantil_source_codes_including_co_and_3a(source_code: str) -> None:
    assert classify_sector_mode(source_code=source_code) == MODE_MATERNO_INFANTIL
    assert source_code in MATERNO_INFANTIL_SOURCE_CODES


@pytest.mark.parametrize(
    ("stable_key", "source_code"),
    [
        ("CHD", "728"),
        ("GASTRO", "2702"),
        ("UAVC", "637"),
        ("UTI-CARDIO", "628"),
        ("UTI-CIR", "630"),
        ("UTI-G1", "633"),
        ("UTI-G2", "634"),
        ("UTI-NEURO", "629"),
        ("UTI-ONCO", "1926"),
        ("INT-B", "720"),
        ("INT-C", "721"),
        ("ENF-1A", "640"),
        ("ENF-1B", "642"),
        ("ENF-1C", "644"),
        ("ENF-2A-HEMA", "643"),
        ("ENF-2A-ISO", "2155"),
        ("ENF-2B-CARD", "2156"),
        ("ENF-2B-NEURO", "651"),
        ("ENF-2C-CLIN", "652"),
        ("ENF-2C-ENDO", "2158"),
        ("ENF-4A", "656"),
        ("ENF-4B", "658"),
        ("EM-ADULTO-AMAR", "731"),
        ("EM-ADULTO-LAR", "745"),
        ("EM-ADULTO-VERM", "729"),
        ("EM-ADULTO-PROC", "751"),
        ("EM-ADULTO-OBS", "954"),
        ("UNRATED-CRPA-HGRS", "733"),
        ("UNRATED-CRPA-HOMEM", "1522"),
    ],
)
def test_adulto_sectors_are_classified_as_adulto(
    stable_key: str, source_code: str
) -> None:
    assert classify_sector_mode(stable_key=stable_key) == MODE_ADULTO
    assert classify_sector_mode(source_code=source_code) == MODE_ADULTO


def test_unmapped_or_blank_codes_default_to_adulto() -> None:
    assert classify_sector_mode(stable_key=None, source_code="99999") == MODE_ADULTO
    assert classify_sector_mode(stable_key="", source_code="") == MODE_ADULTO
    assert classify_sector_mode() == MODE_ADULTO


def test_catalog_mapping_resolves_3a_code_654_to_materno_infantil() -> None:
    code_to_keys = {
        "654": ("OBST-3A-ADULTO", "OBST-3A-INFANTIL"),
        "640": ("ENF-1A",),
        "20": ("CO",),
    }
    assert (
        classify_sector_mode(
            source_code="654", code_to_stable_keys=code_to_keys
        )
        == MODE_MATERNO_INFANTIL
    )
    assert (
        classify_sector_mode(
            source_code="20", code_to_stable_keys=code_to_keys
        )
        == MODE_MATERNO_INFANTIL
    )
    assert (
        classify_sector_mode(
            source_code="640", code_to_stable_keys=code_to_keys
        )
        == MODE_ADULTO
    )
    assert (
        classify_sector_mode(
            source_code="8888", code_to_stable_keys=code_to_keys
        )
        == MODE_ADULTO
    )


def test_normalize_mode() -> None:
    assert normalize_mode(None) == MODE_MATERNO_INFANTIL
    assert normalize_mode("") == MODE_MATERNO_INFANTIL
    assert normalize_mode("materno_infantil") == MODE_MATERNO_INFANTIL
    assert normalize_mode("Materno-Infantil") == MODE_MATERNO_INFANTIL
    assert normalize_mode("adulto") == MODE_ADULTO
    assert normalize_mode("ADULTO") == MODE_ADULTO
    assert normalize_mode("invalid") == MODE_MATERNO_INFANTIL
