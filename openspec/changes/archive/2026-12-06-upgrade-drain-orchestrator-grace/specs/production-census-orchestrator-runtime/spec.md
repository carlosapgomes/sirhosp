# Spec Delta

## ADDED Requirements

### Requirement: Orchestrator shutdown lets the in-flight cycle finish

The production `census_orchestrator` service SHALL be stopped with a grace
period long enough to cover one in-flight orchestrator iteration (census
extraction plus snapshot processing), so that a stop request received during a
cycle results in that cycle completing and the loop exiting cleanly, instead of
the extraction being killed and its run left `running` without a worker. The
grace period MUST be declared in the deployment asset itself (with compatible
`TimeoutStopSec` when managed by systemd) and MUST be at least twice the
worst-case cycle duration observed in production (currently calibrated at 30
minutes minimum). When no cycle is in progress or between pre-cycle recovery
steps, the loop MUST honor the stop signal promptly without sleeping through a
full idle or failure-backoff interval and without starting a new census cycle.
A cycle that exceeds the grace period and is killed remains an orphan handled
by the stale-run recovery capability; it MUST NOT be treated as completed.

#### Scenario: Stop requested during a census extraction

- **WHEN** the orchestrator service receives a stop request while a census
  extraction cycle is in progress
- **THEN** the container is given the configured grace period to exit
- **AND** the in-flight cycle completes and its run reaches a terminal state
  before the loop exits

#### Scenario: Stop requested while idle or in failure backoff

- **WHEN** the orchestrator service receives a stop request while sleeping in
  the normal idle interval or in `failure_backoff`
- **THEN** the sleep is interrupted promptly and the loop exits without waiting
  for the remaining sleep interval or the full grace period

#### Scenario: Stop requested during pre-cycle recovery

- **WHEN** the orchestrator service receives a stop request while D-1 or
  intraday hourly exit recovery is executing in the current iteration
- **THEN** the in-progress recovery step finishes and the loop exits without
  starting a new census extraction cycle

#### Scenario: Cycle exceeds the grace period

- **WHEN** an in-flight cycle has not finished when the grace period elapses
- **THEN** the container is killed and the affected run remains `running`
  without heartbeat until the documented stale-run recovery classifies it as
  stale

#### Scenario: Deployment asset omits the grace period or systemd timeout conflicts

- **WHEN** the production Compose asset for the orchestrator does not declare
  the grace period explicitly or `sirhosp-census-orchestrator.service` declares
  `TimeoutStopSec` smaller than that grace period
- **THEN** the deployment wiring verification fails
