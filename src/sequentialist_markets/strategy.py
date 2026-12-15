"""Ordered portfolio rules and deterministic, single-writer paper execution."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType
from typing import Literal

from .contracts import _finite
from .depth import Depth
from .feed import DepthUpdate, Event, Funding, Mark, Side, Snapshot, Trade
from .graph import ComputationGraph, NodeValue
from .paper import Fill, Order, PaperBook
from .pnl import Position, _add, _product
from .portfolio import PaperPortfolio, PortfolioPnL


def _empty_values() -> Mapping[str, NodeValue]:
    return MappingProxyType({})


class _Refusal(ValueError):
    """A valid action cannot be sized from the current observations."""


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
    values: Mapping[str, NodeValue] = field(default_factory=_empty_values)

    def __getitem__(self, symbol: str) -> BookView:
        return self.books[symbol]


@dataclass(frozen=True, slots=True, eq=False)
class ProjectedGoals(Mapping[str, Decimal]):
    """Net quantities after all fills, with per-symbol bounds for partial execution."""

    _net: Mapping[str, Decimal]
    bounds: Mapping[str, tuple[Decimal, Decimal]]

    def __getitem__(self, symbol: str) -> Decimal:
        return self._net[symbol]

    def __iter__(self) -> Iterator[str]:
        return iter(self._net)

    def __len__(self) -> int:
        return len(self._net)


Predicate = Callable[[Context], bool]
Guard = Callable[[Context, ProjectedGoals], str | None]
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
                raise _Refusal(f"weight requires a mark for {symbol}")
            total = _amount(budget, context)
            if total < 0:
                raise _Refusal("budget cannot be negative")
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
class GridLevel:
    """One keyed post-only limit. Quantity specifies its original order size."""

    key: str
    side: Side
    quantity: Value
    limit: Value
    reduce_only: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        _name(self.key)
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        if type(self.reduce_only) is not bool:
            raise TypeError("reduce_only must be a boolean")
        for value in (self.quantity, self.limit):
            if not callable(value):
                _finite(value)
                if value <= 0:
                    raise ValueError("grid quantity and limit must be positive")


@dataclass(frozen=True, slots=True)
class Grid:
    """Reconcile the complete set of working levels for one symbol."""

    symbol: str
    levels: tuple[GridLevel, ...]

    def __post_init__(self) -> None:
        _name(self.symbol)
        levels = tuple(self.levels)
        if not levels:
            raise ValueError("a grid needs at least one level")
        if not all(isinstance(level, GridLevel) for level in levels):
            raise TypeError("expected GridLevel objects")
        if len({level.key for level in levels}) != len(levels):
            raise ValueError("duplicate grid level key")
        object.__setattr__(self, "levels", levels)


@dataclass(frozen=True, slots=True)
class Cancel:
    """Withdraw all working orders on a symbol and leave the position unchanged."""

    symbol: str

    def __post_init__(self) -> None:
        _name(self.symbol)


Action = Target | Grid | Cancel


@dataclass(frozen=True, slots=True)
class _Rule:
    name: str
    condition: Predicate
    actions: tuple[Action, ...]


@dataclass(frozen=True, slots=True)
class OrderChange:
    """Outcome for a position target or a single grid level."""

    symbol: str
    target: Decimal | None
    status: Literal["idle", "keep", "cancel", "submit", "replace"]
    order: Order | None = None
    cancelled: Order | None = None
    key: str | None = None


@dataclass(frozen=True, slots=True)
class Step:
    """All event and immediate submission fills, plus the resulting valuation."""

    event: Event
    rule: str | None
    fills: tuple[Fill, ...]
    changes: tuple[OrderChange, ...]
    pnl: PortfolioPnL | None
    reason: str | None = None
    trace: tuple[tuple[str, NodeValue], ...] = ()

    @property
    def values(self) -> Mapping[str, NodeValue]:
        """Look up node values while keeping the stored record serializable."""
        return MappingProxyType(dict(self.trace))


class StrategyBuilder:
    """Collect ordered rules and portfolio checks. Build snapshots the configuration."""

    def __init__(self, *, history: int = 0, graph: ComputationGraph | None = None) -> None:
        if type(history) is not int or history < 0:
            raise ValueError("history must be a nonnegative integer")
        if graph is not None and not isinstance(graph, ComputationGraph):
            raise TypeError("expected a ComputationGraph")
        self._graph = graph
        self._history = max(history, graph.history if graph is not None else 0)
        self._rules: dict[str, _Rule] = {}
        self._guards: list[Guard] = []

    def when(self, name: str, condition: Predicate, *actions: Action) -> StrategyBuilder:
        """Register a named rule. The first matching rule owns the whole decision."""
        _name(name)
        if name in self._rules:
            raise ValueError("duplicate rule name")
        _check_predicates((condition,))
        if not actions:
            raise ValueError("a rule needs at least one action")
        if not all(isinstance(a, Action) for a in actions):
            raise TypeError("expected Target, Grid or Cancel")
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
        return Strategy(
            tuple(self._rules.values()), tuple(self._guards), self._history, self._graph
        )


@dataclass(frozen=True, slots=True)
class Strategy:
    """Reusable configuration. Each run owns separate books and price history."""

    _rules: tuple[_Rule, ...]
    _guards: tuple[Guard, ...]
    _history: int
    graph: ComputationGraph | None = None

    def start(self, books: Iterable[PaperBook] | PaperPortfolio) -> StrategyRunner:
        """Take exclusive control of books with no pending orders."""
        portfolio = books if isinstance(books, PaperPortfolio) else PaperPortfolio(books)
        return StrategyRunner(self, portfolio)


@dataclass(frozen=True, slots=True)
class _Request:
    side: Side
    size: Decimal
    limit: Decimal | None
    post_only: bool
    reduce_only: bool

    @classmethod
    def pending(cls, order: Order) -> _Request:
        return cls(order.side, order.remaining, order.limit, False, order.reduce_only)

    def matches(self, order: Order) -> bool:
        # A target is a position delta. A grid size belongs to the original
        # order, so an unchanged partial level never jumps back to full size.
        size = order.remaining if order.key is None else order.quantity
        return (
            self.side == order.side
            and self.size == size
            and self.limit == order.limit
            and self.reduce_only == order.reduce_only
        )

    def rejection(self, view: BookView) -> str | None:
        if self.limit is None and not view.has_snapshot:
            return "market order requires a snapshot"
        if self.post_only:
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
    prior: Order | None = None


def _plan(action: Action, context: Context) -> Iterator[_Plan]:
    symbol = action.symbol
    view = context[symbol]
    old = {order.key: order for order in view.open_orders}
    goal = None
    desired: dict[str | None, _Request] = {}
    if isinstance(action, Grid):
        for level in action.levels:
            quantity = _amount(level.quantity, context)
            limit = _amount(level.limit, context)
            if quantity <= 0 or limit <= 0:
                raise _Refusal(f"{symbol} level {level.key} requires positive size and limit")
            desired[level.key] = _Request(level.side, quantity, limit, True, level.reduce_only)
    elif isinstance(action, Target):
        goal = _amount(action.quantity, context)
        delta = _add(goal, view.position.qty.copy_negate())
        if delta:
            limit = None if action.limit is None else _amount(action.limit, context)
            if limit is not None and limit <= 0:
                raise _Refusal(f"{symbol} limit must be positive")
            desired[None] = _Request(
                "buy" if delta > 0 else "sell",
                delta.copy_abs(),
                limit,
                action.post_only,
                action.reduce_only,
            )

    if not desired and not old:
        yield _Plan(OrderChange(symbol, goal, "idle"))
    for key, request in desired.items():
        prior = old.pop(key, None)
        if prior and request.matches(prior):
            yield _Plan(OrderChange(symbol, goal, "keep", prior, key=key))
        else:
            change = OrderChange(symbol, goal, "replace" if prior else "submit", key=key)
            yield _Plan(change, request, prior)
    for key, prior in old.items():
        yield _Plan(OrderChange(symbol, goal, "cancel", key=key), prior=prior)


def _project(context: Context, plans: tuple[_Plan, ...]) -> ProjectedGoals:
    """Preflight the whole basket before cancelling or submitting anything."""
    pending: dict[str, list[_Request]] = {}
    for plan in plans:
        symbol = plan.change.symbol
        orders = pending.setdefault(symbol, [])
        if plan.request:
            reason = plan.request.rejection(context[symbol])
            if reason:
                raise _Refusal(f"{symbol}: {reason}")
            orders.append(plan.request)
        elif plan.change.order:  # Kept levels reserve just their unfilled remainder.
            orders.append(_Request.pending(plan.change.order))

    net, bounds = {}, {}
    for symbol, view in context.books.items():
        qty = view.position.qty
        if symbol in pending:
            orders = pending[symbol]
            bids = [r.limit for r in orders if r.side == "buy" and r.limit is not None]
            asks = [r.limit for r in orders if r.side == "sell" and r.limit is not None]
            if bids and asks and max(bids) >= min(asks):
                raise _Refusal(f"{symbol}: grid orders could self-trade")
            exits = [r for r in orders if r.reduce_only]
            if any((qty > 0) != (r.side == "sell") for r in exits) or (
                _add(*(r.size for r in exits)) > qty.copy_abs()
            ):
                raise _Refusal(f"{symbol}: reduce-only orders exceed opposing exposure")
        else:
            orders = [_Request.pending(o) for o in view.open_orders]
        buys = _add(*(r.size for r in orders if r.side == "buy"))
        sells = _add(*(r.size for r in orders if r.side == "sell")).copy_negate()
        net[symbol] = _add(qty, buys, sells)
        bounds[symbol] = (_add(qty, sells), _add(qty, buys))
    return ProjectedGoals(MappingProxyType(net), MappingProxyType(bounds))


class StrategyRunner:
    """Apply one normalized event at a time, then act on the resulting state."""

    def __init__(self, strategy: Strategy, portfolio: PaperPortfolio) -> None:
        self.portfolio = portfolio
        self._strategy = strategy
        self._symbols = portfolio.symbols
        if strategy.graph is not None:
            unknown = strategy.graph.symbols.difference(self._symbols)
            if unknown:
                raise ValueError(f"unknown symbol in graph: {sorted(unknown)}")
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
        goals = _project(context, plans)
        for guard in self._strategy._guards:
            reason = guard(context, goals)
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip():
                    raise TypeError("guard must return a nonempty reason or None")
                return reason
        return None

    def _execute(self, plans: tuple[_Plan, ...], fills: list[Fill]) -> tuple[OrderChange, ...]:
        # A new bid may cross a stale ask, or vice versa. Remove all stale
        # orders first, leaving untouched levels in their original queues.
        changes = [p.change for p in plans]
        for i, plan in enumerate(plans):
            if plan.prior:
                symbol = plan.change.symbol
                cancelled = self.portfolio[symbol].cancel(plan.prior.order_id)
                self._views.pop(symbol, None)
                changes[i] = replace(changes[i], cancelled=cancelled)
        for i, plan in enumerate(plans):
            req = plan.request
            if req is None:
                continue
            symbol = plan.change.symbol
            book = self.portfolio[symbol]
            result = book.submit(
                self._order_id(book),
                req.side,
                req.size,
                limit=req.limit,
                post_only=req.post_only,
                reduce_only=req.reduce_only,
                key=plan.change.key,
            )
            self._views.pop(symbol, None)
            changes[i] = replace(changes[i], order=result.order)
            fills.extend(result.fills)
        return tuple(changes)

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
        if self._strategy.graph is not None:
            context = replace(context, values=self._strategy.graph.evaluate(context))
        trace = tuple(context.values.items())
        for rule in self._strategy._rules:
            if not rule.condition(context):
                continue
            try:
                plans = tuple(p for action in rule.actions for p in _plan(action, context))
                reason = self._validate(context, plans)
            except _Refusal as error:
                reason = str(error)
            if reason:
                return Step(event, rule.name, fills, (), pnl, reason, trace)
            all_fills = list(fills)
            changes = self._execute(plans, all_fills)
            return Step(
                event,
                rule.name,
                tuple(all_fills),
                changes,
                self._valuation(),
                trace=trace,
            )
        return Step(event, None, fills, (), pnl, trace=trace)

    def replay(self, events: Iterable[Event]) -> Iterator[Step]:
        """Yield one step per accepted event without reading ahead."""
        for event in events:
            yield self.apply(event)
