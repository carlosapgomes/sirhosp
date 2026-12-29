# bed-management-portal Specification

## Purpose

Provide an authenticated Bed Management portal (`Gestão de Leitos`) in Prisma aggregating unoccupied beds from the latest accepted census alongside internal transfer requests extracted from the legacy system, with `Materno-Infantil` vs `Adulto` modes, audited local status management, and `RESERVA INTERNA` room-gender bed suggestions.

## Requirements

### Requirement: Bed management page navigation and access control

The portal SHALL expose a `Gestão de Leitos` sidebar navigation item pointing to `/gestao-leitos/`. Anonymous requests SHALL be redirected to login, and authenticated users SHALL have read access to both tabs without affecting `/beds/`.

#### Scenario: Anonymous user requests the bed management page

- **WHEN** an unauthenticated user requests `/gestao-leitos/`
- **THEN** the response redirects to the login page
- **AND** no bed or transfer-request data is rendered

#### Scenario: Authenticated user accesses the sidebar item

- **WHEN** an authenticated user views the portal sidebar
- **THEN** a `Gestão de Leitos` navigation link to `/gestao-leitos/` is visible
- **AND** existing `/beds/` behavior remains unchanged

### Requirement: Mode toggle partitions Materno-Infantil and Adulto

The `Gestão de Leitos` page SHALL provide a top-level toggle switching between `Materno-Infantil` and `Adulto`, preserved across tab switches and filters. `Materno-Infantil` SHALL cover `CO`, pediatric emergency/observation/medication, `UTI-PED`, `UTI-NEO`, `UCINCA`, `UCINCO`, all of ward `3A` (code `654`), `OBST-3B`, and `ENF-4C`; all other sectors belong to `Adulto`.

#### Scenario: Available beds follow the active mode

- **WHEN** the user selects `Materno-Infantil` on the `Leitos Disponíveis` tab
- **THEN** only unoccupied beds belonging to the Materno-Infantil sector set (including all `3A` beds) are listed
- **AND** when the user switches to `Adulto`, only unoccupied beds outside that set are listed

#### Scenario: Mode selection persists across tabs and filters

- **WHEN** the user switches from `Leitos Disponíveis` to `Solicitações de Transferência Interna` or applies a filter
- **THEN** the previously selected `Materno-Infantil` or `Adulto` mode remains active

#### Scenario: Transfer request mode matches origin or destination

- **WHEN** the user selects `Materno-Infantil` on `Solicitações de Transferência Interna`
- **THEN** requests are included if either their requesting unit (origin) OR any mapped destination ward belongs to `Materno-Infantil`
- **AND** requests where neither origin nor mapped destination belongs to `Materno-Infantil` appear under `Adulto`

### Requirement: Available beds tab reflects the latest accepted census

The `Leitos Disponíveis` tab SHALL read exclusively from the latest accepted `census_extraction` run and list every non-occupied physical bed (`DESOCUPADO`/`VAZIO`, `RESERVA INTERNA` and other reservations, `LIMPEZA`, `ISOLAMENTO`) with clean unit label, naturally ordered bed code, exact source situation text, and last movement timestamp.

#### Scenario: Unoccupied beds show movement timestamp with fallback

- **WHEN** a non-occupied bed has a persisted `source_movement_at`
- **THEN** the table displays the localized date and time of last movement
- **AND** when `source_movement_at` is null, it falls back to `data_movimentacao` or `—` without fabricating a time

#### Scenario: Divergent beds are surfaced safely

- **WHEN** a bed carries divergent operational or occupied lines in the latest accepted census
- **THEN** the bed is surfaced with a divergence indicator rather than silently presenting it as unambiguously vacant

#### Scenario: Unaccepted or older census is not substituted

- **WHEN** no accepted census extraction run is available
- **THEN** the tab renders an explicit empty/unavailable state without substituting unaccepted runs

#### Scenario: Filtering available beds

- **WHEN** the user filters `Leitos Disponíveis` by situation (e.g. `RESERVA INTERNA`) or unit/ward
- **THEN** the table displays only matching non-occupied beds within the active mode

### Requirement: Systematic extraction and validation of legacy transfer requests

The system SHALL extract pending transfer requests from AGHU `Atender Solicitação de Transferência` via its `XLS (Tudo)` `.xlsx` export using the default `Pendente` filter, validating headers and paginator-to-row-count coherence before persisting. Temporary files SHALL be deleted after processing and logs SHALL contain zero PHI.

#### Scenario: Valid full extraction is persisted

- **WHEN** the extraction downloads a valid `.xlsx` whose columns and row count match the screen paginator
- **THEN** requests are parsed and reconciled in PostgreSQL using the natural key `(prontuario_normalized, requested_at, especialidade_code, acomodacao, unidade_solicitante)`
- **AND** the temporary `.xlsx` file is deleted in a `finally` block

#### Scenario: Incomplete or invalid export is rejected

- **WHEN** required columns are missing, the file is unreadable, or the exported row count does not match the paginator total
- **THEN** the extraction fails safely without transitioning any existing `pending` request to `closed_in_source`
- **AND** error output contains only fixed sanitized reasons, never patient names, records, or doctor names

