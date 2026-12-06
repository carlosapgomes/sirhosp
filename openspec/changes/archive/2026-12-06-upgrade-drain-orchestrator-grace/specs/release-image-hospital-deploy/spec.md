# Spec Delta

## ADDED Requirements

### Requirement: Upgrade pauses producers without stranding an in-flight census cycle

The documented upgrade procedure SHALL stop the census orchestrator with an
explicit stop timeout consistent with the service's declared grace period,
SHALL wait until no ingestion run is queued or running and no census batch is
running before taking the pre-upgrade backup, and SHALL define an explicit,
bounded fallback when a `running` run without worker heartbeat blocks that
drain: inspect the candidates with the stale-run recovery command in dry-run
mode, apply it with its documented default limits only when the candidate set
is exactly the run(s) orphaned by the pause (acknowledging the 120-minute
default age threshold for `census_extraction`), and record the recovered run
identifiers in the release evidence pack. An upgrade MUST NOT be reported as
complete while a run orphaned by the pause remains unaddressed.

#### Scenario: Drain completes after the in-flight cycle finishes

- **WHEN** the orchestrator is stopped with the explicit timeout during a
  cycle
- **THEN** the cycle finishes and the queue drains to zero queued and zero
  running runs
- **AND** the backup proceeds without any manual recovery

#### Scenario: Orphaned run blocks the drain

- **WHEN** the drain keeps reporting a `running` run with no worker heartbeat
  after the service grace period has elapsed and the run reaches the documented
  stale age limit for its intent (120 minutes for `census_extraction` under
  default limits)
- **THEN** the operator runs the stale-run recovery in dry-run mode and
  applies it with the documented default limits
- **AND** the recovered run identifier and the recovery outcome are recorded
  in the release evidence pack before the upgrade proceeds

#### Scenario: Dry-run reports unexpected candidates

- **WHEN** the dry-run lists candidates other than the run(s) orphaned by the
  pause
- **THEN** the upgrade stops for a human decision instead of applying the
  recovery
