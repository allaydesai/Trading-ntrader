## MODIFIED Requirements

### Requirement: Each daily bar is keyed by its trading-session date
The system SHALL key every label row by the session date its daily bar belongs to, read from
the bar's stamp on the New York wall clock. A bar stamped at its session close, 16:00 or 17:00
New York, SHALL be its own session date; this is how the importers stamp daily bars. A bar
stamped at 00:00 New York (catalogs imported before close stamps) SHALL be its own session
date. A bar stamped at a 17:00 New York session open SHALL be the next calendar day's session,
so a Sunday stamp is Monday. A 17:00 series SHALL be read as session closes when it has a
Friday stamp and no Sunday stamp, and as session opens when it has a Sunday stamp and no
Friday stamp; one with both, with neither, or with a Saturday stamp SHALL be refused. CME
Globex opens ES and NQ at 18:00 New York, after the 17:00-18:00 maintenance break; a bar
stamped at 18:00 New York SHALL be refused like any other unsupported stamp, since no importer
writes it. A series SHALL use one convention. Any other stamp, a 00:00 or 16:00 stamp on a
Saturday or Sunday, or a series mixing conventions SHALL be refused with
`unsupported_session_stamp` and nothing written. Out-of-session bars are not dropped or
remapped: the calendar is for exchange references (ETFs, CME futures), and FX keeps its own
trade-day rule and has no calendar. ES and NQ SHALL each get their own versions in
`firstrate-futures`, never SPY's labels.

#### Scenario: close-stamped equity and futures bars
- **WHEN** SPY daily bars are stamped at 16:00 New York and ES daily bars at 17:00 New York,
  Monday to Friday
- **THEN** each bar is keyed to its own date

#### Scenario: 17:00 session stamp across daylight saving
- **WHEN** a series is stamped at 17:00 New York, including Sunday 2024-03-10 at 21:00 UTC
  after the spring change, and has no Friday stamp
- **THEN** each bar is keyed to the next day, and the Sunday bar to Monday 2024-03-11

#### Scenario: ambiguous 17:00 series
- **WHEN** a 17:00 New York series has only Monday to Thursday stamps
- **THEN** the build is refused with `unsupported_session_stamp`

#### Scenario: unknown stamp
- **WHEN** a daily series is stamped at 10:00 New York, or at the 18:00 New York Globex open
- **THEN** the build is refused with `unsupported_session_stamp` naming the stamp

#### Scenario: ES and NQ build
- **WHEN** `build_regime_calendar` runs for `ES` and for `NQ` in `firstrate-futures`
- **THEN** each gets ground-truth version 1 and detector version 1 of the default
  definitions, one row per session from 2008-01-02, and SPY's stored rows are unchanged
