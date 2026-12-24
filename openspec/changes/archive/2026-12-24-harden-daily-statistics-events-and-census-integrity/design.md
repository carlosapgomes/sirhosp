# Design: Harden Daily Statistics Events and Census Integrity

## Context

See [proposal.md](proposal.md) for the October 2026 audit motivation. In short:

- `apps/statistics_reports/events.py` tracks consecutive accepted census
  photographs (`ChainPhotograph`), currently tainting a record chain-wide for
  the rest of the day whenever any photograph observes duplicate or incomplete
  rows (`identity_tainted`), and dropping `origin_stable_key` when a patient
  disappears for one intermediate photograph and reappears in another sector.
- `apps/census/services.py` (`validate_census_completeness`,
  `validate_snapshot_completeness`) enforces minimum sector coverage (`>= 40`)
  but has no upper anomaly bound, allowing midnight-crossing AGHUSE spikes
  (+101 to +188 rows above baseline) to persist and feed daily statistics.

This design must preserve Phase-1 monolithic Django simplicity (no Celery,
Redis, or external services, and no database schema migrations).

## Goals / Non-Goals

**Goals:**

- Eliminate silent event suppression caused by transient intra-scrape duplicates
  while preserving `QUALITY_AMBIGUOUS_PATIENT_IDENTITY` observability and
  fail-closed closing-photograph behavior.
- Preserve sector balance (`opening + entries - exits = closing`) across
  transient 1-photograph gaps and intermediate duplicate-identity photographs.
- Reject anomalously inflated census runs both at extraction time
  (`extract_census`) and at daily-statistics photograph acceptance time
  (`selection.py` and `events.py`) so both future scrapes and historical
  re-materializations are protected.

**Non-Goals:**

- Modifying Playwright scraping logic or making AGHUSE scraping atomic.
- Automatic historical report re-materialization or database migrations.

## Decisions

### Decision 1: Scoped per-photograph ambiguity + `last_unambiguous` tracking

In `apps/statistics_reports/events.py`:

- Replace permanent `identity_tainted` suppression across later photographs
  with per-photograph handling paired with `last_unambiguous: dict[str,
tuple[ChainPhotograph, PatientPosition]]` (recording the last photograph and
  resolved position where `record` was observed unambiguously with a non-null
  `stable_key`).
- Pass `resolved_origins` and `last_unambiguous` into `_derive_between` and
  `_derive_exits`:
  - **Transient gap reappearance:** when `record` was absent in `previous`
    (or `previous` had `record` with an ambiguous identity), `record in
observed_records`, and `pending_exits.pop(record, None)` was not a clinical
    exit (`DEATH` / `HOSPITAL_DISCHARGE`):
    - Lookup `last_photo, last_pos = last_unambiguous.get(record)`.
    - If `last_pos.stable_key == position.stable_key`: emit **no** event
      (same-sector transient disappearance).
    - If `last_pos.stable_key != position.stable_key`: emit one
      `INTERNAL_TRANSFER(origin=last_pos.stable_key,
destination=position.stable_key)` with
      `detected_not_before=last_photo.captured_at` and
      `detected_at=photograph.captured_at`.
  - **Mid-chain ambiguous photograph:** if `record in
photograph.identity_tainted_records`, emit `QUALITY_AMBIGUOUS_PATIENT_IDENTITY`,
    skip `record` for this photograph (do not update `last_unambiguous[record]`
    and do not emit events on this photograph), and allow the next unambiguous
    photograph (or final absence) to resolve the transition from
    `last_unambiguous[record]`.
  - **Closing photograph ambiguous:** if `record` is ambiguous on the closing
    photograph itself, fail closed (emit `QUALITY_AMBIGUOUS_PATIENT_IDENTITY`
    and no entry/transfer for `record` at closing).
  - **Prior mapping taint:** preserve fail-closed behavior when a record's
    earlier position never resolved to an official sector (`mapping_tainted`
    without an unambiguous `resolved_origins` entry).

_Alternative considered:_ Keeping chain-wide `identity_tainted` and attempting
to deduplicate rows inside `events.py` by picking one bed from a duplicate pair.
Rejected because picking an arbitrary bed during an active transfer guesses the
patient's location on that photograph, whereas skipping only the ambiguous
photograph and resolving from `last_unambiguous` on the next unambiguous
photograph is exact and deterministic.

