"""Contract tests for the canonical upgrade discipline in ``deploy/README.md``.

Slices UDG-S3: verifies that the ``### Disciplina de upgrade:`` subsection
prescribes graceful orchestrator stop with explicit timeout, deterministic
drain check, bounded stale-run recovery fallback (acknowledging the 120-minute
default limit for ``census_extraction``), human escalation on unexpected
candidates, evidence-pack recording, and the rc.52 lesson reference.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

DEPLOY_README = Path(__file__).resolve().parents[2] / "deploy" / "README.md"


@pytest.fixture(scope="module")
def upgrade_discipline_section() -> str:
    assert DEPLOY_README.exists(), "deploy/README.md is missing"
    text = DEPLOY_README.read_text(encoding="utf-8")
    lines = text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.strip().lower().startswith("### disciplina de upgrade:"):
            start = idx
            break
    assert start is not None, "heading '### Disciplina de upgrade:' not found"
    level = len(lines[start]) - len(lines[start].lstrip("#"))
    chunk: list[str] = []
    for line in lines[start + 1 :]:
        stripped = line.lstrip("#")
        if line.startswith("#") and (len(line) - len(stripped)) <= level:
            break
        chunk.append(line)
    return "\n".join(chunk)


def test_upgrade_discipline_stops_orchestrator_with_explicit_timeout(
    upgrade_discipline_section: str,
) -> None:
    assert "stop -t 1800" in upgrade_discipline_section
    assert "census_orchestrator" in upgrade_discipline_section
    assert "0 0" in upgrade_discipline_section


def test_upgrade_discipline_documents_bounded_stale_fallback(
    upgrade_discipline_section: str,
) -> None:
    lowered = upgrade_discipline_section.lower()
    assert "recover_stale_ingestion_runs" in upgrade_discipline_section
    assert "--dry-run" in upgrade_discipline_section
    assert "--apply" in upgrade_discipline_section
    assert "120" in upgrade_discipline_section
    assert "census_extraction" in upgrade_discipline_section
    assert "decisão humana" in lowered or "decisao humana" in lowered
    assert "evidence pack" in lowered


def test_upgrade_discipline_references_rc52_lesson(
    upgrade_discipline_section: str,
) -> None:
    assert "rc.52" in upgrade_discipline_section
    assert "2026-12-05_v0.1.0-rc.52.md" in upgrade_discipline_section
    # Mirrors the runbook canary (integration): the canonical deploy runbook
    # carries no long numeric identifiers; the orphan run id lives in the
    # release evidence pack only.
    assert re.search(r"\b\d{7,}\b", upgrade_discipline_section) is None
