## ADDED Requirements

### Requirement: Next-open market orders fill at the next bar's open
On a backtest venue using the gap-aware fill model, a market order tagged `NEXT_OPEN` (or
`MOO_EXIT`) and sent while bar N is handled SHALL fill on bar N+1 at N+1's open, never at N's
close; the fill SHALL carry N+1's timestamp. This SHALL hold for entries and exits alike.

#### Scenario: entry after a gap
- **WHEN** a strategy sends a `NEXT_OPEN` buy on bar N that closes at 102.50, and N+1 opens
  at 110.00
- **THEN** the buy fills at 110.00 with N+1's timestamp

#### Scenario: no next bar
- **WHEN** a `NEXT_OPEN` entry is sent on the last bar of the run
- **THEN** it does not fill and no position is opened

#### Scenario: weekly bars aggregated from daily bars
- **WHEN** a strategy subscribed to weekly bars aggregated from close-stamped daily bars
  sends a `NEXT_OPEN` entry on a weekly bar
- **THEN** it fills at the open of the first daily bar after that week, not at the week's
  close

### Requirement: Gap-aware fills sit on the instrument's tick
Every price the gap-aware fill model fills at SHALL be snapped to the instrument's
`price_increment`: to the nearest tick, an exact half tick rounding against the order (a
buy up, a sell down).

#### Scenario: open between ticks
- **WHEN** a `NEXT_OPEN` buy for an instrument with a 0.05 tick is released on a bar that
  opens at 101.03
- **THEN** it fills at 101.05

### Requirement: A next-open order cancelled before release does not fill
On a gap-aware venue, a `NEXT_OPEN` order whose cancel was sent before the order was
released SHALL be accepted and then cancelled at the venue on release, and SHALL NOT fill.

#### Scenario: signal cancelled on its bar
- **WHEN** a strategy sends a `NEXT_OPEN` entry on bar N and cancels it on bar N
- **THEN** the order ends `CANCELED`, has no fill, and no position is opened

### Requirement: Stops and targets from the fill price
`bracket_from_fill` SHALL derive a stop and an optional target from a fill price and
distances, each snapped to the instrument's tick toward the fill price.

#### Scenario: long entry filled at the next open
- **WHEN** a long fills at 110.00 and the strategy asks for a 2.03 stop and a 4.00 target on
  a 0.05 tick
- **THEN** the stop is 108.00 and the target 114.00
