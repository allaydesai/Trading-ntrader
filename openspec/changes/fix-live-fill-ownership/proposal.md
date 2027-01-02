# Proposal: Whose fill it is, and how fast feeds come back (nautilus 1.231)

## Why

The review of the nautilus 1.231 upgrade (PR #128) left these open on the live path. Each was
reproduced against the installed adapter first.

- The adapter finds an order by its reference. While ours is still `SUBMITTED` and has no id, it
  accepts the order under the permanent id of *any* execution with that reference and books it.
  Our own fill then has another id, and the engine drops it.
- A first fill of ours without an order number stops the session, although the reference the
  adapter wrote (`O-1:7`) names it.
- A fill refused during startup is handed to a synthetic owner by the startup reconcile, before
  the first tick stops the session.
- A spread order's executions take another adapter path: each leg is booked with no check at all.
- A data-farm outage drops every feed at once. Restoring 26 of them sends 52 messages in one
  burst; IBKR takes 50 a second.

## What changes

- `live_exec_venue_order_id.py`: an execution for an order without an id, or for a spread, is
  judged when it arrives, against the number this session placed the order under. The number in
  the reference stands in for a missing one, for this client only.
- A refused fill is checked for right after every broker read a reconciliation acts on, at
  startup and while running, and serving does not begin with one outstanding. Until the session
  stops, Nautilus is kept from correcting a position, or ending that order, by itself.
- The refusal record is named `order.fill_refused` (was `orders.fill_refused`).
- `live_bar_resubscribe.py`: one limit, 20 messages a second, over every cancel and request of
  a feed being restored. The tick never waits for it.

## Interfaces crossed

- None: no port, schema, CLI flag, exit code, route or pinned record name. `UnplacedFillError`
  keeps exit 1.
- Guard lists: no module is added; `copy` and `contextvars` join the live path's standard-library
  imports (`_STDLIB_AND_FIRST_PARTY`). `order.fill_refused` is a diagnostic record,
  outside `EMITTED_ORDER_EVENTS`; `docs/agent/guard-lists.md` says so.

## Out of scope

- An *open order* report under a reused reference, which the adapter also accepts as ours.
- Pacing of the first subscriptions at startup and of warm-up history requests.
