## ADDED Requirements

### Requirement: A limit marketable at the open fills at the open
On a gap-aware venue a `LIMIT` order that was live when a bar opened and is marketable at that open
SHALL fill at the open, in full, snapped to the instrument's tick and never past its limit price.
The venue's configured slippage MAY apply on top. A limit passive at the open SHALL fill at its limit
price when touched. A resting limit exactly at the open is a touch, subject to `prob_fill_on_limit`. The
default fill model SHALL be unchanged.

#### Scenario: a bracket gapped through its target
- **WHEN** a long bracket whose entry is tagged `NEXT_OPEN` has a 243.50 target, and the next bar
  opens at 250.00 and trades 249.00-252.00
- **THEN** the entry and the target both fill at 250.00 and the stop is cancelled

#### Scenario: a resting limit across a gap
- **WHEN** a buy limit at 256.50 rests and the next bar opens at 250.00
- **THEN** it fills at 250.00

#### Scenario: a target activated during the bar
- **WHEN** a buy limit entry at 99.00 is touched after a 105.00 open, and the bar then trades back
  through its 103.00 target
- **THEN** the target fills at 103.00, not at 105.00

### Requirement: No limit fills at an open that predates it
A limit sent or modified while a bar trades SHALL NOT fill at that bar's open. If it is marketable
there it SHALL fill at the worst price the bar traded, bounded by its limit.

#### Scenario: a timer sends a limit after the open
- **WHEN** a time alert during a bar that opened at 250.00 and trades 249.00-252.00 sends a sell
  limit at 243.50
- **THEN** it fills at 249.00, also when the previous bar closed at 245.00

#### Scenario: a timer sends a stop entry with a target after the open
- **WHEN** the same alert sends a buy stop at 245.00 with a 248.00 target
- **THEN** the target fills at 249.00, not at 250.00

### Requirement: A command sent after the open does not undo a fill at it
A cancel or modify requested after a bar opened SHALL NOT prevent the fill, at that open, of a limit
that was live and marketable there, when the bar's open time is certain (a daily bar stamped at its
session close, or an intraday bar that directly follows the last one). Otherwise the command SHALL
hold: no fill uses an open that may not have been known. A GTD limit that expired before the open SHALL NOT fill at it.

#### Scenario: an afternoon cancel
- **WHEN** a sell limit at 243.50 is live, the next bar opens at 250.00 at 09:30, and a time alert at
  14:00 cancels the limit
- **THEN** it is `FILLED` at 250.00

#### Scenario: a cancel before an open of uncertain time
- **WHEN** the next daily bar is stamped just before UTC midnight (as IBKR does) and a time alert at
  08:00 New York cancels the limit
- **THEN** it is `CANCELED` with no fill

#### Scenario: an expired limit
- **WHEN** a sell limit at 243.50 expires in the evening and the next bar opens at 250.00
- **THEN** it ends `EXPIRED` with no fill

### Requirement: Queued commands and earlier prices do not fill a limit
A limit whose cancel or modify was requested before the bar opened SHALL NOT fill before that command
is processed. The limit child of a `NEXT_OPEN` entry SHALL NOT be matched against a price from
before its entry's fill.

#### Scenario: a limit cancelled on its signal bar
- **WHEN** a sell limit at 243.50 is sent and cancelled on a bar closing at 245.00, and the next
  bar opens at 250.00
- **THEN** it ends `CANCELED` with no fill, also when a timer drains the queue between the bars or
  the limit was modified before it was cancelled

#### Scenario: a target the signal bar closed beyond
- **WHEN** a long bracket's 243.50 target is sent on a bar closing at 245.00, and the next bar
  opens at 240.00 with a high of 242.00
- **THEN** the entry fills at 240.00 and the target keeps working

### Requirement: A timer between bars does not fill a limit at the previous close
A limit released with no bar at the clock (a time alert drained the queue between bars) SHALL NOT
fill at the previous close. It SHALL rest until the next bar and fill at that bar's open if
marketable there, also when the open equals the previous close. An IOC or FOK limit cannot rest and
SHALL be cancelled.

#### Scenario: an unrelated alert
- **WHEN** a sell limit at 243.50 is sent on a bar closing at 245.00, an unrelated time alert fires
  an hour later, and the next bar opens at 250.00
- **THEN** the limit fills at 250.00 with that bar's timestamp, as it does without the alert

### Requirement: A tagged IOC or FOK limit is cancelled on arrival
A limit tagged `NEXT_OPEN` with time in force IOC or FOK SHALL be cancelled when it reaches the
venue ahead of its bar's prices, also when that bar opens beyond it.

#### Scenario: an IOC target gapped through
- **WHEN** a tagged IOC sell limit at 114.00 is sent on a bar closing at 116.00 and the next bar
  opens at 118.00
- **THEN** it is `CANCELED` with no fill

### Requirement: Run-end fills are for live market orders
On the run's last bar only a `SUBMITTED` market order tagged `RUN_END` SHALL fill at that bar's
close.

#### Scenario: cancelled on the last bar
- **WHEN** a `RUN_END` market order is sent and cancelled on the last bar
- **THEN** it does not fill

#### Scenario: a tagged limit
- **WHEN** a limit tagged `RUN_END` and marketable at the last close is sent on the last bar
- **THEN** it does not fill
