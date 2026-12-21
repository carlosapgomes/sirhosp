# Spec Delta

## ADDED Requirements

### Requirement: Stale-pair remediation selects only the simple cohort

A dedicated stale-pair operation SHALL select only canonical two-row groups
of one patient and source system, on one local admission date, with identical
known admission starts, one open and one valid closed row, and an associated
open suspicion case. Other backfill cohorts MUST NOT be applied implicitly.

#### Scenario: Simple pair is planned deterministically

- **WHEN** local data contains an eligible two-row group with an open case
- **THEN** the group is planned in deterministic oldest-pair order
- **AND** the inspected candidate count is bounded before source access

#### Scenario: Complex or unrelated data is excluded

- **WHEN** a group contains three or more canonical rows, different starts,
  two open rows, no open case or an invalid closed period
- **THEN** it is excluded from this operation
- **AND** no discharge, death or mirror-exit cohort is selected as fallback

#### Scenario: Relations prevent a safely reversible merge

- **WHEN** either row has an active clinical pending item, conflicting
  singleton or alias ownership, or unsupported relation state
- **THEN** the pair is excluded with a reason and remains unchanged
- **AND** the operation does not silently repair those relations

### Requirement: Stale-pair execution is dry-run by default and canary bounded

The dedicated operation SHALL plan without source access or database mutation
by default. Source-check and apply modes MUST be explicit and limited to at
most twenty inspected pairs. Apply requires a backup reference, label and
maintenance acknowledgment; without a validated canary reference its cap is
five.

#### Scenario: Default invocation is local and non-mutating

- **WHEN** the operator invokes the command without source-check or apply
- **THEN** it prints aggregate local candidate and exclusion counts
- **AND** performs no source login, database writes or job scheduling

#### Scenario: Invalid authorization arguments are refused early

- **WHEN** source access has no positive limit, apply lacks required
  references, incompatible modes are combined, or the limit exceeds its cap
- **THEN** the command fails before source access and mutation

#### Scenario: Later batch references this operation's validated canary

- **WHEN** apply requests more than five and at most twenty inspected pairs
- **THEN** it requires an explicit operator-attested reference to an intact,
  non-reverted 1–5 item canary of this operation
- **AND** an unrelated historical batch cannot authorize the larger limit
- **AND** stale-pair batches do not raise the historical backfill's own cap

#### Scenario: Some inspected candidates are refused

- **WHEN** source checks refuse part of the bounded selection
- **THEN** only the confirmed eligible subset can enter apply
- **AND** the command does not inspect replacements beyond the requested
  candidate limit
- **AND** zero eligible pairs creates no successful canary audit

### Requirement: Stale-pair apply revalidates before one atomic batch

Targeted apply SHALL serialize competing invocations and require a coordinated
writer maintenance window. It MUST read the source outside clinical
transactions, then lock and revalidate all selected local state and evidence
freshness before applying the eligible subset as one atomic batch.

#### Scenario: Another remediation invocation owns the lock

- **WHEN** an invocation cannot acquire its operation coordination lock
- **THEN** it refuses without unbounded waiting or starting another capture

#### Scenario: Active work or local drift invalidates the plan

- **WHEN** equivalent ingestion work is active, local cohort state changes,
  or confirmation expires before apply
- **THEN** affected preconditions prevent the write
- **AND** drift discovered during locked batch revalidation aborts the
  entire batch with zero committed merges

#### Scenario: A batch item fails after another item has started

- **WHEN** a merge or case transition fails inside an applied batch
- **THEN** every item in that batch is rolled back transactionally
- **AND** no partial batch or success audit is committed

### Requirement: Stale-pair batches use identifiable reversible audit

Each applied stale-pair batch SHALL identify its operation kind, ordered merge
operations, backup and operator references in existing audit payloads.
Existing operation and batch rollback MUST include associated suspicion-case
transitions and remain all-or-nothing on incompatible later mutation.

#### Scenario: Batch succeeds and is rolled back

- **WHEN** a batch succeeds and its complete post-state remains compatible
- **THEN** rollback by its batch UUID reverses merges and recorded case
  transitions in reverse item order atomically
- **AND** the original audit and sanctioned rollback marks are retained

#### Scenario: Later mutation blocks rollback

- **WHEN** a recorded admission, transferred relation or suspicion case no
  longer matches the operation's rollback preconditions
- **THEN** rollback refuses with a sanitized conflict
- **AND** no subset of the batch is reversed

#### Scenario: Existing historical backfill remains compatible

- **WHEN** an older audit lacks stale-pair case-transition metadata
- **THEN** its existing interpretation and rollback behavior are preserved
- **AND** the new command does not weaken freshness rules in the general
  backfill planner

### Requirement: Stale-pair production execution requires a separate decision

Implementation of stale-pair remediation MUST NOT execute production source
checks or apply. The operational runbook SHALL require an authorized window,
verified backup, writer coordination, canary validation and a checkpoint
between later batches; completion MUST NOT imply that all backlog or the
global health alarm has been cleared.

#### Scenario: Implementation and gates complete

- **WHEN** code, synthetic tests and runbook are accepted
- **THEN** no production pair has been queried or changed by that workflow
- **AND** source verification and apply remain separately authorized

#### Scenario: Production canary is inspected

- **WHEN** an operator authorizes a canary of up to five pairs
- **THEN** its evidence checks canonical uniqueness, relation preservation,
  case completion and audit before any larger batch
- **AND** summary generation remains a separately authorized later operation
