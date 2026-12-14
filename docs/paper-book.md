# In-memory execution and P&L

`PaperBook` processes a normalized stream for one linear instrument on one
venue. It tracks local orders, observed market depth, executions and one net
position. The caller owns feed normalization, event ordering and storage.
No account connection is required.

## Replay a position exit

A known opening position of two units has an average cost of 10. An exit
rests at 12. A print at 12 establishes a touch, with no evidence of queue
priority. Each subsequent buy above the limit can close at most its own size.

```python
from decimal import Decimal as D
from sequentialist_markets import PaperBook, Position, Trade

book = PaperBook("X", maker_fee=D("0.001"),
                 position=Position(qty=D(2), average_price=D(10), mark=D(11)))
book.submit("exit", "sell", D(2), limit=D(12), reduce_only=True)

assert book.apply(Trade("X", 1, "buy", D(12), D(5))) == ()
assert book.order("exit").last_touch == 1
assert book.depth().asks[0].own == D(2)

first, = book.apply(Trade("X", 2, "buy", D(13), D("0.5")))
assert first.closed_quantity == D("0.5")
assert book.order("exit").remaining == D("1.5")
assert book.position.realized == D(1)
assert book.position.unrealized == D("4.5")

last, = book.apply(Trade("X", 3, "buy", D(13), D(2)))
assert last.closed_position and book.position.qty == 0
assert book.order("exit").status == "filled"
assert book.open_orders == ()
assert book.position.net == D("3.976")
```

## Input contract

Process events one at a time with `book.apply(event)`. Each call returns
a tuple of new fills. Prices, quantities, fees and rates use finite
`decimal.Decimal` values. Construct them from strings or integers.

| Event | Meaning |
|---|---|
| `Trade(symbol, sequence, aggressor, price, quantity)` | An individual eligible print. The aggressor is the incoming buyer or seller. Also updates the valuation mark. |
| `Snapshot(symbol, sequence, bids, asks)` | Full observed depth as tuples of (price, size) pairs. Omitted levels disappear. |
| `DepthUpdate(symbol, sequence, bids=(), asks=())` | Absolute replacement sizes after a snapshot. Zero deletes the level. |
| `Mark(symbol, sequence, price)` | Revalue the position without matching. |
| `Funding(symbol, sequence, mark, rate)` | Credit or debit the current signed position at a single settlement and update its mark. |

Use one serialized writer per book. A command becomes effective immediately
after the last accepted event. Submit it at its simulated arrival time.
The first event may use any nonnegative integer. Each subsequent event must
advance by one. Route symbols separately. Validate gaps, duplicates and
snapshot boundaries in each native feed before merging channels and assigning
local sequence numbers. Independent exchange channels may use different IDs.
Renumbering a broken source feed cannot recover missing prints.

A duplicate or late sequence raises `SequenceError`. A forward gap rejects
the event and sets `synchronized` to false. Order commands are blocked.
Replay from the next expected sequence through the rejected event, inclusive.
A fresh depth snapshot alone cannot recover intervening executions. If replay
is unavailable, start a new book with reconciled positions and orders.
The prior book still exposes its last state, which may be stale.

## Execution evidence

| Evidence | Rule |
|---|---|
| `trade_through` | A resting bid needs an aggressive sale strictly below its limit. A resting ask needs an aggressive purchase strictly above it. The model executes at the resting limit and charges the maker rate. |
| `depth` | An incoming market or marketable limit order consumes currently available external levels, best first, at each level's price. The model charges the taker rate. |
| No fill | A print exactly at the limit records `last_touch`. A change in the best quote, a mark, a funding event or a disappearing level cannot close a resting order. |

Each print has one shared volume budget for simulated orders. Better prices
have priority, then earlier orders at the same price. A level may be crossed
by the public quote while a simulated order still rests there. Check
`level.external` and `level.own` separately. The visible book is a replay
with simulated orders overlaid.

These are conditional simulations. They assume a continuous price-priority
market, an eligible small order already accepted at the venue, complete
ordered prints and no change to the observed market path from its presence.
A public stream cannot establish actual queue rank, network latency or
acceptance. Exclude auctions, off-book prints, restricted liquidity and
aggregates that obscure price priority. Only a venue execution report
confirms a live fill. Candle highs and lows do not meet the input contract.

## Visible liquidity and order lifecycle

```python
from decimal import Decimal as D
from sequentialist_markets import DepthUpdate, PaperBook, Snapshot

book = PaperBook("X")
book.apply(Snapshot("X", 10, bids=((D(7), D(2)),),
                    asks=((D(8), D(1)), (D(9), D(2)))))
result = book.submit("request", "buy", D(4), limit=D(8))
assert result.fills[0].evidence == "depth"
assert result.order.status == "partial"
assert book.depth().bids[0].own == D(3)
book.apply(DepthUpdate("X", 11, asks=((D(8), D(0)),)))
assert book.cancel("request").remaining == D(3)
```

- A limit order rests until filled or cancelled. A market order requires a
  snapshot and cancels any remainder immediately. A trade-only feed supports
  passive limit orders. Supply up-to-date depth for taking liquidity.
- Public prints clear better external levels on the passive side and debit
  the printed level. A repeated quote cannot restore spent units. At a
  surviving level only an increase in reported size adds capacity. A level
  removed and later reintroduced receives its newly reported size.
- `post_only=True` rejects marketable submissions. The book rejects orders
  that could cross an opposite local order, including a market order while
  any opposite local order is live.
- `reduce_only=True` requires opposing exposure and a size no larger than
  that exposure on submission. Execution is capped again at match time.
  When the original position closes, stale exit orders are cancelled.
- `open_orders` contains live orders. `order(id)` looks up a current or
  retained terminal order. Returned orders and depth are immutable snapshots.
  `remaining` is the unfilled amount, even on a cancelled order.
- `history` bounds both `recent_fills` and `closed_orders` independently
  (default 1024 each). An evicted ID is no longer checked for duplicates.
  Use unique IDs and save the fills returned from both `submit` and `apply`
  for a durable audit trail.

## Accounting and multiple symbols

`Position.qty` is signed. Positive units are long. Realized P&L uses
weighted average cost. An execution can reduce, close or reverse exposure.
`Fill.closed_position` includes a reversal. Check `Fill.position_after`
to distinguish a flat account from a new opposite position. The initial fill
provides a mark only if no prior mark exists. Subsequent fills preserve the
mark. Use explicit marks when trade prices do not reflect the desired valuation.

`net = realized + unrealized - fees + funding` in quote units. Funding is
signed, and a negative fee is a rebate. Balances, collateral, liquidation,
interest, FX and contract multipliers are outside this model.

```python
from decimal import Decimal as D
from sequentialist_markets import Mark, PaperBook, PaperPortfolio, Position

books = PaperPortfolio([
    PaperBook("X", position=Position(qty=D(2), average_price=D(10))),
    PaperBook("Y", position=Position(qty=D(-1), average_price=D(5))),
])
for event in (Mark("X", 8, D(11)), Mark("Y", 41, D(4))):
    books.apply(event)
assert books.synchronized
assert books.pnl.net == D(3)
```

Use a common quote currency. `books[symbol]` exposes the individual book.
A portfolio uses each symbol's latest mark. Synchronized sequence numbers
do not establish simultaneous market observations.
