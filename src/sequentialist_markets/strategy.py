"""Ordered portfolio rules and deterministic, single-writer paper execution."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType
from typing import Literal

from .contracts import _finite
from .depth import Depth
from .feed import DepthUpdate, Event, Funding, Mark, Side, Snapshot, Trade
from .paper import Fill, Order, PaperBook
from .pnl import Position, _add, _product
from .portfolio import PaperPortfolio, PortfolioPnL


@dataclass(frozen=True, slots=True)
class BookView:
    """One symbol after the current event, before any new commands."""

    sequence: int | None
    position: Position
    open_orders: tuple[Order, ...]
    depth: Depth
    has_snapshot: bool
    prices: tuple[Decimal, ...]


@dataclass(frozen=True, slots=True)
class Context:
    """All callbacks in a decision see the same read-only values."""

    event: Event
    fills: tuple[Fill, ...]
    books: Mapping[str, BookView]
    pnl: PortfolioPnL | None

    def __getitem__(self, symbol: str) -> BookView:
        return self.books[symbol]


Predicate = Callable[[Context], bool]
Guard = Callable[[Context, Mapping[str, Decimal]], str | None]
Value = Decimal | Callable[[Context], Decimal]


def _name(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("names and symbols must be nonempty strings")


def on(event_type: type[Event], symbol: str | None = None) -> Predicate:
    """Match one normalized event type, optionally on a specific symbol."""
    if event_type not in (Trade, Snapshot, DepthUpdate, Mark, Funding):
        raise ValueError("expected a normalized event type")
    if symbol is not None:
        _name(symbol)
    return lambda c: isinstance(c.event, event_type) and (
        symbol is None or c.event.symbol == symbol
    )


def ready(*symbols: str, prices: int = 0) -> Predicate:
    """Wait for marks and an optional number of buffered prices per symbol."""
    if not symbols:
        raise ValueError("specify at least one symbol")
    for symbol in symbols:
        _name(symbol)
    if type(prices) is not int or prices < 0:
        raise ValueError("prices must be a nonnegative integer")
    return lambda c: all(
        c[s].position.mark is not None and len(c[s].prices) >= prices for s in symbols
    )


def _check_predicates(predicates: tuple[Predicate, ...]) -> None:
    if not predicates or not all(callable(p) for p in predicates):
        raise TypeError("expected one or more predicates")


def all_of(*predicates: Predicate) -> Predicate:
    """Evaluate left to right, stopping at the first false condition."""
    _check_predicates(predicates)
    return lambda c: all(p(c) for p in predicates)


def any_of(*predicates: Predicate) -> Predicate:
    """Evaluate left to right, stopping at the first true condition."""
    _check_predicates(predicates)
    return lambda c: any(p(c) for p in predicates)


def _amount(value: Value, context: Context) -> Decimal:
    result = value(context) if callable(value) else value
    _finite(result)
    return result


@dataclass(frozen=True, slots=True)
class Target:
    """Request a final signed position in base units. Omit limit for market IOC."""

    symbol: str
    quantity: Value
    limit: Value | None = field(default=None, kw_only=True)
    post_only: bool = field(default=False, kw_only=True)
    reduce_only: bool = field(default=False, kw_only=True)

    @classmethod
    def weight(
        cls,
        symbol: str,
        fraction: Value,
        *,
        budget: Value,
        lot: Decimal,
        limit: Value | None = None,
        post_only: bool = False,
        reduce_only: bool = False,
    ) -> Target:
        """Size a linear position from an explicit quote budget at the latest mark."""
        _finite(lot)
        if lot <= 0:
            raise ValueError("lot must be positive")
        if not callable(fraction):
            _finite(fraction)
        if not callable(budget):
            _finite(budget)
            if budget < 0:
                raise ValueError("budget cannot be negative")

        def units(context: Context) -> Decimal:
            mark = context[symbol].position.mark
            if mark is None:
                raise ValueError(f"weight requires a mark for {symbol}")
            total = _amount(budget, context)
            if total < 0:
                raise ValueError("budget cannot be negative")
            weight = _amount(fraction, context)
            # Exact division avoids rounding up to the next lot near a boundary.
            amount = Fraction(total) * abs(Fraction(weight))
            count = amount // (Fraction(lot) * Fraction(mark))
            return _product(Decimal(-count if weight < 0 else count), lot)

        return cls(symbol, units, limit=limit, post_only=post_only, reduce_only=reduce_only)

    def __post_init__(self) -> None:
        _name(self.symbol)
        if not callable(self.quantity):
            _finite(self.quantity)
        if type(self.post_only) is not bool or type(self.reduce_only) is not bool:
            raise TypeError("order flags must be booleans")
        if self.limit is None:
            if self.post_only:
                raise ValueError("post-only requires a limit")
        elif not callable(self.limit):
            _finite(self.limit)
            if self.limit <= 0:
                raise ValueError("limit must be positive")


@dataclass(frozen=True, slots=True)
class Cancel:
    """Withdraw the working order and leave the current position unchanged."""

    symbol: str

    def __post_init__(self) -> None:
        _name(self.symbol)


@dataclass(frozen=True, slots=True)
class _Rule:
    name: str
    condition: Predicate
    actions: tuple[Target | Cancel, ...]


@dataclass(frozen=True, slots=True)
class OrderChange:
    """Outcome for one named symbol. A cancellation has no position target."""

    symbol: str
    target: Decimal | None
    status: Literal["idle", "keep", "cancel", "submit", "replace"]
    order: Order | None = None
    cancelled: Order | None = None


@dataclass(frozen=True, slots=True)
class Step:
    """All event and immediate submission fills, plus the resulting valuation."""

    event: Event
    rule: str | None
    fills: tuple[Fill, ...]
    changes: tuple[OrderChange, ...]
    pnl: PortfolioPnL | None
    reason: str | None = None


class StrategyBuilder:
    """Collect ordered rules and portfolio checks. Build snapshots the configuration."""

    def __init__(self, *, history: int = 0) -> None:
        if type(history) is not int or history < 0:
            raise ValueError("history must be a nonnegative integer")
        self._history = history
        self._rules: dict[str, _Rule] = {}
        self._guards: list[Guard] = []

    def when(self, name: str, condition: Predicate, *actions: Target | Cancel) -> StrategyBuilder:
        """Register a named rule. The first matching rule owns the whole decision."""
        _name(name)
        if name in self._rules:
            raise ValueError("duplicate rule name")
        _check_predicates((condition,))
        if not actions:
            raise ValueError("a rule needs at least one action")
        if not all(isinstance(a, Target | Cancel) for a in actions):
            raise TypeError("expected Target or Cancel")
        if len({a.symbol for a in actions}) != len(actions):
            raise ValueError("at most one action per symbol in a rule")
        self._rules[name] = _Rule(name, condition, actions)
        return self

    def guard(self, check: Guard) -> StrategyBuilder:
        """Register a check returning a rejection reason or None."""
        if not callable(check):
            raise TypeError("guard must be callable")
        self._guards.append(check)
        return self

    def build(self) -> Strategy:
        if not self._rules:
            raise ValueError("a strategy needs at least one rule")
        return Strategy(tuple(self._rules.values()), tuple(self._guards), self._history)


@dataclass(frozen=True, slots=True)
class Strategy:
    """Reusable configuration. Each run owns separate books and price history."""

    _rules: tuple[_Rule, ...]
    _guards: tuple[Guard, ...]
    _history: int

    def start(self, books: Iterable[PaperBook] | PaperPortfolio) -> StrategyRunner:
        """Take exclusive control of books with no pending orders."""
        portfolio = books if isinstance(books, PaperPortfolio) else PaperPortfolio(books)
        return StrategyRunner(self, portfolio)


def _pending(view: BookView) -> Decimal:
    """Final signed quantity if the one outstanding order fills completely."""
    if not view.open_orders:
        return view.position.qty
    (order,) = view.open_orders
    remainder = order.remaining
    return _add(view.position.qty, remainder if order.side == "buy" else remainder.copy_negate())


@dataclass(frozen=True, slots=True)
class _Request:
    target: Target
    side: Side
    size: Decimal
    limit: Decimal | None

    def rejection(self, view: BookView) -> str | None:
        # The previous order on this symbol will be cancelled before submission.
        qty = view.position.qty
        if self.target.reduce_only and (
            self.size > qty.copy_abs() or (qty > 0) != (self.side == "sell")
        ):
            return "reduce-only order would increase or reverse exposure"
        if self.limit is None and not view.has_snapshot:
            return "market order requires a snapshot"
        if self.target.post_only:
            assert self.limit is not None
            levels = view.depth.asks if self.side == "buy" else view.depth.bids
            best = next((level.price for level in levels if level.external), None)
            if best is not None and (
                best <= self.limit if self.side == "buy" else best >= self.limit
            ):
                return "post-only order would take liquidity"
        return None


@dataclass(frozen=True, slots=True)
class _Plan:
    change: OrderChange
    request: _Request | None = None


def _plan(action: Target | Cancel, context: Context) -> _Plan:
    symbol = action.symbol
    view = context[symbol]
    current = view.position.qty
    old = view.open_orders[0] if view.open_orders else None
    goal = None if isinstance(action, Cancel) else _amount(action.quantity, context)
    if goal is None or goal == current:
        return _Plan(OrderChange(symbol, goal, "cancel" if old else "idle"))
    assert isinstance(action, Target)
    delta = _add(goal, current.copy_negate())
    side: Side = "buy" if delta > 0 else "sell"
    size = delta.copy_abs()
    limit = None if action.limit is None else _amount(action.limit, context)
    if limit is not None and limit <= 0:
        raise ValueError("limit must be positive")
    # Post-only describes arrival. It does not change an already resting order.
    if (
        old
        and old.side == side
        and old.remaining == size
        and old.limit == limit
        and old.reduce_only == action.reduce_only
    ):
        return _Plan(OrderChange(symbol, goal, "keep", old))
    return _Plan(
        OrderChange(symbol, goal, "replace" if old else "submit"),
        _Request(action, side, size, limit),
    )


class StrategyRunner:
    """Apply one normalized event at a time, then act on the resulting state."""

    def __init__(self, strategy: Strategy, portfolio: PaperPortfolio) -> None:
        self.portfolio = portfolio
        self._strategy = strategy
        self._symbols = portfolio.symbols
        self._prices = {s: deque(maxlen=strategy._history) for s in self._symbols}
        self._views: dict[str, BookView] = {}
        self._next_id = 0
        self._busy = False
        for rule in strategy._rules:
            for action in rule.actions:
                if action.symbol not in self._prices:
                    raise ValueError(f"unknown symbol {action.symbol} in rule {rule.name}")
        if any(portfolio[s].open_orders for s in self._symbols):
            raise ValueError("start with no open orders")

    def _valuation(self) -> PortfolioPnL | None:
        for s in self._symbols:
            p = self.portfolio[s].position
            if p.qty and p.mark is None:
                return None
        return self.portfolio.pnl

    def _view(self, symbol: str) -> BookView:
        # A foreign symbol's depth can dwarf the event that triggered the rule.
        # Reuse immutable views until that book receives an event or command.
        if symbol in self._views:
            return self._views[symbol]
        b = self.portfolio[symbol]
        view = BookView(
            b.sequence,
            b.position,
            b.open_orders,
            b.depth(),
            b.has_snapshot,
            tuple(self._prices[symbol]),
        )
        self._views[symbol] = view
        return view

    def _order_id(self, book: PaperBook) -> str:
        # A supplied book may have retained terminal IDs from a previous run.
        while True:
            self._next_id += 1
            key = f"strategy-{self._next_id}"
            try:
                book.order(key)
            except KeyError:
                return key

    def _validate(self, context: Context, plans: tuple[_Plan, ...]) -> str | None:
        if not any(p.request for p in plans):
            return None
        goals = {s: _pending(context[s]) for s in self._symbols}
        for plan in plans:
            s = plan.change.symbol
            goal = plan.change.target
            goals[s] = goal if goal is not None else context[s].position.qty
            if plan.request:
                reason = plan.request.rejection(context[s])
                if reason:
                    return f"{s}: {reason}"
        for guard in self._strategy._guards:
            reason = guard(context, MappingProxyType(goals))
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip():
                    raise TypeError("guard must return a nonempty reason or None")
                return reason
        return None

    def _execute(self, plan: _Plan, fills: list[Fill]) -> OrderChange:
        change = plan.change
        if change.status in ("keep", "idle"):
            return change
        book = self.portfolio[change.symbol]
        self._views.pop(change.symbol, None)
        cancelled = None
        if change.status in ("cancel", "replace"):
            cancelled = book.cancel(book.open_orders[0].order_id)
        order = None
        if plan.request:
            req = plan.request
            result = book.submit(
                self._order_id(book),
                req.side,
                req.size,
                limit=req.limit,
                post_only=req.target.post_only,
                reduce_only=req.target.reduce_only,
            )
            order = result.order
            fills.extend(result.fills)
        return OrderChange(change.symbol, change.target, change.status, order, cancelled)

    def apply(self, event: Event) -> Step:
        """Consume the event before evaluation. Record preflight refusals without routing."""
        if self._busy:
            raise RuntimeError("recursive strategy replay is not supported")
        self._busy = True
        try:
            return self._step(event)
        finally:
            self._busy = False

    def _step(self, event: Event) -> Step:
        fills = self.portfolio.apply(event)
        self._views.pop(event.symbol, None)
        if isinstance(event, Trade | Mark):
            self._prices[event.symbol].append(event.price)
        pnl = self._valuation()
        if not self.portfolio.synchronized:
            return Step(event, None, fills, (), pnl, "portfolio is recovering a sequence gap")
        views = MappingProxyType({s: self._view(s) for s in self._symbols})
        context = Context(event, fills, views, pnl)
        for rule in self._strategy._rules:
            if not rule.condition(context):
                continue
            plans = tuple(_plan(a, context) for a in rule.actions)
            reason = self._validate(context, plans)
            if reason:
                return Step(event, rule.name, fills, (), pnl, reason)
            all_fills = list(fills)
            changes = tuple(self._execute(p, all_fills) for p in plans)
            return Step(event, rule.name, tuple(all_fills), changes, self._valuation())
        return Step(event, None, fills, (), pnl)

    def replay(self, events: Iterable[Event]) -> Iterator[Step]:
        """Yield one step per accepted event without reading ahead."""
        for event in events:
            yield self.apply(event)
