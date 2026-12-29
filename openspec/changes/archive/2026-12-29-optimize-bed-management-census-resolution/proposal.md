# Proposal

## Why

The `Gestão de Leitos` portal (`/gestao-leitos/`) currently takes ~6 seconds on every user interaction in production (`eon`, `v0.1.0-rc.60`): opening the page, toggling between `Materno-Infantil` and `Adulto`, and opening the `Solicitações de Transferência Interna` tab. Read-only profiling and `EXPLAIN (ANALYZE, BUFFERS)` confirmed that 98–99% of that latency comes from a single ORM query in `_resolve_latest_accepted_census()` (`apps/bed_management/available_beds.py`), which aggregates across the entire `IngestionRun` and `CensusSnapshot` history (`1,801,265` snapshots, `2,146` succeeded census runs) before applying `LIMIT 10`.

For the hospital's Bed Management team (`Gestão de Leitos`), a 5–7 second wait on every mode switch and tab navigation degrades day-to-day operational responsiveness and adds unnecessary I/O load (~332 MB disk temp sort per request) on the shared PostgreSQL instance.

### Measured Production Baseline (Zero PHI)

| Call                                 |    Total |      SQL | `candidates_qs[:10]` |     Other queries | Python |
| ------------------------------------ | -------: | -------: | -------------------: | ----------------: | -----: |
| `_resolve_latest_accepted_census()`  | 4,992 ms | 4,977 ms |             4,972 ms |  5 ms (3 queries) |  15 ms |
| `list_available_beds(mode="adulto")` | 4,909 ms | 4,847 ms |             4,835 ms | 12 ms (6 queries) |  62 ms |
| `load_census_reserva_interna_beds()` | 4,790 ms | 4,751 ms |             4,738 ms | 13 ms (7 queries) |  39 ms |

`EXPLAIN (ANALYZE, BUFFERS)` on `candidates_qs[:10]` measured **6,965 ms** with:

- Parallel Seq Scan on full `ingestion_ingestionrun` (`180,597` buffers, `1,427,317 × 3` rows discarded);
- Parallel Seq Scan on full `census_censussnapshot` (`42,028` buffers, `1,801,265` rows);
- External merge sort on disk (`83,213` temp blocks written, ~332 MB);
- Nested Loop Anti Join (`23,416,445` comparisons) prior to `GroupAggregate`.

## What Changes

- Replace the full-history aggregate scan inside `_resolve_latest_accepted_census()` with a bounded backward index seek over `CensusSnapshot` using the existing `census_captured_idx` index on `captured_at`.
- Validate each candidate photograph individually while preserving 100% of existing acceptance invariants: completeness (`validate_snapshot_completeness`), unique run provenance (`resolve_single_census_run`), `IngestionRun` status/intent (`census_extraction` + `succeeded`), absence of failed `census_persistence` stage metric, and single capture instant per run.
- Add automated regression tests verifying both fallback semantics (skipping invalid/incomplete/mixed-run/failed-persistence/multi-instant latest photographs) and query-shape invariants (no full-table `GROUP BY` / global `IngestionRun` scan).

### Scope

- `apps/bed_management/available_beds.py` (`_resolve_latest_accepted_census()` and shared callers `list_available_beds()` and `load_census_reserva_interna_beds()`).
- Unit/integration tests under `tests/integration/test_bed_management_available_beds.py` (or a dedicated test module if clearer).

### Non-Goals

- No database schema changes or Django migrations.
- No new PostgreSQL indexes (existing `census_captured_idx` and FK index on `ingestion_run_id` suffice).
- No caching layer, Redis, or Celery (preserving Phase 1 architectural simplicity).
- No changes to `/beds/`, `apps/census/`, `apps/ingestion/`, or `apps/statistics_reports/`.
- No change to census acceptance semantics or clinical/operational behavior.

### Main Risks

- **Edge case with multiple rejected recent photographs:** If many consecutive recent snapshots are incomplete or failed, the backward seek iterates more than once. Each step uses an index lookup (< 1–3 ms), and in normal operation the latest snapshot is accepted on the first iteration.
- **Subtle acceptance drift:** Inverting the traversal order must not weaken any guard. Mitigated by keeping `validate_snapshot_completeness`, `resolve_single_census_run`, `failed_persistence` check, and single-instant verification intact, backed by integration tests covering each rejection path.

## Capabilities

### New Capabilities

<!-- None -->

### Modified Capabilities

- `bed-management-portal`: Document the bounded index-backed resolution requirement for selecting the latest accepted census photograph without full-history scans, preserving all existing acceptance and fallback invariants.

## Impact

- **Code:** `apps/bed_management/available_beds.py` (also accelerates `apps/bed_management/suggestions.py::load_census_reserva_interna_beds()` transitively through the shared helper).
- **Database:** Zero migrations, zero new indexes; drastically reduces PostgreSQL sequential read and temp-disk sort I/O on `eon`.
- **Operations:** Expected latency drop from ~5,000–6,965 ms to ~5–10 ms for `_resolve_latest_accepted_census()` and < 100 ms end-to-end per `/gestao-leitos/` request.
- **Dependencies / APIs:** None. No public URL, template, or contract changes.
