"""Strict, PHI-safe parser for AGHU 'Atender Solicitação de Transferência' XLSX."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

BAHIA_TZ = ZoneInfo("America/Bahia")
EXPECTED_SHEET_NAME = "resultList1"

EXPECTED_TRANSFER_HEADERS: tuple[str, ...] = (
    "Situação",
    "Data Solicitação",
    "Acomod.",
    "Infecção",
    "Esp",
    "Professor",
    "Unidade Solicitante",
    "Leito atual",
    "Leito concedido",
    "Paciente",
    "Sexo",
)

_PAGINATOR_TOTAL_RE = re.compile(r"\bde\s+(\d+)\s+registros?\b", re.IGNORECASE)
_FALSE_INFECTION_VALUES = frozenset({"", "NAO", "N", "NO", "FALSE", "0"})
_TRUE_INFECTION_VALUES = frozenset({"SIM", "S", "YES", "Y", "TRUE", "1"})


class TransferParserError(ValueError):
    """Raised when an exported transfer-request XLSX fails structural validation.

    The error message is restricted to fixed, PHI-free reason codes.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ParsedTransferRequest:
    """Normalized transfer request row ready for atomic reconciliation."""

    natural_key: str
    source_status: str
    requested_at: datetime
    accommodation: str
    has_infection: bool
    specialty_code: str
    professor: str
    origin_unit_name: str
    current_bed: str
    granted_bed: str
    patient_record: str
    patient_name: str
    patient_sex: str


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def normalize_upper_text(value: Any) -> str:
    """Collapse whitespace and convert to uppercase."""
    return _clean_text(value).upper()


def _fold_upper(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.split()).upper()


def normalize_patient_record(raw: str) -> str:
    """Strip dots, slashes, and spaces from a source patient record."""
    return (
        _clean_text(raw)
        .replace(".", "")
        .replace("/", "")
        .replace(" ", "")
    )


def parse_paginator_total(paginator_text: str | None) -> int | None:
    """Extract total record count from PrimeFaces ``.ui-paginator-current`` text."""
    cleaned = _clean_text(paginator_text)
    if not cleaned:
        return None
    match = _PAGINATOR_TOTAL_RE.search(cleaned)
    if match:
        return int(match.group(1))
    if "nenhum registro" in cleaned.casefold():
        return 0
    return None


def parse_requested_at(raw: Any) -> datetime:
    """Parse ``DD/MM/YYYY HH:MM`` (or Excel datetime) as aware America/Bahia."""
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=BAHIA_TZ)
        return raw.astimezone(BAHIA_TZ)

    text = _clean_text(raw)
    if not text:
        raise TransferParserError("invalid_requested_at")
    try:
        naive = datetime.strptime(text, "%d/%m/%Y %H:%M")
    except ValueError as exc:
        raise TransferParserError("invalid_requested_at") from exc
    return naive.replace(tzinfo=BAHIA_TZ)


def parse_patient_cell(raw: Any) -> tuple[str, str]:
    """Parse ``<prontuario>- <nome>`` into ``(normalized_record, clean_name)``."""
    text = _clean_text(raw)
    if "-" not in text:
        raise TransferParserError("invalid_patient_format")
    raw_record, raw_name = text.split("-", 1)
    record = normalize_patient_record(raw_record)
    name = _clean_text(raw_name)
    if not record or not record.isdigit() or not name:
        raise TransferParserError("invalid_patient_format")
    return record, name


def parse_infection(raw: Any) -> bool:
    """Parse ``Infecção`` column into a boolean flag."""
    if isinstance(raw, bool):
        return raw
    norm = _fold_upper(_clean_text(raw))
    if norm in _FALSE_INFECTION_VALUES:
        return False
    if norm in _TRUE_INFECTION_VALUES:
        return True
    return True


