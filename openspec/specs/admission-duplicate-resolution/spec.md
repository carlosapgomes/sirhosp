# admission-duplicate-resolution Specification

## Purpose

Keep one canonical admission per real episode even when the source system reissues or mutates external keys: aliases and source-confirmed merges fold duplicates into a single canonical row with append-only operation audit and sanctioned rollback.

## Requirements

### Requirement: Admission identity survives external key changes

The system SHALL preserve every observed external admission key as an alias of
one canonical admission and MUST treat the external key as one matching signal,
not as the clinical identity by itself.

#### Scenario: Existing episode receives a new source key

- **WHEN** an admissions snapshot contains a new source key for the same
  uniquely identified patient episode
- **THEN** the existing canonical admission is updated
- **AND** the new key is stored as an alias
- **AND** no second admission is created

#### Scenario: Alias is observed again

- **WHEN** a later snapshot uses a previously stored alias
- **THEN** the canonical admission is reused idempotently

### Requirement: Open-to-closed transition reuses the canonical episode

An incoming closed snapshot SHALL update a compatible open admission even when
the source key changed, provided the episode match is unique.

#### Scenario: Changed key closes one open episode

- **WHEN** one patient has exactly one compatible open admission
- **AND** the source returns the same episode with a different key and an end
  datetime
- **THEN** the system updates the existing admission with the end datetime
- **AND** stores the different key as an alias

#### Scenario: Same-day ambiguity prevents automatic transition

- **WHEN** multiple admissions could represent the incoming closed episode
- **THEN** none is closed or merged automatically
- **AND** the conflict is exposed for review

### Requirement: Automatic merge requires authoritative episode confirmation

The system MUST merge an open/closed pair automatically only after a fresh
source admissions snapshot confirms that exactly one source episode exists for
the relevant patient and local admission date.

#### Scenario: Source confirms one episode

- **WHEN** local data contains an open/closed candidate pair
- **AND** a fresh source snapshot confirms exactly one episode on that date
- **THEN** the pair is eligible for automatic merge

#### Scenario: Source confirms multiple episodes

- **WHEN** the source snapshot contains two or more episodes on the date
- **THEN** no automatic merge occurs
- **AND** the case requires manual review

#### Scenario: Source confirmation fails

- **WHEN** source synchronization times out, fails or returns an invalid empty
  snapshot
- **THEN** no automatic merge occurs
- **AND** existing retry semantics remain in force

### Requirement: Merge preserves the oldest canonical record and all relations

A confirmed merge SHALL keep the oldest Admission primary key, repoint every
supported relation, preserve all external keys as aliases and mark the other
record as merged rather than deleting it.

#### Scenario: Confirmed duplicate is merged

- **WHEN** an eligible open/closed pair is applied
- **THEN** the oldest Admission remains canonical
- **AND** its final period contains the authoritative start and exit values
- **AND** related clinical events, movements, summaries and other inventoried
  foreign keys refer to the canonical admission
- **AND** the other admission references the canonical row through `merged_into`

#### Scenario: Merged record is hidden clinically

- **WHEN** a normal clinical query or patient-facing view lists admissions
- **THEN** merged records are excluded
- **AND** the canonical admission appears only once

#### Scenario: Administrator inspects merge history

- **WHEN** an authorized administrator opens the merged record
- **THEN** the record remains visible as merged
- **AND** identifies its canonical `merged_into` target and audit operation

### Requirement: Admission merge is audited and reversible

Every merge MUST create an indefinite audit record sufficient to restore prior
field values and relation ownership without relying only on a database backup.

#### Scenario: Merge audit is recorded

- **WHEN** a merge succeeds
- **THEN** one operation identifier records canonical and merged admissions,
  prior field values, moved relation counts, source confirmation and timestamp
- **AND** no patient name, record number or clinical text enters logs

#### Scenario: Rollback is requested

