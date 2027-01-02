# Tasks

## 1. Whose fill it is
- [x] 1.1 Component (failing first), `tests/component/core/test_live_exec_venue_order_id.py`:
      before IBKR answers an order, another order's execution is refused and our own is booked;
      the number in the reference stands in for a missing one; a spread's executions are judged.
- [x] 1.2 Judge on arrival in `src/core/live_exec_venue_order_id.py`.
- [x] 1.3 Component (failing first): the refusal record, once per refusal, from both places.
- [x] 1.4 Component (failing first): the acknowledgement and two fills in every order, with and
      without the permanent id, drained and queued; no fill is dropped in silence.

## 2. Where the session stops
- [x] 2.1 Component (failing first), `tests/component/core/test_session_runner_runtime_reconcile.py`:
      a fill refused during the startup reconcile corrects nothing; one refused while the
      strategies start stops the session before the first interval.
- [x] 2.2 Check in `reconcile_at_startup` and in the runner's `_serve` (size budget unchanged).
- [x] 2.3 Component (failing first): a fill refused during a runtime broker read stops the session
      before the reconciler corrects anything.
- [x] 2.4 Component (failing first): nor is an order canceled after the open-orders read, ended by
      Nautilus's sweep, or its shares given away by Nautilus's startup pass.

## 3. How fast feeds come back
- [x] 3.1 Component (failing first), `tests/component/core/test_live_bar_resubscribe.py`: 26 feeds
      dropped at once, on a fake clock, through our recovery and the adapter's: the rate stays
      bounded, every feed recovers, no tick waits.
- [x] 3.2 One pace for every cancel and request in `src/core/live_bar_resubscribe.py`.
- [x] 3.3 Component (failing first): the adapter's retries of `102`/`366`/`10189` share it.
- [x] 3.4 Component (failing first): a retry that raises is a lost feed.

## 4. Docs
- [x] 4.1 `docs/agent/nautilus.md`, `docs/agent/guard-lists.md`.

## 5. Live verification (operator, paper Gateway)
- [ ] 5.1 A market order that fills at once is booked, with no `order.fill_refused`.
- [ ] 5.2 After a data-farm outage with many feeds, every feed logs `bars.resubscribed` and bars
      arrive, with no IBKR message-rate error.