### Decision 2: Deterministic row-count inflation anomaly guard

In `apps/census/services.py`:

- Add `validate_census_row_count_anomaly(*, row_count: int,
baseline_row_counts: Sequence[int], max_inflation_ratio: float = 0.12,
min_excess_rows: int = 80, min_baseline_runs: int = 3) -> dict[str, object]`.
  - Computes `median` of `baseline_row_counts`.
  - If `len(baseline_row_counts) < min_baseline_runs` or `median <= 0`: returns
    `{"accepted": True, "anomaly_status": "insufficient_baseline", ...}`.
  - Otherwise computes `excess_rows = row_count - median` and
    `inflation_ratio = excess_rows / median`.
  - Rejects (`"accepted": False`, `"anomaly_status": "rejected_inflated"`)
    only when **both** `inflation_ratio > max_inflation_ratio` AND
    `excess_rows > min_excess_rows`.
- Add `recent_accepted_census_row_counts(*, before: datetime, exclude_run_id:
int | None = None, limit: int = 10) -> list[int]` querying the last `limit`
  succeeded `census_extraction` runs with `finished_at < before` (excluding
  empty/non-complete runs via `CensusSnapshot` count).
- Wire this guard into:
  1. `apps/census/management/commands/extract_census.py` immediately after
     `validate_census_completeness(parsed_rows)`: if rejected, record
     zero-PHI stage metrics (`row_count`, `baseline_median_row_count`,
     `inflation_ratio`, `crossed_local_midnight`, `anomaly_status`), mark run
     `failed` with `failure_reason="invalid_payload"`, and exit before
     `CensusSnapshot.objects.bulk_create`.
  2. `apps/statistics_reports/selection.py` (`_accepted_census`) and
     `apps/statistics_reports/events.py` (`_accepted_census`): reject any run
     whose snapshot row count fails `validate_census_row_count_anomaly` against
     `recent_accepted_census_row_counts(before=run.finished_at,
exclude_run_id=run.pk)`.

_Why dual threshold (`> +12%` AND `> +80` rows):_ October production data
showed normal run-to-run variance stays within `+4.8%`, whereas all 4
midnight-crossing spikes jumped `+101` to `+188` rows (`+12.2%` to `+22.9%`).
Requiring `excess_rows > 80` also prevents false positives in small synthetic
test fixtures (e.g., 5-bed unit/integration test runs growing from 5 to 7 rows).

_Alternative considered:_ Modifying `validate_snapshot_completeness` directly
to call the DB baseline query. Rejected because `validate_snapshot_completeness`
is a lightweight sector-coverage check called in many contexts (stale admission
detection, record-change detection, recovery); keeping the baseline anomaly
guard explicit in `extract_census` and `statistics_reports` avoids unintended
coupling or extra queries in unrelated pipelines.

## Operational, Scraping, DB, and Clinical Domain Impact

- **Clinical domain:** Improves accuracy of `Sala Vermelha` (and all other
  sectors) daily entry/exit counts and sector balance, and eliminates phantom
  admissions/exits from historical months.
- **Scraping:** No Playwright changes; `extract_census` simply rejects
  corrupted AGHUSE payloads before persisting `CensusSnapshot` rows.
- **Database:** Zero migrations; uses existing `IngestionRun` and
  `CensusSnapshot` indexes.
- **Operations:** Existing systemd services/timers and `DailyStatisticsReport`
  immutability remain unchanged. Re-materializing an affected historical date
  creates a new `READY` revision and supersedes the old one.

## Risks / Trade-offs

- **Legitimate rapid census surge > +12% and > +80 rows in one ~90 min cycle**
  → Extremely unlikely in an ~800-bed hospital (would require +81 net occupied
  or newly opened beds in a single cycle); if it ever occurs, the run is marked
  `failed` without corrupting snapshots and the next cycle's baseline recovers.
- **Existing test contract update** →
  `tests/integration/test_daily_statistics_entries.py` contains two tests
  (`test_conflicting_identity_fails_closed_with_quality` and
  `test_conflicting_identity_taints_a_later_reappearance_after_a_gap`) that
  explicitly assert the old chain-wide taint behavior; both will be updated to
  reflect scoped per-photograph ambiguity.
