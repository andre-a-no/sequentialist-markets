# Composing a paper strategy

[Русские примеры](strategy-builder.ru.md) · [Execution model](paper-book.md)

Build a reusable set of rules, then start a separate run on each set of
books. Callbacks take one snapshot of the portfolio after the current event.
All the examples use synthetic data and standard-library Python.

## Set positions together and observe the fills separately

Here the budget is 100 quote units. At marks of 10 and 20, the requested
positions are four units of X and one and a half units of Y. Both limits
rest. Only one unit of X trades before we withdraw both remaining orders.

```python
from decimal import Decimal as D
from sequentialist_markets import (
    Cancel, Mark, PaperBook, StrategyBuilder, Target, Trade,
    all_of, long_only, max_gross, on, ready,
)

both_priced = all_of(on(Mark, "Y"), ready("X", "Y"))
x = Target.weight("X", D(".4"), budget=D(100), lot=D(1), limit=D(9), post_only=True)
y = Target.weight("Y", D(".3"), budget=D(100), lot=D(".5"), limit=D(19), post_only=True)

strategy = (
    StrategyBuilder()
    .when("withdraw", lambda c: bool(c.fills), Cancel("X"), Cancel("Y"))
    .when("allocate", both_priced, x, y)
    .guard(long_only)
    .guard(max_gross(D(70)))
    .build()
)
run = strategy.start([PaperBook("X", maker_fee=D(".001")), PaperBook("Y")])
warmup, entry, partial = run.replay([
    Mark("X", 0, D(10)),
    Mark("Y", 0, D(20)),
    Trade("X", 1, "sell", D(8), D(1)),
])

assert warmup.rule is None
assert [change.target for change in entry.changes] == [D(4), D("1.5")]
assert partial.rule == "withdraw"
assert [change.cancelled.remaining for change in partial.changes] == [D(3), D("1.5")]
assert run.portfolio["X"].position.qty == 1
assert run.portfolio["Y"].position.qty == 0
assert partial.pnl.fees == D(".009")
assert partial.pnl.net == D("-1.009")
```

A target specifies the final signed quantity. If the matching order already
covers the entire difference, it keeps its ID and queue priority. A new
price, size or reduce-only flag replaces it. Post-only applies on arrival.
Each run controls at most one working order per symbol. Use the underlying
book directly for several price levels on one instrument.

| Action | Effect |
|---|---|
| Omit a symbol | Leave its position and outstanding order alone. |
| `Cancel("X")` | Cancel only the unfilled quantity. |
| `Target("X", D(0), reduce_only=True)` | Try to flatten using available market depth. |
| `Target("X", D(-2), limit=D(12))` | Seek a net short position of two with a limit order. |
| `Target.weight(...)` | Multiply the explicit budget by the signed fraction, divide by the latest mark and round toward zero in whole lots. |

All amounts use finite Decimals. A quantity, limit, fraction or budget can
also be a function from Context to Decimal. The budget is supplied by the
caller. No wallet is debited by the sizing calculation. Lot rounding applies
to the final weighted target. The caller supplies any tick, minimum order,
balance, collateral and margin checks.

## Compose conditions and reject a plan

```python
from decimal import Decimal as D
from sequentialist_markets import (
    Mark, PaperBook, StrategyBuilder, Target, Trade, all_of, any_of, on, ready,
)

observed = any_of(on(Mark, "X"), on(Trade, "X"))
warmed_up = all_of(observed, ready("X", prices=2))

def check_size(context, goals):
    if abs(goals["X"]) > D(1):
        return "position cap"
    return None

run = (
    StrategyBuilder(history=2)
    .when("example", warmed_up, Target("X", D(2), limit=lambda c: min(c["X"].prices)))
    .guard(check_size)
    .build()
    .start([PaperBook("X")])
)
assert run.apply(Mark("X", 1, D(6))).rule is None
step = run.apply(Trade("X", 2, "sell", D(5), D(1)))
assert step.rule == "example" and step.reason == "position cap"
assert not step.changes and not run.portfolio["X"].open_orders
```

## Decision and replay contract

1. Pass a fresh iterable of PaperBook objects or a PaperPortfolio to
   `strategy.start`. It takes exclusive control. Initial positions and
   snapshots are allowed. There must be no working orders. Use one writer
   and do not call book methods that change state outside the runner.
2. Feed ordered events with `run.apply(event)` or consume `run.replay(events)`
   lazily. The event first reaches the existing portfolio. Resting orders
   can fill. A new passive order cannot use the print that triggered it.
   A marketable order can immediately use the resulting visible depth.
3. The first true rule wins for the entire portfolio, including a refusal
   or a no-op. Each symbol may appear once per rule. Conditions, sizing
   functions and guards see the same Context. Its fields are `event`,
   event-induced `fills`, `books` and `pnl`. Use `context[symbol]` for the
   latest sequence, position, open orders, depth, snapshot flag and prices.
   The per-symbol price buffer keeps at most `history` Trade and Mark prices
   in observation order, including the current event. The default is zero.
   Funding revalues positions but does not append a price. The caller
   controls clocks, bar aggregation, input ordering and freshness across
   symbols. An available mark may be stale.
4. Before issuing new orders, the runner checks all legs and calls guards
   in order. A guard receives Context and a read-only mapping of all final
   quantities, including pending remainders for untouched symbols. Return
   None to allow or a nonempty string to refuse. Pure cancellations and
   unchanged orders require no new risk approval. A refusal preserves prior
   orders and event fills. It does not try the next rule.
5. The runner routes accepted instructions to independent books in rule
   order. There is no guarantee of simultaneous fills or a rollback across
   instruments. Market orders need a snapshot and cancel any remainder.
   Passive matching defaults to strict. Trade-only feeds cannot establish
   that a post-only order would have been accepted by an exchange.
6. Each Step reports `event`, `rule`, `reason`, per-symbol `changes`,
   all `fills` and final `pnl`. Changes distinguish idle, keep, cancel,
   submit and replace. Inspect `change.order.status` for actual execution.
   A submission fill does not trigger a second evaluation of that event.
   The valuation is None when an open position lacks a mark.
7. A forward sequence gap raises SequenceError. Decisions across all
   symbols pause until missing events and the rejected event have been
   replayed. Existing orders can still fill on accepted events during
   recovery. Callback errors propagate after the event has been consumed.
   Correct the error and restart from clean books. Use pure callbacks or
   create a fresh strategy per run if the callbacks hold mutable state.

## Exposure checks

`long_only` blocks new or larger shorts. `max_gross(limit)` sums, across
symbols, the latest mark times the larger absolute quantity before or
after execution. This reserves for either leg filling first. An outstanding
exit cannot fund an entry. Increasing or reversing a position requires
marks for all current and planned exposure. A plan that only holds or
reduces positions can still unwind after a breach. All instruments must use
the same quote unit and linear quantities. The guard checks marked exposure
when orders are placed. Price moves, gaps, slippage and costs can change
realized risk afterwards.
