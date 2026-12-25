"""Explicit partitioning between Materno-Infantil and Adulto care modes."""

from __future__ import annotations

from collections.abc import Collection, Mapping

MODE_MATERNO_INFANTIL = "materno_infantil"
MODE_ADULTO = "adulto"
DEFAULT_MODE = MODE_MATERNO_INFANTIL

MODE_CHOICES: tuple[tuple[str, str], ...] = (
    (MODE_MATERNO_INFANTIL, "Materno-Infantil"),
    (MODE_ADULTO, "Adulto"),
)

# Official catalog stable_keys belonging to Materno-Infantil.
MATERNO_INFANTIL_STABLE_KEYS: frozenset[str] = frozenset(
    {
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
    }
)

# Official source codes mapped to Materno-Infantil (covers CO sub-units,
# pediatric emergency/ICU, neonatal units, full ward 3A code 654, 3B, 4C).
MATERNO_INFANTIL_SOURCE_CODES: frozenset[str] = frozenset(
    {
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
    }
)


def normalize_mode(raw: str | None) -> str:
    """Normalize a requested mode string to a valid canonical mode."""
    cleaned = (raw or "").strip().lower().replace("-", "_")
    if cleaned == MODE_ADULTO:
        return MODE_ADULTO
    if cleaned == MODE_MATERNO_INFANTIL:
        return MODE_MATERNO_INFANTIL
    return DEFAULT_MODE


def classify_sector_mode(
    *,
    stable_key: str | None = None,
    source_code: str | None = None,
    code_to_stable_keys: Mapping[str, Collection[str]] | None = None,
) -> str:
    """Classify a sector into ``materno_infantil`` or ``adulto``.

    Precedence:
    1. Explicit ``stable_key`` when provided.
    2. Catalog mapping ``code_to_stable_keys[source_code]`` when present.
    3. Explicit ``MATERNO_INFANTIL_SOURCE_CODES`` allowlist.
    4. Unmapped/unknown sectors default to ``adulto``.
    """
    key = (stable_key or "").strip().upper()
    if key:
        return (
            MODE_MATERNO_INFANTIL
            if key in MATERNO_INFANTIL_STABLE_KEYS
            else MODE_ADULTO
        )

    code = (source_code or "").strip()
    if code and code_to_stable_keys is not None and code in code_to_stable_keys:
        if any(
            (mapped or "").strip().upper() in MATERNO_INFANTIL_STABLE_KEYS
            for mapped in code_to_stable_keys[code]
        ):
            return MODE_MATERNO_INFANTIL
        return MODE_ADULTO

    if code in MATERNO_INFANTIL_SOURCE_CODES:
        return MODE_MATERNO_INFANTIL
    return MODE_ADULTO
