# Spec Delta: census-extraction-completeness

## ADDED Requirements

### Requirement: Census extraction rejects anomalously inflated snapshots

The system SHALL reject a census extraction before persisting `CensusSnapshot`
rows when its parsed row count exceeds the recent accepted census baseline by
more than the configured dual anomaly threshold, marking the `IngestionRun` as
`failed` with aggregate-safe stage metrics.

#### Scenario: Anomalously inflated extraction is rejected before persistence

- **WHEN** `extract_census` parses a census CSV whose `row_count` exceeds the
  median of recent accepted census runs by both more than 12% and more than 80
  rows
- **THEN** the extraction is rejected as `failed` with `failure_reason`
  `"invalid_payload"`
- **AND** zero `CensusSnapshot` rows from that extraction are persisted
- **AND** stage metrics record aggregate `row_count`,
  `baseline_median_row_count`, `inflation_ratio`, `crossed_local_midnight`, and
  `anomaly_status` without patient-identifying data

#### Scenario: Normal extraction within threshold or cold start is accepted

- **WHEN** `extract_census` parses a census CSV within the anomaly threshold
  or fewer than 3 prior accepted census runs exist for the baseline
- **THEN** the anomaly guard accepts the extraction for persistence
- **AND** the acceptance metrics contain only aggregate operational counters
