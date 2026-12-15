"""Single-writer replay of one linear instrument with configurable passive fills."""

from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

from .contracts import _finite, funding_cashflow
from .depth import ZERO, Depth, Level, MarketDepth
from .feed import DepthUpdate, Event, Funding, Mark, Side, Snapshot, Trade
from .pnl import Position, _add, _product


FillMode = Literal["strict", "queue", "touch"]
Evidence = Literal["trade_through", "depth", "queue", "touch"]


class SequenceError(ValueError):
    """The normalized stream contains a duplicate, a gap or a late event."""


def _opposite(side: Side) -> Side:
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    return "sell" if side == "buy" else "buy"


@dataclass(frozen=True, slots=True)
class Order:
    order_id: str
    side: Side
    quantity: Decimal
    limit: Decimal | None
    reduce_only: bool
    after_sequence: int | None
    filled: Decimal = ZERO
    status: Literal["open", "partial", "filled", "cancelled"] = "open"
    last_touch: int | None = None
    cancel_reason: str | None = None
    external_ahead: Decimal | None = None
    key: str | None = None

    @property
    def remaining(self) -> Decimal:
        """Unfilled quantity, including any cancelled remainder."""
        return _add(self.quantity, self.filled.copy_negate())


@dataclass(frozen=True, slots=True)
class Fill:
    symbol: str
    sequence: int
    order_id: str
    side: Side
    quantity: Decimal
    price: Decimal
    fee: Decimal
    evidence: Evidence
    closed_quantity: Decimal
    realized: Decimal
    position_after: Decimal
    key: str | None = None

    @property
    def closed_position(self) -> bool:
        """Whether the whole prior position closed, including a reversal."""
        if not self.closed_quantity:
            return False
        return not self.position_after or (self.position_after > 0) == (self.side == "buy")

    @property
    def liquidity(self) -> str:
        return "taker" if self.evidence == "depth" else "maker"


@dataclass(frozen=True, slots=True)
class Submission:
    order: Order
    fills: tuple[Fill, ...]


