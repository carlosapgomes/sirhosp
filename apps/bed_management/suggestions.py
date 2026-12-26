"""Destination ward mapping and RESERVA INTERNA bed suggestion engine."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from apps.bed_management.available_beds import (
    _effective_operational_status,
    _load_catalog_lookup,
    _normalize_text,
    _representative_key,
    _resolve_latest_accepted_census,
)
from apps.bed_management.models import SpecialtyWardMapping
from apps.bed_management.transfer_parser import parse_sex
from apps.census.bed_ordering import natural_bed_key
from apps.census.models import CensusSnapshot
from apps.patients.models import Patient

RESERVA_INTERNA_LABEL = "RESERVA INTERNA"
GENDER_COMPATIBLE = "compatible"
GENDER_NEUTRAL = "neutral"

# Conservative room-code pattern: requires at least one digit in the room
# prefix and a single trailing bed-position letter (e.g. 101AA -> 101A,
# CV01A -> CV01, 101-A -> 101). Multi-letter word suffixes (101ISO) or
# trailing numbers (4B-02, L10) intentionally do not match.
_ROOM_KEY_RE = re.compile(r"^(.*[0-9](?:[-/\s]|[A-Z])?)([A-Z])$")


@dataclass(frozen=True)
class WardMappingLookup:
    """In-memory active SpecialtyWardMapping index ordered by priority."""

    exact_map: dict[tuple[str, str], list[str]]
    wildcard_map: dict[str, list[str]]

    def resolve_targets(self, specialty_code: str, accommodation: str) -> list[str]:
        """Return priority-ordered destination ``stable_key`` list."""
        spec = _normalize_text(specialty_code)
        accom = _normalize_text(accommodation)
        if not spec:
            return []
        if accom and (spec, accom) in self.exact_map:
            return list(self.exact_map[(spec, accom)])
        return list(self.wildcard_map.get(spec, ()))


@dataclass(frozen=True)
class ReservaInternaBed:
    """Unambiguous RESERVA INTERNA bed from the latest accepted census."""

    unit_key: str
    unit_label: str
    source_code: str
    bed: str
    stable_keys: tuple[str, ...]
    room_key: str | None
    sector_norm: str
    room_occupant_genders: tuple[str, ...]


@dataclass(frozen=True)
class BedSuggestion:
    """One candidate RESERVA INTERNA bed evaluated for a transfer request."""

    unit_key: str
    unit_label: str
    source_code: str
    bed: str
    room_key: str | None
    compatibility_status: str
    compatibility_label: str
    is_gender_confirmed: bool


@dataclass(frozen=True)
class TransferSuggestionResult:
    """Suggestion outcome for a single pending transfer request."""

    has_mapping: bool
    target_group_keys: tuple[str, ...]
    candidates: list[BedSuggestion]
    census_available: bool


def normalize_sex(value: str | None) -> str:
    """Normalize sex/gender value to ``'M'``, ``'F'``, or ``''``."""
    return parse_sex(value)


def extract_room_key(bed_code: str | None) -> str | None:
    """Extract a shared room identifier conservatively from a bed code.

    Returns ``None`` when the code cannot be safely grouped into a shared
    room (e.g. trailing numbers, no digits, or multi-letter word suffixes),
    causing the bed to fall back to the neutral room-gender state.
    """
    norm = _normalize_text(bed_code or "")
    if not norm:
        return None
    match = _ROOM_KEY_RE.fullmatch(norm)
    if match is None:
        return None
    room = match.group(1).rstrip("-/ ").strip()
    return room or None


def evaluate_room_gender_compatibility(
    *,
    request_sex: str,
    room_occupant_genders: Sequence[str],
) -> tuple[bool, str, str]:
    """Evaluate room-gender compatibility for a candidate bed.

    Excludes only rooms whose identified occupants are uniformly of the
    opposite sex. Empty, individual, mixed, or unidentified rooms remain
    eligible with an explicit neutral indicator.
    """
    req_sex = normalize_sex(request_sex)
    if not req_sex:
        return (
            True,
            GENDER_NEUTRAL,
            "Gênero do quarto não determinado / livre",
        )

    identified = {
        norm for norm in (normalize_sex(g) for g in room_occupant_genders) if norm
    }
    opposite_sex = "F" if req_sex == "M" else "M"
    if identified == {opposite_sex}:
        return (False, "incompatible", "")

    if identified == {req_sex}:
        sex_word = "masculino" if req_sex == "M" else "feminino"
        return (True, GENDER_COMPATIBLE, f"Compatível (quarto {sex_word})")

    return (
        True,
        GENDER_NEUTRAL,
        "Gênero do quarto não determinado / livre",
    )


def load_ward_mapping_lookup() -> WardMappingLookup:
    """Load all active SpecialtyWardMapping entries in one query."""
    exact_map: dict[tuple[str, str], list[str]] = defaultdict(list)
    wildcard_map: dict[str, list[str]] = defaultdict(list)

    rows = (
        SpecialtyWardMapping.objects.filter(is_active=True)
        .order_by("specialty_code", "accommodation", "priority", "target_group_key")
        .values_list("specialty_code", "accommodation", "target_group_key")
    )
    for spec_code, accommodation, target_group_key in rows:
        spec = _normalize_text(spec_code)
        accom = _normalize_text(accommodation)
        target = _normalize_text(target_group_key)
        if not spec or not target:
            continue
        bucket = exact_map[(spec, accom)] if accom else wildcard_map[spec]
        if target not in bucket:
            bucket.append(target)

    return WardMappingLookup(
        exact_map=dict(exact_map),
        wildcard_map=dict(wildcard_map),
    )


def load_census_reserva_interna_beds() -> tuple[bool, list[ReservaInternaBed]]:
    """Load unambiguous RESERVA INTERNA beds and room occupant genders in bulk."""
    resolved = _resolve_latest_accepted_census()
    if resolved is None:
        return False, []
    run, captured_at = resolved

    snapshots = list(
        CensusSnapshot.objects.filter(ingestion_run_id=run.pk)
        .only(
            "pk",
            "setor",
            "setor_codigo",
            "leito",
            "prontuario",
            "nome",
            "bed_status",
            "source_movement_at",
            "data_movimentacao",
        )
        .order_by("pk")
    )
    if not snapshots:
        return False, []

    code_to_stable_keys, code_to_unit_label = _load_catalog_lookup(
        run_id=run.pk,
        captured_at=captured_at,
    )

    op_rows: dict[tuple[str, str], list[tuple[str, CensusSnapshot]]] = defaultdict(list)
    has_occupied: set[tuple[str, str]] = set()
    room_occupant_records: dict[tuple[str, str], set[str]] = defaultdict(set)

    for snap in snapshots:
        bed_norm = _normalize_text(snap.leito)
        if not bed_norm:
            continue
        code_clean = snap.setor_codigo.strip()
        setor_clean = snap.setor.strip()
        source_norm = (
            _normalize_text(code_clean)
            if code_clean
            else _normalize_text(setor_clean)
        )
        key = (source_norm, bed_norm)
        effective_status = _effective_operational_status(snap)
        if effective_status is None:
            has_occupied.add(key)
            pront = snap.prontuario.strip()
            room_key = extract_room_key(snap.leito)
            if pront and room_key is not None:
                room_occupant_records[(source_norm, room_key)].add(pront)
        else:
            op_rows[key].append((effective_status, snap))

    draft_beds: list[tuple[str, str, str, str, tuple[str, ...], str | None, str]] = []
    relevant_prontuarios: set[str] = set()

    for key, entries in op_rows.items():
        if key in has_occupied:
            continue
        distinct_states = {status for status, _ in entries}
        if len(distinct_states) != 1:
            continue
        norm_labels = {
            _normalize_text(snap.nome) for _, snap in entries if snap.nome.strip()
        }
        if norm_labels != {RESERVA_INTERNA_LABEL}:
            continue

        rep = max((snap for _, snap in entries), key=_representative_key)
        code_clean = rep.setor_codigo.strip()
        setor_clean = rep.setor.strip()
        source_norm = key[0]
        stable_keys = tuple(
            dict.fromkeys(
                _normalize_text(k) for k in code_to_stable_keys.get(code_clean, ()) if k
            )
        )
        unit_key = code_clean or f"sector:{_normalize_text(setor_clean)}"
        unit_label = (
            code_to_unit_label.get(code_clean)
            or setor_clean
            or code_clean
            or "Unidade não informada"
        )
        room_key = extract_room_key(rep.leito)
        if room_key is not None:
            relevant_prontuarios.update(
                room_occupant_records.get((source_norm, room_key), ())
            )

        draft_beds.append(
            (
                unit_key,
                unit_label,
                code_clean,
                rep.leito.strip(),
                stable_keys,
                room_key,
                source_norm,
            )
        )

    patient_genders: dict[str, str] = {}
    if relevant_prontuarios:
        for source_key, raw_gender in Patient.objects.filter(
            patient_source_key__in=relevant_prontuarios
        ).values_list("patient_source_key", "gender"):
            cleaned_key = (source_key or "").strip()
            norm_gender = normalize_sex(raw_gender)
            if not cleaned_key or not norm_gender:
                continue
            if (
                cleaned_key in patient_genders
                and patient_genders[cleaned_key] != norm_gender
            ):
                patient_genders[cleaned_key] = ""
            else:
                patient_genders[cleaned_key] = norm_gender

    reserva_beds: list[ReservaInternaBed] = []
    for (
        unit_key,
        unit_label,
        source_code,
        bed,
        stable_keys,
        room_key,
        source_norm,
    ) in draft_beds:
        occupant_genders: tuple[str, ...]
        if room_key is None:
            occupant_genders = ()
        else:
            pronts = sorted(room_occupant_records.get((source_norm, room_key), ()))
            occupant_genders = tuple(patient_genders.get(p, "") for p in pronts)

        reserva_beds.append(
            ReservaInternaBed(
                unit_key=unit_key,
                unit_label=unit_label,
                source_code=source_code,
                bed=bed,
                stable_keys=stable_keys,
                room_key=room_key,
                sector_norm=source_norm,
                room_occupant_genders=occupant_genders,
            )
        )

    return True, reserva_beds


def suggest_beds_for_request(
    *,
    specialty_code: str,
    accommodation: str,
    patient_sex: str,
    mapping_lookup: WardMappingLookup,
    reserva_beds: Sequence[ReservaInternaBed],
    census_available: bool,
) -> TransferSuggestionResult:
    """Compute compatible RESERVA INTERNA candidate beds for one request."""
    target_keys = mapping_lookup.resolve_targets(specialty_code, accommodation)
    if not target_keys:
        return TransferSuggestionResult(
            has_mapping=False,
            target_group_keys=(),
            candidates=[],
            census_available=census_available,
        )

    target_priority = {key: idx for idx, key in enumerate(target_keys)}
    ranked: list[tuple[int, int, str, tuple[object, ...], BedSuggestion]] = []

    for bed in reserva_beds:
        matching_priorities = [
            target_priority[k] for k in bed.stable_keys if k in target_priority
        ]
        if not matching_priorities:
            continue
        prio = min(matching_priorities)
        eligible, status, label = evaluate_room_gender_compatibility(
            request_sex=patient_sex,
            room_occupant_genders=bed.room_occupant_genders,
        )
        if not eligible:
            continue
        is_confirmed = status == GENDER_COMPATIBLE
        suggestion = BedSuggestion(
            unit_key=bed.unit_key,
            unit_label=bed.unit_label,
            source_code=bed.source_code,
            bed=bed.bed,
            room_key=bed.room_key,
            compatibility_status=status,
            compatibility_label=label,
            is_gender_confirmed=is_confirmed,
        )
        ranked.append(
            (
                prio,
                0 if is_confirmed else 1,
                bed.unit_label.casefold(),
                natural_bed_key(bed.bed),
                suggestion,
            )
        )

    ranked.sort(key=lambda item: item[:4])
    return TransferSuggestionResult(
        has_mapping=True,
        target_group_keys=tuple(target_keys),
        candidates=[item[4] for item in ranked],
        census_available=census_available,
    )
