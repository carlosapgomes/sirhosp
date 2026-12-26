"""Unit tests for Gestão de Leitos RESERVA INTERNA suggestions and room gender (S4)."""

from __future__ import annotations

import pytest

from apps.bed_management.suggestions import (
    GENDER_COMPATIBLE,
    GENDER_NEUTRAL,
    ReservaInternaBed,
    WardMappingLookup,
    evaluate_room_gender_compatibility,
    extract_room_key,
    suggest_beds_for_request,
)


@pytest.mark.parametrize(
    ("bed_code", "expected"),
    [
        ("101AA", "101A"),
        ("101AB", "101A"),
        ("CV01A", "CV01"),
        ("CV01B", "CV01"),
        ("UG01A", "UG01"),
        ("UG01B", "UG01"),
        ("101A", "101"),
        ("101B", "101"),
        ("101-A", "101"),
        ("101/B", "101"),
        ("101 A", "101"),
        ("  cv01a  ", "CV01"),
        ("2B-01A", "2B-01"),
    ],
)
def test_extract_room_key_groups_shared_room_beds(
    bed_code: str, expected: str
) -> None:
    assert extract_room_key(bed_code) == expected


@pytest.mark.parametrize(
    "bed_code",
    [
        None,
        "",
        "   ",
        "4B-02",
        "3A01",
        "L10",
        "01",
        "BOX A",
        "EXTRA",
        "101ISO",
        "101-AB",
    ],
)
def test_extract_room_key_is_conservative_for_ambiguous_codes(
    bed_code: str | None,
) -> None:
    assert extract_room_key(bed_code) is None


def test_evaluate_room_gender_compatibility_cases() -> None:
    # Uniform opposite sex -> excluded
    eligible, status, _ = evaluate_room_gender_compatibility(
        request_sex="F",
        room_occupant_genders=["M"],
    )
    assert eligible is False
    assert status == "incompatible"

    eligible, status, _ = evaluate_room_gender_compatibility(
        request_sex="M",
        room_occupant_genders=["Feminino", ""],
    )
    assert eligible is False

    # Same sex -> compatible
    eligible, status, label = evaluate_room_gender_compatibility(
        request_sex="F",
        room_occupant_genders=["F", "Feminino"],
    )
    assert eligible is True
    assert status == GENDER_COMPATIBLE
    assert "feminino" in label.lower()

    eligible, status, label = evaluate_room_gender_compatibility(
        request_sex="M",
        room_occupant_genders=["Masculino", ""],
    )
    assert eligible is True
    assert status == GENDER_COMPATIBLE
    assert "masculino" in label.lower()

    # Empty, unidentified, mixed, or request without sex -> neutral
    for req_sex, occs in [
        ("F", []),
        ("F", ["", "Outro"]),
        ("F", ["M", "F"]),
        ("", ["M"]),
    ]:
        eligible, status, label = evaluate_room_gender_compatibility(
            request_sex=req_sex,
            room_occupant_genders=occs,
        )
        assert eligible is True
        assert status == GENDER_NEUTRAL
        assert "não determinado" in label.lower() or "livre" in label.lower()


def test_ward_mapping_lookup_exact_overrides_wildcard_and_preserves_order() -> None:
    lookup = WardMappingLookup(
        exact_map={("NEU", "UTI"): ["UTI-NEURO", "UTI-G1"]},
        wildcard_map={"NEU": ["ENF-4B", "ENF-2B-NEURO"]},
    )
    assert lookup.resolve_targets("neu", "uti") == ["UTI-NEURO", "UTI-G1"]
    assert lookup.resolve_targets("NEU", "ENFERMARIA") == ["ENF-4B", "ENF-2B-NEURO"]
    assert lookup.resolve_targets("NEU", "") == ["ENF-4B", "ENF-2B-NEURO"]
    assert lookup.resolve_targets("CAR", "ENFERMARIA") == []


def test_suggest_beds_for_request_filters_sorts_and_handles_unmapped() -> None:
    lookup = WardMappingLookup(
        exact_map={},
        wildcard_map={"NEU": ["ENF-4B", "ENF-2B-NEURO"]},
    )
    beds = [
        ReservaInternaBed(
            unit_key="658",
            unit_label="Enfermaria 4B",
            source_code="658",
            bed="4B02B",
            stable_keys=("ENF-4B",),
            room_key="4B02",
            sector_norm="658",
            room_occupant_genders=("M",),
        ),
        ReservaInternaBed(
            unit_key="658",
            unit_label="Enfermaria 4B",
            source_code="658",
            bed="4B01B",
            stable_keys=("ENF-4B",),
            room_key="4B01",
            sector_norm="658",
            room_occupant_genders=("F",),
        ),
        ReservaInternaBed(
            unit_key="658",
            unit_label="Enfermaria 4B",
            source_code="658",
            bed="4B-10",
            stable_keys=("ENF-4B",),
            room_key=None,
            sector_norm="658",
            room_occupant_genders=(),
        ),
        ReservaInternaBed(
            unit_key="651",
            unit_label="Enfermaria 2B Neuro",
            source_code="651",
            bed="2B01A",
            stable_keys=("ENF-2B-NEURO",),
            room_key="2B01",
            sector_norm="651",
            room_occupant_genders=(),
        ),
        ReservaInternaBed(
            unit_key="640",
            unit_label="Enfermaria 1A",
            source_code="640",
            bed="1A01A",
            stable_keys=("ENF-1A",),
            room_key="1A01",
            sector_norm="640",
            room_occupant_genders=("F",),
        ),
    ]

    unmapped = suggest_beds_for_request(
        specialty_code="XYZ",
        accommodation="ENFERMARIA",
        patient_sex="F",
        mapping_lookup=lookup,
        reserva_beds=beds,
        census_available=True,
    )
    assert unmapped.has_mapping is False
    assert unmapped.candidates == []

    mapped = suggest_beds_for_request(
        specialty_code="NEU",
        accommodation="ENFERMARIA",
        patient_sex="F",
        mapping_lookup=lookup,
        reserva_beds=beds,
        census_available=True,
    )
    assert mapped.has_mapping is True
    assert mapped.target_group_keys == ("ENF-4B", "ENF-2B-NEURO")
    # 4B02B excluded (uniform M opposite to F), 1A01A excluded (unmapped ward)
    # Remaining: 4B01B (compatible, prio 0), 4B-10 (neutral, prio 0), 2B01A (neutral, prio 1)
    assert [c.bed for c in mapped.candidates] == ["4B01B", "4B-10", "2B01A"]
    assert mapped.candidates[0].compatibility_status == GENDER_COMPATIBLE
    assert mapped.candidates[0].is_gender_confirmed is True
    assert mapped.candidates[1].compatibility_status == GENDER_NEUTRAL
    assert mapped.candidates[1].is_gender_confirmed is False