class PaperBook:
    """One instrument, a local order queue and a net position.

    Feed events in contiguous local sequence order. Commands take effect
    between events. All prices, quantities and fee rates are Decimals.
    By default a passive fill requires a trade strictly through the limit.
    Select "queue" to debit visible volume ahead on a touch, or "touch"
    to assume first priority over external liquidity at that price.
    Use a single writer and retain returned fills for a permanent ledger.
    """

    def __init__(
        self,
        symbol: str,
        *,
        maker_fee: Decimal = ZERO,
        taker_fee: Decimal = ZERO,
        position: Position | None = None,
        history: int = 1024,
        fill_mode: FillMode = "strict",
    ) -> None:
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol must be a nonempty string")
        if type(history) is not int or history < 1:
            raise ValueError("history must be a positive integer")
        if fill_mode not in ("strict", "queue", "touch"):
            raise ValueError("fill_mode must be strict, queue or touch")
        self._fill_mode = fill_mode
        _finite(maker_fee, taker_fee)
        if position is not None and not isinstance(position, Position):
            raise TypeError("position must be a Position")
        self._symbol = symbol
        self._maker_fee = maker_fee
        self._taker_fee = taker_fee
        self._position = position if position is not None else Position()
        self._sequence: int | None = None
        self._gap_end: int | None = None
        self._market = MarketDepth()
        self._orders: dict[str, Order] = {}
        # Dict insertion order is the time priority within a price level.
        self._queues: dict[Side, dict[Decimal, dict[str, None]]] = {"buy": {}, "sell": {}}
        self._history = history
        self._done: OrderedDict[str, Order] = OrderedDict()
        self._fills: deque[Fill] = deque(maxlen=history)

    @property
    def fill_mode(self) -> FillMode:
        """Passive execution policy for the lifetime of this book."""
        return self._fill_mode

    @property
    def symbol(self) -> str:
        return self._symbol

    @property
    def position(self) -> Position:
        return self._position

    @property
    def sequence(self) -> int | None:
        return self._sequence

    @property
    def has_snapshot(self) -> bool:
        """Distinguish a known empty book from a trade-only feed."""
        return self._market.initialized

    @property
    def synchronized(self) -> bool:
        """False from a detected gap until all missing events have been replayed."""
        return self._gap_end is None

    @property
    def open_orders(self) -> tuple[Order, ...]:
        """Resting orders in submission order, including partial fills."""
        return tuple(self._orders.values())

    @property
    def recent_fills(self) -> tuple[Fill, ...]:
        return tuple(self._fills)

    @property
    def closed_orders(self) -> tuple[Order, ...]:
        return tuple(self._done.values())

    def order(self, order_id: str) -> Order:
        """Look up a live or retained terminal order. Unknown IDs raise KeyError."""
        if order_id in self._orders:
            return self._orders[order_id]
        return self._done[order_id]

    def depth(self) -> Depth:
        """Return an immutable best-first view of both sides."""
        def levels(side: Side) -> tuple[Level, ...]:
            external = self._market.sides[side].remaining
            queues = self._queues[side]
            prices = sorted(external.keys() | queues.keys(), reverse=side == "buy")
            return tuple(
                Level(price, external.get(price, ZERO),
                      _add(*(self._orders[k].remaining for k in queues.get(price, ()))))
                for price in prices
            )

        return Depth(levels("buy"), levels("sell"))

    def _finish(self, order: Order) -> None:
        key = order.order_id
        if self._orders.pop(key, None) is not None:
            assert order.limit is not None
            levels = self._queues[order.side]
            del levels[order.limit][key]
            if not levels[order.limit]:
                del levels[order.limit]
        self._done[key] = order
        if len(self._done) > self._history:
            self._done.popitem(last=False)

    def _cancel(self, order: Order, reason: str) -> Order:
        closed = replace(order, status="cancelled", cancel_reason=reason)
        self._finish(closed)
        return closed

    def _require_sync(self) -> None:
        if not self.synchronized:
            raise SequenceError("replay missing events before issuing commands")

    def cancel(self, order_id: str) -> Order:
        """Cancel the unfilled part of a live order immediately."""
        self._require_sync()
        return self._cancel(self._orders[order_id], "user")

    def _can_reduce(self, side: Side) -> bool:
        return self.position.qty > 0 if side == "sell" else self.position.qty < 0

    def _execute(
        self, order: Order, quantity: Decimal, price: Decimal, sequence: int, *, evidence: Evidence
    ) -> tuple[Order, Fill]:
        maker = evidence != "depth"
        before = self.position
        closed = min(quantity, before.qty.copy_abs()) if self._can_reduce(order.side) else ZERO
        fee = _product(_product(quantity, price), self._maker_fee if maker else self._taker_fee)
        signed = quantity if order.side == "buy" else quantity.copy_negate()
        after = before.fill(signed, price, fee)
        filled = _add(order.filled, quantity)
        order = replace(order, filled=filled, status="filled" if filled == order.quantity else "partial")
        fill = Fill(self.symbol, sequence, order.order_id, order.side, quantity,
                    price, fee, evidence, closed,
                    _add(after.realized, before.realized.copy_negate()), after.qty, order.key)
        self._position = after
        self._fills.append(fill)
        if order.status == "filled":
            self._finish(order)
        elif maker:
            self._orders[order.order_id] = order
        if closed and closed == before.qty.copy_abs():
            # A flat account or a reversal invalidates outstanding exit orders.
            for live in self.open_orders:
                if live.reduce_only and not self._can_reduce(live.side):
                    invalidated = self._cancel(live, "position_closed")
                    if live.order_id == order.order_id:
                        order = invalidated
        return order, fill

    def submit(
        self,
        order_id: str,
        side: Side,
        quantity: Decimal,
        *,
        limit: Decimal | None = None,
        reduce_only: bool = False,
        post_only: bool = False,
        key: str | None = None,
    ) -> Submission:
        """Submit a GTC limit or a depth-limited IOC market order.

        Orders crossing a simulated order of the same account are rejected.
        A limit entered without a depth feed is treated as resting.
        An optional caller label follows the order through its fills.
        The book uses order_id for identity and cancellation.
        """
        self._require_sync()
        other = _opposite(side)
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("order_id must be a nonempty string")
        if key is not None and (not isinstance(key, str) or not key.strip()):
            raise ValueError("key must be a nonempty string")
        if order_id in self._orders or order_id in self._done:
            raise ValueError("duplicate order_id")
        _finite(quantity)
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        if limit is not None:
            _finite(limit)
            if limit <= 0:
                raise ValueError("limit must be positive")
        elif post_only or not self._market.initialized:
            raise ValueError("market orders require a snapshot and cannot be post-only")
        if reduce_only and (not self._can_reduce(side) or quantity > self.position.qty.copy_abs()):
            raise ValueError("reduce-only quantity exceeds opposing exposure")

        def crosses(price: Decimal) -> bool:
            return limit is None or (price <= limit if side == "buy" else price >= limit)

        if any(crosses(p) for p in self._queues[other]):
            raise ValueError("order could self-trade")
        depth = self._market.sides[other]
        best = 0 if side == "buy" else -1
        if post_only and depth.prices and crosses(depth.prices[best]):
            raise ValueError("post-only order would take liquidity")

        order = Order(order_id, side, quantity, limit, reduce_only, self.sequence, key=key)
        fills = []
        while order.remaining and depth.prices and crosses(depth.prices[best]):
            price = depth.prices[best]
            size = min(order.remaining, depth.remaining[price])
            assert self.sequence is not None
            order, fill = self._execute(order, size, price, self.sequence, evidence="depth")
            depth.consume(price, size)
            fills.append(fill)
        if order.remaining:
            if limit is None:
                order = self._cancel(order, "insufficient_depth")
            else:
                if self.fill_mode == "queue" and self._market.initialized:
                    visible = self._market.sides[side].remaining.get(limit, ZERO)
                    order = replace(order, external_ahead=visible)
                self._orders[order_id] = order
                self._queues[side].setdefault(limit, {})[order_id] = None
        return Submission(order, tuple(fills))

    def _refresh_queues(self) -> None:
        # A first snapshot places the visible level ahead. Thereafter adds
        # join the back and size reductions remove volume from the back first.
        for side, levels in self._queues.items():
            external = self._market.sides[side].remaining
            for price, orders in levels.items():
                visible = external.get(price, ZERO)
                for key in orders:
                    order = self._orders[key]
                    if order.external_ahead is None or order.external_ahead > visible:
                        self._orders[key] = replace(order, external_ahead=visible)

    def _trade(self, trade: Trade) -> tuple[Fill, ...]:
        passive = _opposite(trade.aggressor)
        _finite(trade.quantity, trade.price)
        if trade.quantity <= 0 or trade.price <= 0:
            raise ValueError("trade price and quantity must be positive")
        self._position = self.position.marked(trade.price)
        levels = self._queues[passive]
        fills = []
        available = trade.quantity
        # Each order's external_ahead includes the same external prefix.
        # Pay for that prefix only once, even across several local orders.
        spent_ahead = ZERO
        for price in sorted(levels, reverse=passive == "buy"):
            touch = price == trade.price
            through = trade.price < price if passive == "buy" else trade.price > price
            if not (touch or through):
                break
            for key in tuple(levels.get(price, ())):
                live = self._orders.get(key)
                if live is None:  # an earlier fill may have invalidated a reduce-only exit
                    continue
                evidence: Evidence = "trade_through"
                if touch:
                    live = replace(live, last_touch=trade.sequence)
                    self._orders[key] = live
                    if self.fill_mode == "strict":
                        continue
                    if self.fill_mode == "queue":
                        if live.external_ahead is None:
                            continue  # unknown until the first snapshot
                        ahead = _add(live.external_ahead, spent_ahead.copy_negate())
                        debit = min(ahead, available)
                        spent_ahead = _add(spent_ahead, debit)
                        available = _add(available, debit.copy_negate())
                        live = replace(live, external_ahead=_add(ahead, debit.copy_negate()))
                        self._orders[key] = live
                        evidence = "queue"
                    else:
                        evidence = "touch"
                elif live.external_ahead:
                    # A strictly worse print has swept this entire external level.
                    live = replace(live, external_ahead=ZERO)
                    self._orders[key] = live
                if not available:
                    continue
                quantity = min(available, live.remaining)
                if live.reduce_only:
                    quantity = min(quantity, self.position.qty.copy_abs())
                _, fill = self._execute(live, quantity, price, trade.sequence, evidence=evidence)
                fills.append(fill)
                available = _add(available, quantity.copy_negate())

        # Strict replay retains the original public tape. In queue and touch
        # replay the amount diverted to local orders cannot also spend depth.
        external = trade.quantity if self.fill_mode == "strict" else _add(spent_ahead, available)
        self._market.sides[passive].print_at(passive, trade.price, external)
        return tuple(fills)

    def apply(self, event: Event) -> tuple[Fill, ...]:
        """Process one event in normalized, contiguous sequence order.

        On a gap the later event is rejected. Replay from the missing
        sequence through the rejected event to unblock order commands.
        """
        if event.symbol != self.symbol:
            raise ValueError("wrong symbol")
        seq = event.sequence
        if type(seq) is not int or seq < 0:
            raise ValueError("sequence must be a nonnegative integer")
        if self.sequence is not None:
            if seq <= self.sequence:
                raise SequenceError("duplicate or late event")
            if seq != self.sequence + 1:
                self._gap_end = max(self._gap_end or seq, seq)
                raise SequenceError(f"gap, expected sequence {self.sequence + 1}")
        fills: tuple[Fill, ...] = ()
        if isinstance(event, Trade):
            fills = self._trade(event)
        elif isinstance(event, (Snapshot, DepthUpdate)):
            self._market.apply(event)
            if self.fill_mode == "queue":
                self._refresh_queues()
        elif isinstance(event, Mark):
            self._position = self.position.marked(event.price)
        elif isinstance(event, Funding):
            payment = funding_cashflow(self.position.qty, event.mark, event.rate)
            self._position = self.position.marked(event.mark).funded(payment)
        else:
            raise TypeError("unsupported event")
        self._sequence = seq
        if seq == self._gap_end:
            self._gap_end = None
        return fills
