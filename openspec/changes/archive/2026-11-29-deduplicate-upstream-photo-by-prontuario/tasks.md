# Tasks

## Slices

- S1 — Deduplicação determinística por prontuário na foto upstream, testes e
  documentação v1.2 — Contract: `slices/slice-001-photo-prontuario-dedup.md`
  (tasks 1.1–1.4)
- Final gate (item 2.1) é dever do controller após todos os slices aceitos,
  conforme `AGENTS.md` §12 — não é slice de worker.

## 1. Upstream photo deduplication (v1.2)

Slice: S1 — Contract: `slices/slice-001-photo-prontuario-dedup.md`

- [x] 1.1 Implement pure deterministic deduplication by `prontuario.strip()` in
      `apps/upstream_api/photo.py` using the approved precedence order (`occupied`,
      latest `source_movement_at`, latest `source_admission_at`, non-empty `leito`,
      non-empty `especialidade`, greatest `pk`), preserving D10 blank-name
      fail-closed validation before deduplication, stable wire ordering after
      deduplication, and sanitized aggregate-only `INFO` logging when rows are
      collapsed
- [x] 1.2 Add unit tests in `tests/unit/test_upstream_api_photo_query.py`
      covering exact duplicates, same-bed divergent `source_admission_at`,
      different-bed divergent `source_movement_at`, timestamp ties resolved by
      `bed_status`/`leito`/`especialidade`/`pk`, divergent non-empty `nome`
      (Option A), D10 blank-name precedence over duplicates, and untouched
      `CensusSnapshot` persistence, and verify with
      `./scripts/test-in-container.sh unit`
- [x] 1.3 Update `tests/integration/test_upstream_api_photo_http.py`
      (replacing the legacy duplicate-emission assertion with v1.2 uniqueness,
      stable repeat-poll payload, unchanged JSON key set, and PHI-free aggregate
      deduplication log assertions) and verify with
      `./scripts/test-in-container.sh integration`
- [x] 1.4 Update `docs/upstream-api.md` (Section 4 / 4.2) to document v1.2
      `prontuario` uniqueness and the deterministic tie-break contract, and verify
      `./scripts/markdown-lint.sh` passes on all touched `.md` files

## 2. Final integration gate

Item 2.1 → controller final gate (`AGENTS.md` §12), executado pelo controller
após todos os slices aceitos.

- [x] 2.1 Run `./scripts/test-in-container.sh quality-gate` plus
      `./scripts/test-in-container.sh integration` and `./scripts/markdown-lint.sh`
      on the final state and verify all pass with no pending human decision