#### Scenario: Extraction failure does not block census cycles

- **WHEN** transfer-request extraction fails during scheduled execution
- **THEN** the failure is logged with sanitized diagnostics
- **AND** census extraction and occupancy materialization continue unaffected

### Requirement: Reconciliation preserves local decisions and tracks legacy closures

Reconciliation SHALL create new requests as `pending`, refresh `last_seen_at` for seen requests, never overwrite a local `attended` or `cancelled` status, and automatically transition absent `pending` requests to `closed_in_source` (`Encerrada no sistema de origem`) with a system revision.

#### Scenario: Local attended or cancelled status is preserved

- **WHEN** a request locally marked `attended` or `cancelled` still appears in a subsequent legacy extraction
- **THEN** its local status and observation remain unchanged
- **AND** only `last_seen_at` is updated

#### Scenario: Absent pending request closes as source-closed

- **WHEN** a `pending` request is absent from a validated full legacy extraction
- **THEN** its status transitions to `closed_in_source`
- **AND** an append-only system revision is recorded describing the transition

#### Scenario: Seen pending request refreshes source metadata

- **WHEN** an existing `pending` request reappears in the extraction
- **THEN** its `last_seen_at` and mutable source metadata are updated without duplicating the record

### Requirement: Transfer requests tab supports pending queue and historical lookup

The `Solicitações de Transferência Interna` tab SHALL display `pending` requests by default and allow authenticated users to query historical requests (all statuses, period, unit/ward, specialty, and search), resolving specialty codes to full names via `apps.census.models.Specialty`.

#### Scenario: Default view shows pending requests

- **WHEN** an authenticated user opens the `Solicitações de Transferência Interna` tab without status filters
- **THEN** only `pending` requests matching the active mode are listed, showing specialty code and full name when available in `Specialty`

#### Scenario: Historical consultation filters past requests

- **WHEN** the user selects `Histórico` / `Todas` or filters by status (`attended`, `cancelled`, `closed_in_source`), date range, specialty, or patient
- **THEN** matching historical requests from PostgreSQL are displayed along with their current status and observation

### Requirement: Local status mutations require the Gestão de Leitos group and keep audit history

Only authenticated users who are effective members of the Django group `Gestão de Leitos` SHALL be permitted to mark a request as `Atendida` or `Cancelada`, edit its observation (destination bed or cancellation reason), or reopen it to `Pendente`. `is_staff`/`is_superuser` SHALL NOT bypass group membership. Every write SHALL append an immutable revision and perform zero write-back to AGHU.

#### Scenario: Group member marks request as attended with destination bed

- **WHEN** a member of `Gestão de Leitos` marks a `pending` request as `Atendida` with an observation
- **THEN** the request status becomes `attended` with the saved observation
- **AND** an immutable revision records the previous status, new status, observation, actor, and timestamp
- **AND** no action is sent to the legacy AGHU system

#### Scenario: Non-member or superuser outside group is denied

- **WHEN** an authenticated user not in `Gestão de Leitos` (even with `is_staff` or `is_superuser`) submits a status mutation
- **THEN** the request is rejected with HTTP 403
- **AND** no status or revision record is created

#### Scenario: Group member reopens a closed request

- **WHEN** a member of `Gestão de Leitos` reopens an `attended`, `cancelled`, or `closed_in_source` request to `pending`
- **THEN** the status updates to `pending` and an immutable revision records the reopen event and actor

### Requirement: Destination ward mapping and RESERVA INTERNA bed suggestions

The system SHALL map `(especialidade_code, acomodacao)` to one or more official destination wards via an Admin-managed `SpecialtyWardMapping` table (starting empty, populated operationally via Admin without hardcoded clinical allocation rules), and SHALL display for each pending request the list of compatible candidate beds from the latest accepted census labeled exactly `RESERVA INTERNA`.

#### Scenario: Matching RESERVA INTERNA beds are suggested

- **WHEN** a pending request maps to one or more destination wards that have unambiguous unoccupied beds labeled exactly `RESERVA INTERNA`
- **THEN** those beds are listed as candidates on the request row/card
- **AND** unoccupied beds with other labels (such as `DESOCUPADO` or `LIMPEZA`) are excluded from the suggestion list

#### Scenario: Room gender filters incompatible candidates

- **WHEN** a candidate bed shares a room whose identified current occupants all share the opposite gender of the request's `sexo`
- **THEN** that bed is excluded from compatible suggestions for that request

#### Scenario: Matching or undetermined room gender keeps candidate visible

- **WHEN** a candidate bed shares a room with same-gender occupants, OR the room is empty/individual/has undetermined occupant gender
- **THEN** the bed remains listed as a candidate
- **AND** the UI clearly distinguishes validated same-gender rooms from neutral/undetermined rooms

#### Scenario: Unmapped specialty shows explicit message

- **WHEN** a pending request has no active `SpecialtyWardMapping` entry
- **THEN** no bed is guessed as a suggestion
- **AND** the request displays an explicit notice that no destination ward mapping is configured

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
