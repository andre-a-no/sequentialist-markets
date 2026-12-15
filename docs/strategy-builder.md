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

| Action | Effect |
|---|---|
| Omit a symbol | Leave its position and outstanding orders alone. |
| `Cancel("X")` | Cancel all unfilled remainders on X, leaving the position intact. |
| `Grid("X", levels)` | Maintain a set of keyed post-only orders on X. |
| `Target("X", D(0), reduce_only=True)` | Try to flatten using available market depth. |
| `Target("X", D(-2), limit=D(12))` | Seek a net short position of two with a limit order. |
| `Target.weight(...)` | Multiply the explicit budget by the signed fraction, divide by the latest mark and round toward zero in whole lots. |

All amounts use finite Decimals. A quantity, limit, fraction or budget can
also be a function from Context to Decimal. The budget is supplied by the
caller. No wallet is debited by the sizing calculation. Lot rounding applies
to the final weighted target. The caller supplies any tick, minimum order,
balance, collateral and margin checks.

## Declare a graph and a grid

For a two-sided example, load [grid.json](../examples/grid.json) with
`StrategyGraph.from_json(text)`. A first `Mark` of 100 on X places two bids
at 99 and 98 and two asks at 101 and 102. Either side can fill first.
The example allows short positions.

The first order buys up to two units at 9. The second bids at the latest
mark minus 3. A print at 6 passes through both levels with only one unit
of volume. The better bid receives it. At the next mark the
second bid moves from 7 to 8, while the first keeps its ID and remaining unit.

```python
from decimal import Decimal as D
from sequentialist_markets import Mark, PaperBook, StrategyGraph, Trade

spec = StrategyGraph.from_dict({
    "version": 1,
    "nodes": {
        "tick": {"op": "event", "type": "mark", "symbol": "X"},
        "price": {"op": "mark", "symbol": "X"},
        "offset": {"op": "const", "value": "3"},
        "far_price": {"op": "sub", "args": ["price", "offset"]},
    },
    "rules": [{
        "name": "quote",
        "when": "tick",
        "actions": [{
            "type": "grid", "symbol": "X",
            "levels": [
                {"key": "near", "side": "buy", "quantity": "2", "limit": "9"},
                {"key": "far", "side": "buy", "quantity": "1", "limit": {"ref": "far_price"}},
            ],
        }],
    }],
    "guards": [{"type": "long_only"}, {"type": "max_gross", "limit": "33"}],
})

book = PaperBook("X")
run = StrategyGraph.from_json(spec.to_json()).build().start([book])
first = run.apply(Mark("X", 0, D(10)))
assert first.values["far_price"] == 7 and len(book.open_orders) == 2
near_id = next(o.order_id for o in book.open_orders if o.key == "near")

trade = run.apply(Trade("X", 1, "sell", D(6), D(1)))
assert [(f.key, f.quantity) for f in trade.fills] == [("near", D(1))]
moved = run.apply(Mark("X", 2, D(11)))
assert moved.values["far_price"] == 8
assert {c.key: c.status for c in moved.changes} == {"near": "keep", "far": "replace"}
assert book.order(near_id).status == "partial" and book.order(near_id).remaining == 1

before = book.open_orders
refused = run.apply(Mark("X", 3, D(12)))
assert refused.reason and book.open_orders == before
```

At 12 the marked value of the position plus both remaining bids would be
`12 × (1 + 1 + 1) = 36`. The cap of 33 blocks the update. The two existing
orders stay active. This check runs on submission, so a change in the mark
alone can take existing exposure over the cap.

### Graph reference

`StrategyGraph.from_dict` and `.from_json` accept version 1. Save a copy
with `.to_dict()` or `.to_json()`. Nodes can reference later declarations.
The compiler checks references, types and cycles. Inspect `spec.graph.order`
for evaluation order, `.dependencies` for the direct inputs of each node,
`.types` for output types, `.symbols` for instruments and
`.history` for the required price buffer. Each node runs once per synchronized
event. A Python rule can use the same nodes via
`StrategyBuilder(graph=ComputationGraph(nodes))` and `context.values`.

| Node `op` | Fields or inputs |
|---|---|
| `const` | `value` as a decimal string, integer or boolean. |
| `event` | `type` of `mark`, `trade`, `snapshot`, `depth_update` or `funding`, optionally restricted to a `symbol`. |
| `mark`, `position`, `bid`, `ask` | `symbol` for the current mark, signed quantity or best external price. |
| `mean`, `min`, `max`, `lag` | `symbol` and a `window` of Trade and Mark observations including the latest. For `lag` use `periods`, with 1 for the preceding observation. |
| `abs`, `not`, `available` | `args` with one node name. |
| `add`, `sub`, `mul`, `div`, `gt`, `gte`, `lt`, `lte`, `eq`, `and`, `or` | `args` with two node names in operand order. |
| `if` | `args` with three names for the condition, true branch and false branch. |

