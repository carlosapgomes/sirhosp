# release-image-hospital-deploy Specification

## Purpose

Define validated, immutable GitHub release publication and reproducible hospital
deployment from exact GHCR image tags using a standalone Docker Compose file.

## Requirements

### Requirement: Validated tags produce immutable releases and GHCR images

The system SHALL build and publish the Dockerfile `prod` target from an exact
existing Git tag only after the official quality gate succeeds. It SHALL verify
immutable-release protection through a dedicated repository secret, attach the
hospital Compose and the version-specific upgrade runbook to a draft, and
publish that release under GitHub immutable release protection.

#### Scenario: Stable release is requested

- **WHEN** an operator dispatches the workflow for an exact tag as stable
- **THEN** the workflow resolves and validates the exact tag commit
- **AND** runs `./scripts/test-in-container.sh quality-gate`
- **AND** uses the `IMMUTABLE_RELEASES_TOKEN` repository secret to require
  immutable releases to be enabled
- **AND** requires `docs/releases/<release-tag>-upgrade.md`
- **AND** creates a draft containing `compose.hospital.yml` and that runbook
- **AND** pushes `ghcr.io/carlosapgomes/sirhosp:<release-tag>`
- **AND** updates `ghcr.io/carlosapgomes/sirhosp:latest`
- **AND** does not update the `prerelease` channel
- **AND** publishes and verifies an immutable GitHub release

#### Scenario: Prerelease is requested

- **WHEN** an operator dispatches the workflow for an exact tag as prerelease
- **THEN** the workflow performs the same validation and draft-first sequence
- **AND** pushes `ghcr.io/carlosapgomes/sirhosp:<prerelease-tag>`
- **AND** updates `ghcr.io/carlosapgomes/sirhosp:prerelease`
- **AND** does not update `latest`
- **AND** publishes and verifies an immutable GitHub prerelease

#### Scenario: Validation fails

- **WHEN** the exact tag fails the official quality gate
- **THEN** no draft release is created
- **AND** no image tag is pushed
- **AND** no hospital Compose or upgrade runbook is attached by that workflow
  run

#### Scenario: Version-specific upgrade runbook is absent

- **WHEN** the exact tag has no `docs/releases/<release-tag>-upgrade.md`
- **THEN** the workflow stops before creating a draft
- **AND** it does not publish an image or partial release

#### Scenario: Exact image tag already exists

- **WHEN** the requested exact GHCR image tag already resolves
- **THEN** the workflow stops before creating a draft
- **AND** it does not overwrite the exact image, release or Compose asset
- **AND** the operator must use a new release tag

### Requirement: Hospital deployment uses one standalone Compose

The system SHALL provide one Compose file that runs the hospital production
stack from an exact GHCR release image without repository source files or local
image builds. The Compose contract MUST pass the explicitly declared statistics
activation boundary and bounded finalization window to the adaptive census
orchestrator without making them required for inert deployments.

#### Scenario: Operator selects an exact version

- **WHEN** an operator sets `SIRHOSP_VERSION` to a release or prerelease tag
- **AND** runs `docker compose pull`
- **THEN** every Django service resolves to that same GHCR image tag
- **AND** no service has a `build` section

#### Scenario: Required configuration is absent

- **WHEN** a required production secret or `SIRHOSP_VERSION` is absent
- **THEN** Compose interpolation fails before application containers are created
- **AND** the versioned Compose file contains no credential value

#### Scenario: Statistics activation is undeclared

- **WHEN** `STATISTICS_ACTIVATION_DATE` is absent from the host environment
- **THEN** the Compose configuration remains valid
- **AND** the adaptive orchestrator receives an empty fail-closed boundary
- **AND** no statistical date is materialized

#### Scenario: Statistics activation is declared

- **WHEN** a validated activation boundary and bounded lookback are declared
- **THEN** a newly created `census_orchestrator` receives both values explicitly
- **AND** other credentials remain scoped by the existing Compose environment
  contract

#### Scenario: Hospital topology starts

- **WHEN** the operator starts the hospital Compose
- **THEN** PostgreSQL uses a persistent named volume
- **AND** only the web service publishes an application port on the host
- **AND** web, persistent ingestion, census orchestration and summary processing
  use the selected application image
- **AND** every Django service joins the pre-existing external
  `hospital_edge` network
- **AND** web is reachable there through the `prisma` alias while PostgreSQL
  remains restricted to the internal network
- **AND** the topology does not bundle Tailscale or Cloudflared containers

### Requirement: Each release distributes its matching deployment assets

The system SHALL attach `compose.hospital.yml`, the version-specific upgrade
runbook, the exit-reconciliation scheduler, every supported systemd unit, and
the daily-statistics activation preflight while the GitHub release or
prerelease is still a draft. It MUST verify every required file before creating
the draft and SHALL make no asset mutation after publication.

#### Scenario: Operator installs without repository checkout

- **WHEN** the release workflow finishes successfully
- **THEN** the immutable release contains `compose.hospital.yml`,
  `<release-tag>-upgrade.md`, the exit-reconciliation scheduler, all supported
  services and timers including both daily-statistics units, and the activation
  preflight as downloadable assets
- **AND** the operator can deploy using those files, a host-local `.env` and
  Docker Compose
- **AND** no Git clone, source bind mount or Docker build is required
- **AND** the release tag and every attached asset cannot be changed after
  publication

#### Scenario: Required runtime asset is absent

- **WHEN** the exact tag lacks the activation preflight, either daily-statistics
  unit or another required deployment asset
- **THEN** the workflow stops before creating the draft release
- **AND** it does not publish an image or a partial set of deployment assets

#### Scenario: Draft contains the complete runtime set

- **WHEN** the workflow creates the draft release
- **THEN** all required deployment assets are attached in that draft operation
- **AND** image publication occurs only after the complete draft exists
- **AND** publication does not add or replace any asset

### Requirement: Deployment procedure preserves controlled schema changes

The system SHALL document an operator-controlled sequence for backup, image
pull, migration, preflight, human acceptance, isolated adaptive activation,
verification and rollback.

#### Scenario: Operator deploys a new release

- **WHEN** a new exact release tag is selected
- **THEN** the documented sequence validates Compose configuration
- **AND** creates a PostgreSQL backup before migration
- **AND** runs migration as a one-shot container from the selected image
- **AND** recreates application services without activating statistics
- **AND** preserves the running orchestrator hourly and D-1 cadence evidence
  until the read-only preflight is collected
- **AND** verifies container and HTTP health

#### Scenario: Operator activates adaptive statistics

- **WHEN** the immutable assets are installed, the preflight passes and a human
  explicitly accepts activation
- **THEN** the documented sequence recreates only `census_orchestrator`
- **AND** verifies the configured activation boundary without printing secrets
- **AND** leaves the hourly, D-1 and daily-statistics timers disabled and
  inactive

#### Scenario: Operator returns to an earlier application release

- **WHEN** the operator selects the previous exact tag
- **THEN** the documented sequence pulls and recreates that exact image
- **AND** warns that an incompatible schema downgrade requires coordinated
  database restoration rather than an automatic reverse migration
- **AND** preserves already materialized statistics unless a separately
  authorized database restore is required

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
