## ADDED Requirements

### Requirement: A fill is booked only for the order it belongs to
The live session SHALL book an execution for an order found by its reference only when the
execution's permanent order id is already known to be the order's, or when its order number and
client are the ones this session placed the order under. An execution without an order number
SHALL be read by the number in its reference, for this session's client only. This SHALL hold
before IBKR has reported the order, and for each leg of a spread.

#### Scenario: another order's execution before the order is acknowledged
- **WHEN** an order placed under number 7 is still `SUBMITTED` and an execution with its
  reference arrives with order number 999
- **THEN** it is not booked, the order keeps no id, and the order's own fill is booked later

#### Scenario: our own fill before the order is acknowledged
- **WHEN** the execution of order number 7 from this client arrives before `openOrder`
- **THEN** it is booked

#### Scenario: no order number, but our reference
- **WHEN** a first execution from this client has order number 0 and the reference `O-1:7`
- **THEN** it is booked and the session goes on, with a permanent id or without one

#### Scenario: a later fill without a permanent id
- **WHEN** an earlier fill settled the order's permanent id, or `openOrder` brought it and is still
  queued, and a fill with the order's number and client has none
- **THEN** it is booked under the id the order has by then

#### Scenario: a fill inferred from a report after the order has its permanent id
- **WHEN** the report names the order by a number
- **THEN** the fill is booked only if this session placed the order under that number

#### Scenario: a fill the engine will not book
- **WHEN** a fill not proved to be another order's ends up on neither its order nor its position
- **THEN** it is recorded as `order.fill_refused` and the session stops

#### Scenario: another order's spread execution
- **WHEN** a spread's leg execution carries another order's number
- **THEN** neither the leg nor the spread is booked

#### Scenario: a spread placed by an earlier run
- **WHEN** its order number is not known, its permanent id is, and a leg carries another one
- **THEN** the leg is not booked and the session goes on

### Requirement: A fill in doubt stops the session before any correction
A refused execution that may still be this session's SHALL stop the session with exit 1 before a
reconciliation corrects a position or ends an order, Nautilus's own included: after each broker
read, at startup and while running, when serving begins, and on every tick. One proved to be another order's SHALL NOT stop it. Each refusal
SHALL be recorded once as `order.fill_refused`.

#### Scenario: refused during the startup reconcile
- **WHEN** a fill is refused in doubt while the startup phase reads the broker
- **THEN** the phase fails, nothing is corrected, and no strategy starts

#### Scenario: refused while the strategies start
- **WHEN** a fill is refused in doubt during the trading phase
- **THEN** the session stops before its first heartbeat interval

#### Scenario: refused during the open-orders read
- **WHEN** a fill is refused in doubt during the read that confirms an order's absence
- **THEN** the session stops and the order is not reconciled `CANCELED`

#### Scenario: refused during Nautilus's own startup pass
- **WHEN** a fill is refused in doubt while that pass reads the broker
- **THEN** `node:connect` fails before an order or a position is changed

#### Scenario: an order in doubt stays in flight
- **WHEN** Nautilus's sweep gives up on an order whose fill is in doubt
- **THEN** the order is neither rejected nor canceled; IBKR's own answer to it is still taken
