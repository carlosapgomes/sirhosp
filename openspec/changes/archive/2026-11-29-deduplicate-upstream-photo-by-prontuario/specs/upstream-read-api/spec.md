# Spec Delta: upstream-read-api

## MODIFIED Requirements

### Requirement: Current inpatients photo lists patients of the latest cycle

`GET /api/v1/inpatients/current` SHALL return `{captured_at, cycle_seq,
row_count, patients}` for the latest eligible cycle. Runs order by minimum row
`captured_at` descending, then run primary key descending. It lists patient
rows only (non-empty `prontuario`), deduplicated so each `prontuario` appears
at most once; surviving rows order by `setor`, `setor_codigo`, `leito`,
`prontuario`, then row primary key ascending. `captured_at` and `cycle_seq`
identify the photo for consumer deduplication.

#### Scenario: Consumer polls the current photo

- **WHEN** an authenticated client calls `GET /api/v1/inpatients/current`
- **THEN** the system responds `200` with the photo `captured_at`, `cycle_seq`,
  a `row_count` equal to the number of returned deduplicated patients, and at
  most one entry per `prontuario` of the latest completed cycle

#### Scenario: Consumer re-polls an unchanged photo

- **WHEN** an authenticated client polls again before a new cycle completes
- **THEN** the system responds `200` with the same `captured_at`, `cycle_seq`
  and an identical payload

#### Scenario: Runs sharing a capture timestamp resolve deterministically

- **WHEN** two completed runs share one `captured_at`
- **THEN** the system serves the run with the greater primary key and
  never mixes rows from both

#### Scenario: Capture order wins over finish order

- **WHEN** one run captured earlier but finished later than another run
- **THEN** the system serves the run with the greater minimum row
  `captured_at`, ignoring `finished_at`

#### Scenario: Duplicate row keys order by primary key

- **WHEN** two rows share `setor`, `setor_codigo`, `leito` and `prontuario`
  with equal status, timestamps and completeness
- **THEN** the photo collapses them to the single row with the greater primary
  key, stably across polls

## ADDED Requirements

### Requirement: Current inpatients photo deduplicates by prontuario deterministically

When a cycle has multiple rows sharing `prontuario.strip()`,
`GET /api/v1/inpatients/current` SHALL emit one entry per `prontuario` without
mutating `CensusSnapshot`. The winner MUST maximize, in strict order:
`bed_status == "occupied"`, newest `source_movement_at`, newest
`source_admission_at`, non-empty `leito`, non-empty `especialidade`, and
greatest `pk`. Blank-name validation MUST run on all raw rows before
deduplication; divergent non-empty names use the same rule.

#### Scenario: Same bed with divergent source_admission_at resolves to newest admission

- **WHEN** a completed cycle contains two occupied rows for the same
  `prontuario` and `(setor_codigo, setor, leito)` with equal or absent
  `source_movement_at` and different `source_admission_at` values
- **THEN** the photo emits one entry for that `prontuario` carrying the greater
  `source_admission_at`
- **AND** `row_count` equals the deduplicated patient count

#### Scenario: Distinct beds from an in-scan transfer resolve to newest movement

- **WHEN** a completed cycle contains two occupied rows for the same
  `prontuario` in different `(setor_codigo, setor, leito)` positions with
  different `source_movement_at` values
- **THEN** the photo emits one entry for that `prontuario` carrying the row
  with the greater `source_movement_at`

#### Scenario: Equal timestamps tie-break by occupied status, completeness and primary key

- **WHEN** a completed cycle contains multiple rows for the same `prontuario`
  with equal or absent `source_movement_at` and `source_admission_at`
- **THEN** an `occupied` row beats non-occupied statuses; among ties, non-empty
  `leito`, then non-empty `especialidade`, then the greater row primary key
  wins deterministically across repeated polls

#### Scenario: Divergent non-empty names still collapse to one entry

- **WHEN** a completed cycle contains two rows with the same `prontuario` and
  different non-empty `nome` values
- **THEN** the photo responds `200` and emits one entry chosen by the
  deterministic precedence rule

#### Scenario: Blank name still fails the whole photo before deduplication

- **WHEN** a completed cycle contains a valid row and a blank-name row for the
  same `prontuario`
- **THEN** the photo endpoint responds `500` with error code `internal_error`

### Requirement: Photo deduplication records aggregate-only observability

When deduplication collapses one or more rows in a served photo, the API
application logger SHALL emit a sanitized aggregate record containing only
integer counters (`cycle_seq`, `raw_rows`, `unique_rows`, `dropped_total`,
`dropped_same_bed`, `dropped_different_bed`, `dropped_divergent_name`). The
record MUST NOT contain patient names, `prontuario` values, bed labels, sector
names or timestamps, and the JSON response envelope SHALL remain unchanged.

#### Scenario: Deduplication emits sanitized aggregate counters only

- **WHEN** a served photo collapses duplicate rows for one or more `prontuario`
  values
- **THEN** the `apps.upstream_api` logger records only `cycle_seq` and the
  aggregate integer counters with no `prontuario`, `nome` or `leito`
- **AND** the JSON response keeps only `captured_at`, `cycle_seq`, `row_count`
  and `patients`