Insufficient history, missing quotes and division by zero yield `None`.
Use `available` to test for a value. A known false decides `and`, a known
true decides `or`, and `if` needs only the selected branch once its
condition is known. Each rule has a unique `name`, a
boolean node name in `when` and an `actions` list. Only `True` matches.
If a selected action needs an unavailable node, the step reports a refusal
and leaves all working orders in place.

Each action has a `symbol` and `type`. Use `target` with `quantity`, `weight`
with `fraction`, `budget` and `lot`, `grid` with `levels`, or `cancel`.
Target and weight accept optional `limit`, `post_only` and `reduce_only`.
Use decimal strings or integers for numbers. Quantities, limits, fractions
and budgets can also reference a numeric node via `{"ref": "name"}`.
The optional `guards` array accepts `long_only` and `max_gross`.
The lot and the gross limit are constants.
The configuration accepts no Python expressions or floating-point values.

### Maintaining levels

The Python equivalent of a one-level grid is
`Grid("X", (GridLevel("near", "buy", D(2), D(9)),))`.
Each level has a unique key within the symbol, a `buy` or `sell` side, a
positive order quantity, a positive limit and an optional `reduce_only` flag.
The grid describes the complete, nonempty set of desired orders for that symbol.
`Order.key`, `Fill.key` and `OrderChange.key` identify the level across
replacements. The runner uses `None` for orders outside a grid.

- Unchanged side, original size, price and flag preserve the queue position,
  even after a partial fill. Changing one of them replaces just that key.
- Omitted keys are cancelled. Switching between a grid and a target withdraws
  the old orders. Use `Cancel` to remove every level.
- A fully filled level is submitted again the next time the rule matches.
  That can happen after processing the triggering print, which cannot fill
  a new order. Each submission is subject to the same portfolio checks.
- The runner rejects the plan before routing if a local bid meets or exceeds
  a local ask, a new level would take visible liquidity, or combined
  reduce-only quantities exceed the opposing position.

## Compose conditions and reject a plan

```python
from decimal import Decimal as D
from sequentialist_markets import (
    Mark, PaperBook, StrategyBuilder, Target, Trade, all_of, any_of, on, ready,
)

observed = any_of(on(Mark, "X"), on(Trade, "X"))
warmed_up = all_of(observed, ready("X", prices=2))

def check_size(context, goals):
    if max(map(abs, goals.bounds["X"])) > D(1):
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
   event-induced `fills`, `books`, `pnl` and graph `values`. Use
   `context[symbol]` for the latest sequence, position, open orders, depth,
   snapshot flag and prices.
   The per-symbol price buffer keeps at most `history` Trade and Mark prices
   in observation order, including the current event. Without graph nodes
   that require history, the default is zero.
   Funding revalues positions but does not append a price. The caller
   controls clocks, bar aggregation, input ordering and freshness across
   symbols. An available mark may be stale.
4. Before issuing new orders, the runner checks all legs and calls guards
   in order. A guard receives Context and a read-only mapping of all final
   quantities, including pending remainders for untouched symbols. Return
   None to allow or a nonempty string to refuse. Pure cancellations and
   unchanged orders require no new risk approval. A refusal preserves prior
   orders and event fills. It does not try the next rule.
5. The runner cancels stale orders first, then submits new orders to
   independent books in rule order. There is no guarantee of simultaneous
   fills or a rollback across
   instruments. Market orders need a snapshot and cancel any remainder.
   Passive matching defaults to strict. Trade-only feeds cannot establish
   that a post-only order would have been accepted by an exchange.
6. Each Step reports `event`, `rule`, `reason`, node `values`, order `changes`,
   all `fills` and final `pnl`. The `trace` tuple records name and value
   pairs in computation order. Changes distinguish idle, keep, cancel,
   submit and replace. Inspect `change.key` for the grid level and
   `change.order.status` for actual execution when an order is present.
   A submission fill does not trigger a second evaluation of that event.
   The valuation is None when an open position lacks a mark.
7. A forward sequence gap raises SequenceError. Decisions across all
   symbols pause until missing events and the rejected event have been
   replayed. Existing orders can still fill on accepted events during
   recovery. Callback errors propagate after the event has been consumed.
   Correct the error and restart from clean books. Use pure callbacks or
   create a fresh strategy per run if the callbacks hold mutable state.

## Exposure checks

`goals[s]` gives the net quantity assuming all orders fill.
`goals.bounds[s]` gives the lower and upper quantities if only sells or
only buys fill, including remaining orders on untouched symbols.
For example, from flat, bids for two units and offers for two give a net
goal of zero and bounds of `(-2, 2)`. `long_only` checks the lower bound
for new or larger shorts. `max_gross(limit)` sums the latest mark times
the larger absolute bound across instruments. An outstanding
exit cannot fund an entry. Increasing or reversing a position requires
marks for all current and planned exposure. A plan that only holds or
reduces positions can still unwind after a breach. All instruments must use
the same quote unit and linear quantities. The guard checks marked exposure
when orders are placed. Price moves, gaps, slippage and costs can change
realized risk afterwards.
