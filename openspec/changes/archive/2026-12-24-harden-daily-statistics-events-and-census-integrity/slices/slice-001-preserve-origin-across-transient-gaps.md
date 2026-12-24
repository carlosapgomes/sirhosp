# Slice 001: Preserve Origin Across Transient Gaps

## Identity

- **Slice:** 001 — Preserve origin across transient gaps
- **Change:** `harden-daily-statistics-events-and-census-integrity`
- **Task:** `../tasks.md` -> S1

## Objective

Preserve the last unambiguous official sector (`resolved_origins` /
`last_unambiguous`) across transient absence gaps in
`apps/statistics_reports/events.py`, emitting one complete
`internal_transfer(origin=A, destination=B)` on cross-sector reappearance and
zero phantom events on same-sector reappearance.

## Read first

- `AGENTS.md`
- `PROJECT_CONTEXT.md`
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/design.md` (Decision 1)
- `openspec/changes/harden-daily-statistics-events-and-census-integrity/specs/daily-statistics-reporting/spec.md`
- `apps/statistics_reports/events.py` (`_derive_transitions`, `_derive_exits`, `_derive_between`)
- `tests/integration/test_daily_statistics_entries.py`
- `tests/integration/test_daily_statistics_exits.py`

## Requirements

- **R1:** A patient unambiguously observed in official sector `A`, absent in an
  intermediate photograph, and reappearing in official sector `B` (`B != A`)
  without prevailing death or effective hospital discharge produces a single
  `internal_transfer` event with `origin_sector=A`, `destination_sector=B`,
  `detected_not_before` equal to the last unambiguous observation instant in `A`,
  and `detected_at` equal to the reappearance photograph instant.
- **R2:** A patient unambiguously observed in official sector `A`, absent in an
  intermediate photograph, and reappearing in the same official sector `A`
  without prevailing death or effective hospital discharge produces zero sector
  events (no phantom entry or transfer).
- **R3:** When no prior unambiguous official sector exists in the chain
  (`resolved_origins` has no entry for the record), reappearance after an
  intermediate absence still fails closed to `internal_transfer` with
  `origin_sector=None`.
- **R4:** Clinical exit precedence (`DEATH` > `HOSPITAL_DISCHARGE` >
  `INTERNAL_TRANSFER`) remains intact across transient gaps; a disappearance
  already explained by death or effective discharge is never reclassified as a
  transfer upon later reappearance.

## Requirement -> Evidence

| Requirement | Primary evidence                                                                                                                                   | Secondary evidence (if needed)                                  |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| R1          | Integration test in `test_daily_statistics_entries.py` asserting `origin_sector=A`, `destination_sector=B`, and `detected_not_before..detected_at` | `opening + entries - exits == closing` sector balance assertion |
| R2          | Integration test in `test_daily_statistics_entries.py` asserting zero events on `A -> missing -> A`                                                | `opening + entries - exits == closing` sector balance assertion |
| R3          | Existing/new integration test asserting `origin_sector=None` when no prior resolved sector exists                                                  | —                                                               |
| R4          | Integration tests in `test_daily_statistics_exits.py` confirming death/discharge precedence over reappearance                                      | —                                                               |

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

Preserved behavior: existing direct-transfer, bed-only-change, death/discharge
precedence, `mapping_tainted` fail-closed behavior, and `origin_policy`
classification behavior remain unchanged.

## Failing-before plan

- **Surface:** TDD (`pytest` integration)
- **Target:** `tests/integration/test_daily_statistics_entries.py`
- **Expected failure:** Before the fix, `A -> missing -> B` emits
  `internal_transfer` with `origin_sector=None` (breaking R1) and
  `A -> missing -> A` emits a phantom `internal_transfer(origin=None, dest=A)`
  (breaking R2).

## Implementation constraints

- Track `(ChainPhotograph, PatientPosition)` for the last unambiguous resolved
  observation per record in `_derive_transitions`, and pass it into
  `_derive_between` without altering event fingerprint determinism.
- Keep `identity_tainted` scoping changes out of this slice (owned by Slice 002).

## Validation

- **Focused:** `./scripts/test-in-container.sh integration tests/integration/test_daily_statistics_entries.py tests/integration/test_daily_statistics_exits.py`
- **Project gates:** conforme `AGENTS.md`.
- **Runtime / UI verification:** não aplicável.

## Acceptance criteria

- [ ] `READY_FOR_REVIEW` only when R1–R4 are demonstrated by executable tests
      showing `RED -> GREEN`, zero regressions in preserved behavior, and all
      applicable `AGENTS.md` gates green.
- [ ] Otherwise stop and return `BLOCKED_NEEDS_DECISION`.

## Escalation conditions

Parar e retornar `BLOCKED_NEEDS_DECISION` se houver contradição no contrato,
decisão de produto/arquitetura/segurança/persistência não aprovada ou expansão
material de escopo.