def parse_sex(raw: Any) -> str:
    """Normalize ``Sexo`` column to ``'M'``, ``'F'``, or ``''``."""
    norm = _fold_upper(_clean_text(raw))
    if norm in {"M", "MASC", "MASCULINO"}:
        return "M"
    if norm in {"F", "FEM", "FEMININO"}:
        return "F"
    return ""


def compute_transfer_natural_key(
    *,
    patient_record: str,
    requested_at: datetime,
    specialty_code: str,
    accommodation: str,
    origin_unit_name: str,
) -> str:
    """Compute deterministic SHA-256 natural key for a transfer request."""
    requested_at_iso = requested_at.astimezone(BAHIA_TZ).isoformat()
    components = [
        normalize_patient_record(patient_record),
        requested_at_iso,
        normalize_upper_text(specialty_code),
        normalize_upper_text(accommodation),
        normalize_upper_text(origin_unit_name),
    ]
    serialized = json.dumps(components, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def parse_transfer_requests_xlsx(
    xlsx_path: Path,
    *,
    expected_total: int | None = None,
) -> list[ParsedTransferRequest]:
    """Parse and validate an exported ``Atender Solicitação de Transferência`` XLSX."""
    try:
        wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    except Exception as exc:
        raise TransferParserError("unreadable_xlsx") from exc

    try:
        if EXPECTED_SHEET_NAME not in wb.sheetnames:
            raise TransferParserError("missing_expected_sheet")

        ws = wb[EXPECTED_SHEET_NAME]
        rows_iter = ws.iter_rows(values_only=True)
        headers_raw = next(rows_iter, None)
        if not headers_raw:
            raise TransferParserError("invalid_headers")

        headers = [_clean_text(h) for h in headers_raw]
        if len(headers) != len(EXPECTED_TRANSFER_HEADERS) or set(headers) != set(
            EXPECTED_TRANSFER_HEADERS
        ):
            raise TransferParserError("invalid_headers")

        header_idx = {name: idx for idx, name in enumerate(headers)}

        def cell(row: tuple[Any, ...], col_name: str) -> Any:
            idx = header_idx[col_name]
            return row[idx] if idx < len(row) else None

        parsed: list[ParsedTransferRequest] = []
        for row in rows_iter:
            if row is None or all(
                val is None or str(val).strip() == "" for val in row
            ):
                continue

            source_status = _clean_text(cell(row, "Situação"))
            requested_at = parse_requested_at(cell(row, "Data Solicitação"))
            accommodation = normalize_upper_text(cell(row, "Acomod."))
            has_infection = parse_infection(cell(row, "Infecção"))
            specialty_code = normalize_upper_text(cell(row, "Esp"))
            professor = _clean_text(cell(row, "Professor"))
            origin_unit_name = _clean_text(cell(row, "Unidade Solicitante"))
            current_bed = _clean_text(cell(row, "Leito atual"))
            granted_bed = _clean_text(cell(row, "Leito concedido"))
            patient_record, patient_name = parse_patient_cell(cell(row, "Paciente"))
            patient_sex = parse_sex(cell(row, "Sexo"))

            natural_key = compute_transfer_natural_key(
                patient_record=patient_record,
                requested_at=requested_at,
                specialty_code=specialty_code,
                accommodation=accommodation,
                origin_unit_name=origin_unit_name,
            )

            parsed.append(
                ParsedTransferRequest(
                    natural_key=natural_key,
                    source_status=source_status,
                    requested_at=requested_at,
                    accommodation=accommodation,
                    has_infection=has_infection,
                    specialty_code=specialty_code,
                    professor=professor,
                    origin_unit_name=origin_unit_name,
                    current_bed=current_bed,
                    granted_bed=granted_bed,
                    patient_record=patient_record,
                    patient_name=patient_name,
                    patient_sex=patient_sex,
                )
            )

        if expected_total is not None and len(parsed) != expected_total:
            raise TransferParserError("row_count_mismatch")

        return parsed
    finally:
        wb.close()
