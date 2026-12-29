# Tasks

## 1. Index-backed census resolution and regression tests

- [x] 1.1 Replace the full-history `GROUP BY` query in `_resolve_latest_accepted_census()` (`apps/bed_management/available_beds.py`) with the backward `census_captured_idx` seek described in `design.md` (preserving completeness, unique run provenance, `intent="census_extraction"`, `status="succeeded"`, no failed `census_persistence` stage metric, and single capture instant per run), and verify with `uv run pytest -q tests/integration/test_bed_management_available_beds.py` inside the container (or `./scripts/test-in-container.sh integration`).
- [x] 1.2 Add integration tests in `tests/integration/test_bed_management_available_beds.py` covering happy-path resolution, fallback when the latest snapshot is incomplete, mixed/null provenance, failed `census_persistence`, non-succeeded or wrong-intent run, multi-instant run, and returning `None` when no accepted photograph exists; plus a `CaptureQueriesContext` assertion ensuring `_resolve_latest_accepted_census()` executes no `GROUP BY` over `ingestion_ingestionrun` and runs in bounded constant queries on the happy path. Verify all tests pass with `./scripts/test-in-container.sh integration`.

## 2. Official Quality Gates

- [x] 2.1 Run `./scripts/test-in-container.sh quality-gate` and confirm exit code 0 (check + unit + lint + typecheck).
- [x] 2.2 Run `./scripts/test-in-container.sh integration` and confirm exit code 0.
- [x] 2.3 Run `uv run lint-imports` and confirm exit code 0 (no architectural boundary violations).
- [x] 2.4 Run `./scripts/markdown-lint.sh` and confirm exit code 0.

## Workflow follow-up

- Optionally run the same read-only timing script and `EXPLAIN (ANALYZE, BUFFERS)` check on production (`eon`) after deploying the release image to confirm latency dropped from ~5–7 s to < 100 ms.
- Archive the change (`openspec archive optimize-bed-management-census-resolution`) and sync delta specs to `openspec/specs/bed-management-portal/spec.md` once explicitly authorized.
