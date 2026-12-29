# Spec Delta

## ADDED Requirements

### Requirement: Latest accepted census resolution avoids full-history scans

When resolving the latest accepted census photograph for `Gestão de Leitos`, the system SHALL iterate backward over snapshot capture timestamps using indexed lookup instead of aggregating across the full ingestion-run or snapshot history, while preserving all completeness, single-run provenance, succeeded-run, persistence-failure, and single-instant acceptance invariants.

#### Scenario: Latest photograph is accepted on first lookup

- **WHEN** the most recent snapshot capture instant satisfies sector completeness, unique succeeded `census_extraction` run provenance, no failed `census_persistence` stage metric, and a single capture instant for that run
- **THEN** the portal selects that photograph directly without aggregating older ingestion runs or historical snapshots

#### Scenario: Invalid latest photograph falls back to previous accepted photograph

- **WHEN** the most recent snapshot capture instant is incomplete, has mixed or missing run provenance, belongs to a run with failed `census_persistence`, belongs to a non-succeeded or wrong-intent run, or spans multiple capture instants
- **THEN** the system rejects that instant and seeks backward to the next earlier capture instant until an accepted photograph is found

#### Scenario: No accepted photograph exists

- **WHEN** no capture instant in the snapshot history satisfies all acceptance invariants
- **THEN** the resolution returns unavailable and the portal displays its explicit empty/unavailable state without substituting unaccepted runs
