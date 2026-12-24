# Slice 002: Scope Ambiguous Identity Per Photograph

## Identity

- **Slice:** 002 — Scope ambiguous identity per photograph
- **Change:** `harden-daily-statistics-events-and-census-integrity`
- **Task:** `../tasks.md` -> S2

## Objective

Scope `ambiguous_patient_identity` suppression in
`apps/statistics_reports/events.py` to the ambiguous photograph itself so later
unambiguous observations resume deriving truthful entries, transfers, and exits
from `last_unambiguous` while preserving sector balance and fail-closed closing
behavior.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/design.md` (Decision 1 & Risks)
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/specs/daily-statistics-reporting/spec.md`
- `apps/statistics_reports/events.py` (`_derive_transitions`, `_derive_exits`, `_derive_between`, `_resolve_positions`)
- `tests/integration/test_daily_statistics_entries.py` (`TestFailClosedAttribution`)
- `tests/integration/test_daily_statistics_exits.py`

## Requirements

- **R1:** Whenever any photograph in the chain observes a duplicate or
  incomplete identity, `QUALITY_AMBIGUOUS_PATIENT_IDENTITY` is still emitted in
  `report.quality_warnings_json`, and zero events are emitted on the ambiguous
  photograph itself.
- **R2:** A patient absent before an ambiguous intermediate photograph and
  unambiguously present in official sector `A` in a later photograph (through
  closing) derives the entry into `A` on the unambiguous photograph, preserving
  `opening + entries - exits == closing`.
- **R3:** A patient unambiguously present in sector `A`, ambiguous in an
  intermediate photograph (e.g., duplicated across two sectors during a
  mid-scrape transfer), and unambiguously present in sector `B` (`B != A`) in a
  later photograph derives one `internal_transfer(origin=A, destination=B)` with
  `detected_not_before` from the last unambiguous photograph in `A` and
  `detected_at` from the unambiguous photograph in `B` (and if unambiguously
  absent after the ambiguous photograph, derives the exit from `A`).
- **R4:** If a record has ambiguous or incomplete identity on the closing
  photograph itself, it remains fail-closed (no entry or transfer emitted at
  closing, and `QUALITY_AMBIGUOUS_PATIENT_IDENTITY` recorded).
- **R5:** Legacy chain-wide taint assertions in
  `tests/integration/test_daily_statistics_entries.py`
  (`test_conflicting_identity_fails_closed_with_quality` and
  `test_conflicting_identity_taints_a_later_reappearance_after_a_gap`) are
  updated to match the approved scoped contract without weakening
  closing-photograph fail-closed coverage.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                 | Secondary evidence (if needed) |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------ |
| R1          | Integration test asserting `QUALITY_AMBIGUOUS_PATIENT_IDENTITY` in `quality_warnings_json` and no events timestamped at the ambiguous photograph | —                              |
| R2          | Integration test `anchor=[] -> interior=[dup] -> closing=[A]` asserting entry into `A` and `opening + entries - exits == closing`                | —                              |
| R3          | Integration tests `A -> dup(B,C) -> C` (transfer `A -> C`) and `A -> dup(A,B) -> absent` (exit from `A`)                                         | Sector balance assertion       |
| R4          | Integration test with duplicate/incomplete identity on closing photograph asserting zero closing events and quality code                         | —                              |
| R5          | Updated `TestFailClosedAttribution` tests passing in `test_daily_statistics_entries.py`                                                          | —                              |

## Expected blast radius

```yaml
expected_files:
  - apps/statistics_reports/events.py
  - tests/integration/test_daily_statistics_entries.py
  - tests/integration/test_daily_statistics_exits.py
out_of_scope:
  - apps/statistics_reports/selection.py
  - apps/statistics_reports/presentation.py
  - apps/statistics_reports/models.py
  - apps/census/
  - migrations
```

Preserved behavior: operational bed markers (`RESERVA INTERNA`) remain excluded
without quality warning; `mapping_tainted` (unresolvable official grouping)
remains fail-closed; closing-photograph incomplete or conflicting identity
remains fail-closed.

## Failing-before plan

- **Surface:** TDD (`pytest` integration)
- **Target:** `tests/integration/test_daily_statistics_entries.py` and
  `tests/integration/test_daily_statistics_exits.py`
- **Expected failure:** Before the fix, `anchor=[] -> interior=[dup] -> closing=[A]`
  and `A -> interior=[dup(B,C)] -> closing=[C]` emit zero events and break
  sector balance (`opening + entries - exits != closing`).

## Implementation constraints

- Do not update `last_unambiguous[record]` on an ambiguous photograph.
- When `record` is ambiguous on `photograph`, skip emitting both entries and
  exits for `record` on `photograph` so the next unambiguous photograph resolves
  the transition cleanly against `last_unambiguous[record]` (or as a fresh
  entry if never unambiguously observed before).

## Validation

- **Focused:** `./scripts/test-in-container.sh integration tests/integration/test_daily_statistics_entries.py tests/integration/test_daily_statistics_exits.py`
- **Project gates:** conforme `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R5 are demonstrated by executable tests
      showing `RED -> GREEN`, zero regressions in preserved behavior, and all
      applicable `AGENTS.md` gates green.
- [ ] Otherwise stop and return `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se houver contradição no contrato,
decisão de produto/arquitetura/segurança/persistência não aprovada ou expansão
material de escopo.
