# Design

## Context

See `proposal.md` (Why) for measured production latency (`eon`, `v0.1.0-rc.60`).

In `apps/bed_management/available_beds.py`, `_resolve_latest_accepted_census()` is shared by:

- `list_available_beds()` (`Leitos Disponíveis` tab, both `Materno-Infantil` and `Adulto` modes);
- `apps/bed_management/suggestions.py::load_census_reserva_interna_beds()` (`Solicitações de Transferência Interna` tab when at least one pending request has a mapped destination ward).

Currently, `_resolve_latest_accepted_census()` queries `IngestionRun.objects.filter(intent="census_extraction", status="succeeded")` annotated with `Min("census_snapshots__captured_at")`, `Count("census_snapshots__captured_at", distinct=True)`, and `Count("census_snapshots__setor", filter=~Q(...), distinct=True)` and orders by `-photo_captured_at`. Because the `ORDER BY` references an aggregate, PostgreSQL cannot use an index top-N scan and executes full parallel sequential scans on both `ingestion_ingestionrun` (~1.4 GB) and `census_censussnapshot` (1.8M rows) plus a ~332 MB external disk merge sort.

Existing indexes already present in `apps/census/models.py`:

- `census_captured_idx` on `CensusSnapshot(captured_at)`;
- Foreign-key B-tree index on `CensusSnapshot(ingestion_run_id)`.

## Goals / Non-Goals

**Goals:**

- Eliminate the full-history scan and disk sort in `_resolve_latest_accepted_census()`, cutting resolution latency from ~5,000–6,965 ms to single-digit milliseconds.
- Preserve 100% of existing acceptance semantics (completeness, unique run provenance, `intent="census_extraction"`, `status="succeeded"`, no failed `census_persistence` stage metric, single `captured_at` per run).
- Prevent regression via automated query-shape and fallback integration tests.

**Non-Goals:**

- Schema migrations or new PostgreSQL indexes.
- Caching layer (in-memory TTL, Redis, or Celery).
- Changes to `/beds/` or shared helpers in `apps/census/`.

## Decisions

### Decision 1: Backward index seek over `CensusSnapshot.captured_at`

Walk backward through distinct `captured_at` values using `census_captured_idx`:

1. Fetch the next candidate timestamp:
   - First iteration: `CensusSnapshot.objects.order_by("-captured_at").values_list("captured_at", flat=True).first()`
   - Subsequent iterations: add `.filter(captured_at__lt=cursor)`
   - Stop and return `None` when `None` is returned.
2. Slice the photograph: `photograph = CensusSnapshot.objects.filter(captured_at=captured_at)`.
3. Enforce completeness: `if not validate_snapshot_completeness(photograph)["accepted"]: continue`.
4. Enforce single-run provenance: `run_id = resolve_single_census_run(photograph); if run_id is None: continue`.
5. Verify the run by primary key with failed-persistence exclusion:
   - `IngestionRun.objects.filter(pk=run_id, intent=_CENSUS_EXTRACTION_INTENT, status="succeeded").filter(~Exists(failed_persistence)).first()`
   - If `None`, continue to the previous timestamp.
6. Verify single capture instant for that run using the FK index:
   - `instants = list(CensusSnapshot.objects.filter(ingestion_run_id=run.pk).values_list("captured_at", flat=True).distinct()[:2])`
   - Accept only when `instants == [captured_at]`; otherwise continue.
7. Return `(run, captured_at)`.

**Rationale:**

- Starts from the newest photograph in O(log N) via `census_captured_idx`.
- Checks the run by PK instead of scanning millions of unrelated `IngestionRun` rows.
- Every rejection condition maps 1-to-1 to the previous implementation.
- Zero migrations, zero operational moving parts.

**Alternatives considered:**

- _Adding a composite index on `IngestionRun(intent, status, id)`_: Still requires aggregating over all 2,146 succeeded runs and 1.8M snapshots because `ORDER BY MIN(captured_at)` cannot stop early without scanning the snapshot side.
- _Caching `_resolve_latest_accepted_census()` in memory/Redis_: Violates Phase 1 simplicity (no Redis), hides the underlying slow query, and risks stale cache across Gunicorn workers or right after a new census lands.
- _Using `CensusSnapshot.objects.aggregate(Max("captured_at"))` without fallback_: Fast, but would silently break when the newest snapshot is incomplete, mixed-run, or failed persistence.

### Decision 2: Keep `failed_persistence` as an `Exists` check scoped by `pk=run_id`

Instead of anti-joining 1.8M snapshot rows against all failed stage metrics, the `Exists` check runs only on the single candidate `run_id`, hitting the existing `ingestion_i_stage_n_aba1c2_idx` / FK index in < 1 ms.

### Decision 3: Regression guard in tests

Add tests in `tests/integration/test_bed_management_available_beds.py` covering:

- Acceptance of the latest valid photograph;
- Fallback to the previous accepted photograph when the latest is:
  - incomplete (`< MINIMUM_CENSUS_SECTORS`),
  - mixed or null `ingestion_run`,
  - associated with a failed `census_persistence` stage metric,
  - associated with a non-succeeded or wrong-intent run,
  - spread across multiple `captured_at` instants for the same `ingestion_run_id`;
- Returning `None` when no accepted photograph exists;
- Query-shape assertion via `CaptureQueriesContext` confirming that `_resolve_latest_accepted_census()` executes no `GROUP BY` over `ingestion_ingestionrun` and bounds query count to a small constant on the happy path.

## Domain, Database, Scraping, and Operations Impact

- **Clinical domain:** None. Acceptance rules and displayed beds/suggestions are identical.
- **Scraping / ingestion:** None. No extractor, orchestrator, or management command is modified.
- **Database:** Zero migrations, zero new indexes. Eliminates full sequential scans on `ingestion_ingestionrun` and `census_censussnapshot` and removes ~332 MB temporary disk sorting per request.
- **Operations (Phase 1 simplicity):** Pure ORM change inside the existing Django monolith. No new service, cache, timer, or deployment step beyond standard image rollout.

## Risks / Trade-offs

- [Many consecutive invalid snapshots cause multiple loop iterations] → Each step performs small index-backed lookups (< 3 ms on the latest photo). Under normal operation the latest photograph is accepted on iteration 1; even 10 consecutive rejected photos stay well under ~50 ms.
- [Timestamp precision tie where `captured_at__lt=cursor` skips nothing] → `photograph` already filters `captured_at=captured_at`, so all rows sharing the exact same `captured_at` are evaluated together as one photograph before moving strictly earlier (`<`).
- [PostgreSQL query plan for `distinct()[:2]` on `ingestion_run_id`] → Bounded by the single run's rows (~500–1,000 rows) via FK index; verified read-only post-deploy with `EXPLAIN (ANALYZE, BUFFERS)`.
- [Zero-row rollback] → Pure Python change; rolling back to `v0.1.0-rc.60` requires no DB rollback.
