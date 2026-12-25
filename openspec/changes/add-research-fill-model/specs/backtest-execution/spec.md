## ADDED Requirements

### Requirement: Order lists with a next-open entry protect the entry bar
On a gap-aware venue, when an order list's parent entry is tagged `NEXT_OPEN` and sent while bar N
is handled, the parent SHALL fill at bar N+1's open and its one-triggers-other children SHALL be
matched against bar N+1's prices. This SHALL hold for a bracket (stop-loss and take-profit) and for
a linked entry and stop-loss, long and short.

#### Scenario: the entry bar trades through the stop
- **WHEN** N+1 opens inside the levels and then trades through the stop
- **THEN** the entry fills at N+1's open, the stop fills at its trigger with N+1's timestamp, and
  the position is closed

#### Scenario: the entry bar opens beyond the stop
- **WHEN** N+1 opens beyond the stop level
- **THEN** the entry and the stop both fill at N+1's open, and the stop is not rejected

#### Scenario: the entry bar reaches neither level
- **WHEN** N+1 trades inside the levels
- **THEN** the children are working from N+1 and can fill on a later bar
