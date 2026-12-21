# Spec Delta

## ADDED Requirements

### Requirement: Confirmed pair remediation settles its open suspicion cases

When targeted source-confirmed pair remediation produces a closed canonical
episode, it SHALL resolve open suspicion cases attached to either pair member
as `exit_confirmed` within the merge transaction. Case ownership and history
MUST be preserved; previously resolved cases and cases outside that pair MUST
remain unchanged.

#### Scenario: Open admission is the oldest canonical row

- **WHEN** confirmed remediation closes the oldest row and incorporates its
  closed duplicate
- **THEN** open cases associated with either row are resolved atomically
- **AND** their admission foreign keys remain unchanged

#### Scenario: Open admission is the newer incorporated row

- **WHEN** the open row is incorporated into an older closed canonical row
- **THEN** its open case is resolved in the same transaction
- **AND** completion does not depend on a later sweep that excludes merged
  admissions

#### Scenario: Case was previously resolved

- **WHEN** a case associated with the pair already has a resolution
- **THEN** the operation preserves its reason and timestamps
- **AND** cases of unrelated admissions are never resolved by this batch

#### Scenario: Confirmation refuses the pair

- **WHEN** fresh confirmation is missing, ambiguous or divergent
- **THEN** the case remains open without a fabricated exit or resolution

### Requirement: Pair remediation records and reverses its case transitions

Targeted remediation SHALL record each changed case's structural pre-state
and post-state in the merge audit at creation. Rollback MUST restore those
transitions together with the merge, or refuse the entire operation on drift.
This MUST NOT change the general KEEP ownership policy or resolve cases from
unrelated historical merges.

#### Scenario: Case completion is audited

- **WHEN** the targeted merge resolves a case
- **THEN** its structural before and after resolution state is recorded in
  the same operation audit
- **AND** no patient identity or clinical text is duplicated in that payload

#### Scenario: Rollback restores an unresolved case

- **WHEN** the merge and its recorded cases still match the post-state
- **THEN** rollback restores the original case state and admission relations
  atomically with the admission state
- **AND** no admission is reopened while its case falsely remains resolved

#### Scenario: Case changes or a new case appears before rollback

- **WHEN** a recorded case changes, disappears or changes ownership, or a new
  case on the pair breaks the audited boundary
- **THEN** rollback refuses without any partial reversal

#### Scenario: Normal stale detection remains unchanged

- **WHEN** census observation and confirmation run outside this targeted
  remediation
- **THEN** the existing absence, cooldown, queue and merged-row freeze rules
  remain unchanged
- **AND** this change does not redefine `conclusive_no_exit` globally
