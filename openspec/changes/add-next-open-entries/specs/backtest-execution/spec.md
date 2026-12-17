## ADDED Requirements

### Requirement: Next-open market orders fill at the next bar's open
On a backtest venue using the gap-aware fill model, a market order tagged `NEXT_OPEN` (or
`MOO_EXIT`) and sent while bar N is handled SHALL fill on bar N+1 at N+1's open, never at N's
close; the fill SHALL carry N+1's timestamp. This SHALL hold for entries and exits alike.

#### Scenario: entry after a gap
- **WHEN** a strategy sends a `NEXT_OPEN` buy on bar N that closes at 102.50, and N+1 opens
  at 110.00
- **THEN** the buy fills at 110.00 with N+1's timestamp

#### Scenario: slippage
- **WHEN** the run's fill model is `make_fill_model(seed, "gap_aware")`
- **THEN** the open is the reference price and the configured one-tick slippage may apply

#### Scenario: a timer drains the queue between bars
- **WHEN** a time alert fires between bar N and bar N+1 after a `NEXT_OPEN` entry was sent
- **THEN** the entry is rejected, never filled at N's close

#### Scenario: no next bar
- **WHEN** a `NEXT_OPEN` entry is sent on the last bar of the run
- **THEN** it does not fill and no position is opened

#### Scenario: weekly bars aggregated from daily bars
- **WHEN** a strategy subscribed to weekly bars aggregated from close-stamped daily bars
  sends a `NEXT_OPEN` entry on a weekly bar
- **THEN** it fills at the open of the first daily bar after that week, not at the week's
  close

#### Scenario: a next-open order sent from a fill callback
- **WHEN** a strategy sends a `NEXT_OPEN` order from `on_order_filled` at N+1's open
- **THEN** it fills at the following bar's open (N+2), never at N+1's

### Requirement: The legacy alias keeps its behaviour
An order tagged only `MOO_EXIT` SHALL behave exactly as before `NEXT_OPEN` existed: repriced
to the next bar's open at the instrument's price precision, with none of the `NEXT_OPEN`
rules (tick snapping, cancel-before-release, timer or late-submit rejection, margin refusal).

#### Scenario: existing MOO_EXIT consumer
- **WHEN** an order tagged only `MOO_EXIT` is released on a bar opening at 101.03 on a 0.05
  tick, after a cancel sent on its signal bar
- **THEN** it fills at 101.03, as before

### Requirement: Next-open fills sit on the instrument's tick
A `NEXT_OPEN` fill SHALL be snapped to the instrument's `price_increment`, at the increment's
precision: to the nearest tick, an exact half tick rounding against the order (a buy up, a
sell down), negative prices included. A gapped stop SHALL keep its previous precision-only
fill price.

#### Scenario: open between ticks
- **WHEN** a `NEXT_OPEN` buy for an instrument with a 0.05 tick is released on a bar that
  opens at 101.03
- **THEN** it fills at 101.05

### Requirement: A next-open order cancelled before release does not fill
On a gap-aware venue, a `NEXT_OPEN` order whose cancel was requested before its bar opened
SHALL be cancelled at the venue on release, and SHALL NOT fill. A cancel requested after the
bar started SHALL NOT withdraw it.

#### Scenario: signal cancelled on its bar
- **WHEN** a strategy sends a `NEXT_OPEN` entry on bar N and cancels it on bar N
- **THEN** the order ends `CANCELED`, has no fill, and no position is opened

#### Scenario: another venue's bar drains the queue first
- **WHEN** the cancelled entry's venue receives its N+1 bar after another venue's
- **THEN** the order still ends `CANCELED` with no fill

#### Scenario: a cancel from a timer between bars
- **WHEN** a time alert between N and N+1 cancels a `NEXT_OPEN` entry and drains the queue
- **THEN** the order ends `CANCELED` with no fill

#### Scenario: a cancel sent after the open
- **WHEN** two `NEXT_OPEN` entries are queued for N+1 and the first's fill callback cancels
  the second
- **THEN** the second fills at N+1's open too; the late cancel is rejected

### Requirement: Stops and targets from the fill activate on the following bar
Orders submitted in reply to a `NEXT_OPEN` fill on bar N+1 SHALL reach the venue with bar
N+2, like any command sent while a bar is handled; bar N+1's range SHALL NOT be matched
against them. A stop already through the market when it arrives SHALL be rejected, as
Nautilus does by default.

#### Scenario: the fill bar trades through the stop and recovers
- **WHEN** a long fills at 110.00 on N+1, its stop is 107.97, N+1's low is 107.00 and it
  closes at 110.50, and N+2 opens at 104.00
- **THEN** the stop does not fill on N+1 and fills on N+2 at 104.00

#### Scenario: a tagged target the fill bar closed through
- **WHEN** a long fills at 110.00 on N+1 with a 114.00 limit target tagged `NEXT_OPEN`
  placed from the fill, N+1 closes at 116.00, and N+2 opens at 112.00 and never trades above
  112.50 (also when another venue's N+2 bar drains the queue first)
- **THEN** the target does not fill (not at 116.00, not on N+2) and is still working

#### Scenario: an IOC tagged target
- **WHEN** the same target is IOC
- **THEN** it is cancelled on arrival, never filled late

#### Scenario: an untagged limit
- **WHEN** the same target carries no tag
- **THEN** it is matched on arrival as before, at N+1's close (116.00)

#### Scenario: the fill bar closes through the stop
- **WHEN** a long fills at 110.00 on N+1, its stop is 107.97 and N+1 closes at 105.00
- **THEN** the stop is rejected on arrival and the position stays open

#### Scenario: an ordinary stop already through the previous close
- **WHEN** a sell stop at 105 is sent while the market is at 102.50 and N+1 trades 109.5-111
- **THEN** it is rejected, never filled at 105

#### Scenario: a market reply on another instrument of the venue
- **WHEN** a fill callback on A (at N+1's open) buys B at market, B closed N at 102.50 and
  N+1 at 120.50
- **THEN** the reply fills on N+2 at B's book price (120.50), never at 102.50

#### Scenario: a cancelled resting order
- **WHEN** a strategy cancels a resting buy limit at 99 on bar N and sends a `NEXT_OPEN`
  entry, and N+1 opens at 95
- **THEN** the limit is `CANCELED` and only the entry fills

### Requirement: Price-sensitive margin refuses next-open entries
On a gap-aware venue the margin gate SHALL refuse a `NEXT_OPEN` entry on an instrument whose
margin moves with price (spot FX, spot crypto); futures entries, all next-open exits and
orders tagged only `MOO_EXIT` SHALL be margined as before. On the default fill model
next-open orders SHALL be margined like any market order.

#### Scenario: spot crypto
- **WHEN** a strategy sends a `NEXT_OPEN` BTC buy within its cash on a gap-aware venue
- **THEN** it is denied with `CRYPTO_MARGIN_NEXT_OPEN_UNCHECKED`

### Requirement: Stops and targets from the fill price
`bracket_from_fill` SHALL derive a stop and an optional target from a fill price and
distances, each snapped to the instrument's tick toward the fill price and strictly on the
correct side of the actual fill. `filled_after_signal` SHALL judge a fill against the time the
order was submitted.

#### Scenario: auction time in force refused
- **WHEN** `next_open_market_order` is called with `time_in_force=AT_THE_OPEN`
- **THEN** it raises, naming the time in force

#### Scenario: long entry filled at the next open
- **WHEN** a long fills at 110.00 and the strategy asks for a 2.03 stop and a 4.00 target on
  a 0.05 tick
- **THEN** the stop is 108.00 and the target 114.00
