# Proposal: Harden Daily Statistics Events and Census Integrity

## Why

A cross-audit between the hospital SAME/nursing ledger and the PRISMA daily
statistics report for October 2026 (`Sala Vermelha Adulto`) uncovered three
deterministic PRISMA defects that erode operational trust for hospital
management, quality, and medical-records teams:

1. **Lost origin exits and unidentified-origin arrivals on transient gaps:**
   when a patient disappears for one intermediate census photograph during an
   intra-hospital transfer, the origin sector loses its exit event and the
   destination receives an entry with unidentified origin.
2. **Whole-day suppression from transient intra-scrape duplicates:** because
   AGHUSE census scraping spans multiple sectors over ~10–15 minutes, a
   patient transferred mid-scrape appears in two sectors in the same run
   (observed on 100% of the 31 October days). Today, `events.py` permanently
   taints that record for the remainder of the day, silently suppressing valid
   entries and exits while `DailyStatisticsPatient` still counts the patient
   at closing — breaking sector balance (`opening + entries - exits != closing`).
3. **Anomalously inflated midnight-crossing census photographs:** 4 October
   runs crossing local midnight returned +101 to +188 extra rows above the
   recent baseline (including one run with +44 historical occupied rows from
   April–September), passing the `>= 40 sectors` completeness gate and
   generating phantom same-day entries and exits.

## What Changes

- Preserve the last unambiguous official sector (`resolved_origins`) across
  transient 1-photograph gaps so reappearances in a different sector emit a
  single complete `internal_transfer(origin, destination)` and reappearances in
  the same sector emit no phantom event.
- Scope `ambiguous_patient_identity` suppression to the ambiguous photograph
  itself instead of poisoning all subsequent photographs of the day, keeping the
  explicit quality warning and failing closed when the closing photograph is
  ambiguous.
- Add a deterministic row-count inflation anomaly guard against the rolling
  accepted baseline at both census extraction (`extract_census`) and
  daily-statistics photograph acceptance (`selection.py` and `events.py`).

### Non-goals

- Changing AGHUSE scraping cadence or making AGHUSE scraping atomic.
- Populating `DEFAULT_ORIGIN_POLICY` or ingesting non-inpatient emergency
  deaths (`Óbito -24h` without formal admission).
- Changing the statistical day closing window (`20:00–23:59` vs civil `23:59`).
- Automatic backfill or automatic re-materialization of historical reports
  (explicit single-date re-materialization remains operator-controlled).

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `daily-statistics-reporting`: preserve `resolved_origins` across transient
  gaps, scope `ambiguous_patient_identity` suppression per photograph while
  preserving sector balance, and reject anomalously inflated census
  photographs during acceptance.
- `census-extraction-completeness`: reject census extractions whose row count
  exceeds the recent accepted baseline by more than the configured dual
  threshold before persisting `CensusSnapshot` rows.

## Impact

- **Affected code:** `apps/statistics_reports/events.py`,
  `apps/statistics_reports/selection.py`, `apps/census/services.py`,
  `apps/census/management/commands/extract_census.py`, and their unit/integration
  tests (`tests/integration/test_daily_statistics_entries.py`,
  `tests/integration/test_daily_statistics_exits.py`, and census completeness
  tests).
- **Database & operations:** no schema migrations, no new background workers,
  and no changes to Phase-1 monolithic deployment.
- **Risks & mitigations:** false-positive rejection of legitimate census growth
  is mitigated by a rolling median baseline over the last 10 accepted runs, a
  conservative dual threshold (`> +12%` AND `> +80` rows), and cold-start
  pass-through when fewer than 3 baseline runs exist. Two existing integration
  tests in `tests/integration/test_daily_statistics_entries.py` assert the old
  chain-wide taint behavior and will be updated to match the scoped contract.
