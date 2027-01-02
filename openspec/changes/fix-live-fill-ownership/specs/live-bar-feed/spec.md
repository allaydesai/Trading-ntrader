## ADDED Requirements

### Requirement: Dropped feeds are restored at a bounded rate
Restoring bar feeds SHALL send at most 20 messages in any second, counting each cancel and each
request, whether the session or the adapter asks. Every dropped feed SHALL still be asked for. The
heartbeat tick SHALL NOT wait for the limit.

#### Scenario: 26 feeds past the grace
- **WHEN** one farm outage drops 26 feeds and no "OK" arrives within the grace
- **THEN** successive ticks ask for all of them, no second holds more than 20 messages, and the
  reconciler runs on each of those ticks

#### Scenario: the farm's "OK"
- **WHEN** the adapter asks for all 26 feeds again
- **THEN** no second holds more than 20 messages, and each feed's old request is cancelled

#### Scenario: the adapter's retry codes
- **WHEN** IBKR answers each of 26 feeds with `102`, `366` or `10189`
- **THEN** each old request is cancelled and asked for again once, within the same limit

#### Scenario: the connection is lost meanwhile
- **WHEN** the connection drops while feeds wait their turn
- **THEN** the rest are left to the reconnect, and the session does not stop for them

#### Scenario: IBKR is unreachable behind a working socket
- **WHEN** a `1100` arrives while feeds wait their turn, and a `1102` before the adapter reconnects
- **THEN** nothing is sent in between, and every feed is asked for afterwards

#### Scenario: a retry that fails
- **WHEN** the cancel or the request of a retry raises
- **THEN** `bars.resubscribe_failed` names the feed, and the session stops on the next tick
