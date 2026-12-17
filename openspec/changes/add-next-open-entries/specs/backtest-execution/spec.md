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

### Requirement: Next-open fills sit on the instrument's tick
A `NEXT_OPEN` fill SHALL be snapped to the instrument's `price_increment`, at the increment's
precision: to the nearest tick, an exact half tick rounding against the order (a buy up, a
sell down), negative prices included. An order tagged only `MOO_EXIT`, and a gapped stop,
SHALL keep their previous precision-only fill price.

#### Scenario: existing MOO_EXIT consumer
- **WHEN** an order tagged only `MOO_EXIT` is released on a bar opening at 101.03 on a 0.05 tick
- **THEN** it fills at 101.03, as before

#### Scenario: open between ticks
- **WHEN** a `NEXT_OPEN` buy for an instrument with a 0.05 tick is released on a bar that
  opens at 101.03
- **THEN** it fills at 101.05

### Requirement: A next-open order cancelled before release does not fill
On a gap-aware venue, a `NEXT_OPEN` order whose cancel was sent before the order was
released SHALL be cancelled at the venue on release, and SHALL NOT fill.

#### Scenario: signal cancelled on its bar
- **WHEN** a strategy sends a `NEXT_OPEN` entry on bar N and cancels it on bar N
- **THEN** the order ends `CANCELED`, has no fill, and no position is opened

#### Scenario: another venue's bar drains the queue first
- **WHEN** the cancelled entry's venue receives its N+1 bar after another venue's
- **THEN** the order still ends `CANCELED` with no fill

### Requirement: A stop from the fill protects the fill bar
A stop submitted in reply to a `NEXT_OPEN` fill SHALL rest at the venue before the fill bar's
high, low and close are matched.

#### Scenario: a cancelled resting order is not matched at the open
- **WHEN** a strategy cancels a resting buy limit at 99 on bar N and sends a `NEXT_OPEN`
  entry, and N+1 opens at 95
- **THEN** the limit is `CANCELED` and only the entry fills

#### Scenario: a stop already through the open
- **WHEN** slippage fills a long one tick above the open and its one-tick stop sits at the open
- **THEN** the stop is rejected, as Nautilus rejects any stop already through the market

#### Scenario: an ordinary stop already through the previous close
- **WHEN** a sell stop at 105 is sent while the market is at 102.50 and N+1 trades 109.5-111
- **THEN** it is rejected, never filled at 105

#### Scenario: a reply on another instrument of the venue
- **WHEN** a fill callback on A buys B at market, B closed at 102.50 and opens N+1 at 120.00
- **THEN** the reply is rejected (B's book has not opened), never filled at 102.50

#### Scenario: a cancel sent after the open
- **WHEN** two `NEXT_OPEN` entries are queued for N+1 and the first's fill callback cancels
  the second
- **THEN** the second fills at N+1's open too; the late cancel is rejected

#### Scenario: a next-open order sent from a fill callback
- **WHEN** a strategy sends a `NEXT_OPEN` order from `on_order_filled` at N+1's open
- **THEN** it never fills at that open: on the same venue it is rejected, on another venue it
  fills at the following bar's open

#### Scenario: the fill bar trades through the stop
- **WHEN** a long fills at 110.00 on N+1, its stop is 107.97 and N+1's low is 107.00
- **THEN** the stop fills on N+1 at 107.97

### Requirement: Price-sensitive margin refuses next-open entries
On a gap-aware venue the margin gate SHALL refuse a `NEXT_OPEN` entry on an instrument whose
margin moves with price (spot FX, spot crypto); futures entries and all next-open exits SHALL
be margined as before. On the default fill model next-open orders SHALL be margined like any
market order. On a gap-aware venue a price-sensitive market entry sent while that venue
releases its next-open orders SHALL also be refused.

#### Scenario: spot crypto
- **WHEN** a strategy sends a `NEXT_OPEN` BTC buy within its cash
- **THEN** it is denied with `CRYPTO_MARGIN_NEXT_OPEN_UNCHECKED`

### Requirement: Stops and targets from the fill price
`bracket_from_fill` SHALL derive a stop and an optional target from a fill price and
distances, each snapped to the instrument's tick toward the fill price.

#### Scenario: long entry filled at the next open
- **WHEN** a long fills at 110.00 and the strategy asks for a 2.03 stop and a 4.00 target on
  a 0.05 tick
- **THEN** the stop is 108.00 and the target 114.00
