# Spec Delta

## ADDED Requirements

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