- **WHEN** an authorized operator selects a reversible merge operation
- **THEN** the system validates that no incompatible later mutation blocks
  rollback
- **AND** restores the recorded admissions and relations atomically

#### Scenario: Later mutation makes rollback unsafe

- **WHEN** current state no longer matches the post-merge audit boundary
- **THEN** rollback fails before mutation
- **AND** reports an aggregate-safe conflict

### Requirement: Targeted remediation confirms the exact pair without ingestion

Targeted stale-pair remediation SHALL confirm the source patient and relevant
local admission date through a fresh, complete source read, without persisting
an admissions snapshot or scheduling ingestion follow-ups. Source observation
alone MUST NOT alter admissions, cases, evidence or their timestamps.

#### Scenario: Confirmation succeeds without database writes

- **WHEN** an operator explicitly requests source confirmation for a bounded
  set of locally eligible pairs
- **THEN** the system checks the patient's source history without creating or
  updating clinical records or ingestion runs
- **AND** no demographics, full-sync or summary job is enqueued

#### Scenario: A successful patient query does not confirm the pair

- **WHEN** a query succeeds but cannot identify the patient or relevant
  episode conclusively
- **THEN** the pair is refused with a sanitized reason
- **AND** neither query success nor a local `conclusive_no_exit` authorizes
  its merge

### Requirement: Targeted remediation requires complete and compatible evidence

Targeted remediation SHALL authorize a simple pair only when complete source
coverage proves exactly one closed episode on its local admission date and
its normalized period matches the local pair. It MUST refuse uncertainty in
identity, completeness, precision, period or freshness rather than infer an
exit from census absence.

#### Scenario: One compatible closed episode is confirmed

- **WHEN** a complete source read confirms one episode on the pair's local
  admission date
- **AND** the episode's normalized start equals the pair's common start and
  its explicit end equals the closed local admission's end
- **THEN** the pair may proceed to locked apply revalidation
- **AND** episodes from other dates are not used as substitutes

#### Scenario: Partial or paginated source listing cannot prove uniqueness

- **WHEN** the listing has additional pages, relevant skipped rows, or no
  reliable proof of complete coverage
- **THEN** this operation refuses the pair even if one rendered row matches
- **AND** no merge or local timestamp change occurs

#### Scenario: Source episode is absent ambiguous open or divergent

- **WHEN** the date has zero or multiple source episodes, an episode still
  open, an incompatible period or insufficient precision
- **THEN** the pair remains unchanged and the refusal reason is counted
- **AND** no missing time or discharge date is invented

#### Scenario: Old cached evidence is not reused by apply

- **WHEN** apply is requested after an earlier source-check invocation
- **THEN** the system captures fresh evidence again in the apply invocation
- **AND** evidence older than ten minutes, future-dated or preceding its
  local inspection cannot authorize a write

#### Scenario: Source access fails

- **WHEN** a candidate lookup times out or fails
- **THEN** that candidate is not merged
- **AND** systemic session, bootstrap or completeness-contract failure
  aborts the invocation without applying its batch

### Requirement: Targeted merges retain canonical ownership and private evidence

Targeted remediation SHALL use the canonical audited merge contract, retain
the oldest admission and preserve supported relations and source aliases.
Confirmation data MUST remain in authorized runtime memory; development
artifacts and command output MUST NOT disclose patient identity or raw source
content.

#### Scenario: Confirmed simple pair is merged

- **WHEN** a pair passes confirmation and locked revalidation
- **THEN** the oldest admission is canonical with the confirmed closed period
- **AND** the other row is marked merged rather than deleted
- **AND** the existing relation dispositions and alias rules remain enforced

#### Scenario: Output and errors are inspected

- **WHEN** a source check, apply or rollback emits diagnostics
- **THEN** output contains only aggregate reason counts and operation or
  batch identifiers
- **AND** no names, patient identifiers, source keys, individual admission
  dates, raw exception payloads, screenshots or source documents are emitted
