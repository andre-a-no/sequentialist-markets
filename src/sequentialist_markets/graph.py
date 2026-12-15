"""Stateless, typed computations over an immutable portfolio snapshot."""

from __future__ import annotations

import operator
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException
from graphlib import CycleError, TopologicalSorter
from types import MappingProxyType
from typing import TYPE_CHECKING

from .feed import DepthUpdate, Funding, Mark, Snapshot, Trade
from .pnl import _add, _product, _ratio

if TYPE_CHECKING:
    from .strategy import Context

NodeValue = Decimal | bool | None
_Compute = Callable[["Context", Mapping[str, NodeValue]], NodeValue]
_EVENTS = {
    "trade": Trade,
    "snapshot": Snapshot,
    "depth_update": DepthUpdate,
    "mark": Mark,
    "funding": Funding,
}
_ARITHMETIC = {
    "add": _add,
    "sub": lambda a, b: _add(a, b.copy_negate()),
    "mul": _product,
    "div": lambda a, b: _ratio(a, b) if b else None,
    "abs": Decimal.copy_abs,
}
_COMPARE = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}


def parse_decimal(value: object) -> Decimal:
    """Parse a JSON integer or decimal string without passing through a float."""
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, str) and re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value
    ):
        try:
            result = Decimal(value)
            if result.is_finite():
                return result
        except DecimalException:
            pass
    raise ValueError("expected an integer or a finite decimal string")


def _name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a nonempty string")
    return value


def _fields(spec: dict, *required: str, optional: tuple[str, ...] = ()) -> None:
    keys = {"op", *required}
    if not keys <= spec.keys() or spec.keys() - keys - set(optional):
        raise ValueError(f"{spec['op']} requires {('op', *required)}, optional {optional}")


def _source(spec: dict) -> tuple[str, _Compute, int]:
    """Return output type, reader and required per-symbol history."""
    op = spec["op"]
    if op == "const":
        _fields(spec, "value")
        value = spec["value"]
        if type(value) is bool:
            return "bool", lambda c, v: value, 0
        number = parse_decimal(value)
        return "number", lambda c, v: number, 0
    if op == "event":
        _fields(spec, "type", optional=("symbol",))
        event_type = _EVENTS.get(_name(spec["type"]))
        if event_type is None:
            raise ValueError("unknown event type")
        symbol = _name(spec["symbol"]) if "symbol" in spec else None
        return (
            "bool",
            lambda c, v: isinstance(c.event, event_type)
            and (symbol is None or c.event.symbol == symbol),
            0,
        )
    if op in ("mark", "position", "bid", "ask"):
        _fields(spec, "symbol")
        symbol = _name(spec["symbol"])
        if op == "mark":
            return "number", lambda c, v: c[symbol].position.mark, 0
        if op == "position":
            return "number", lambda c, v: c[symbol].position.qty, 0

        def quote(context, values):
            depth = context[symbol].depth
            levels = depth.bids if op == "bid" else depth.asks
            return next((level.price for level in levels if level.external), None)

        return "number", quote, 0
    if op in ("min", "max", "mean", "lag"):
        key = "periods" if op == "lag" else "window"
        _fields(spec, "symbol", key)
        symbol = _name(spec["symbol"])
        size = spec[key]
        if type(size) is not int:
            raise ValueError(f"{key} must be an integer")
        needed = size + 1 if op == "lag" else size
        if not 1 <= needed <= sys.maxsize:
            raise ValueError("expected a positive window or nonnegative lag")

        def read(context, values):
            prices = context[symbol].prices
            if len(prices) < needed:
                return None
            if op == "lag":
                return prices[-needed]
            sample = prices[-needed:]
            if op == "mean":
                return _ratio(_add(*sample), Decimal(needed))
            return min(sample) if op == "min" else max(sample)

        return "number", read, needed
    raise ValueError(f"unknown operation {op!r}")


def _expression(spec: dict, args: tuple[str, ...], types: dict[str, str]) -> tuple[str, _Compute]:
    _fields(spec, "args")
    op = spec["op"]
    kinds = tuple(types[arg] for arg in args)
    if op == "available" and len(args) == 1:
        return "bool", lambda c, v: v[args[0]] is not None
    if op == "if" and len(args) == 3 and kinds[0] == "bool" and kinds[1] == kinds[2]:
        cond, left, right = args
        return kinds[1], lambda c, v: None if v[cond] is None else v[left if v[cond] else right]
    if op in ("and", "or") and kinds == ("bool", "bool"):
        # A known false decides AND, a known true decides OR.
        decisive = op == "or"

        def combine(context, values):
            a, b = values[args[0]], values[args[1]]
            if a is decisive or b is decisive:
                return decisive
            return None if a is None or b is None else not decisive

        return "bool", combine
    if op == "not" and kinds == ("bool",):
        fn = operator.not_
    elif op == "eq" and len(args) == 2 and kinds[0] == kinds[1]:
        fn = operator.eq
    elif op in _ARITHMETIC and kinds == ("number",) * (1 if op == "abs" else 2):
        fn = _ARITHMETIC[op]
    elif op in _COMPARE and kinds == ("number", "number"):
        fn = _COMPARE[op]
    else:
        raise ValueError(f"unknown operation or wrong argument types for {op!r}: {kinds}")

    result_type = "number" if op in _ARITHMETIC else "bool"
    if len(args) == 1:
        key = args[0]
        return result_type, lambda c, v: None if v[key] is None else fn(v[key])

    left, right = args

    def apply(context, values):
        a, b = values[left], values[right]
        return None if a is None or b is None else fn(a, b)

    return result_type, apply


@dataclass(frozen=True, slots=True)
class ComputationGraph:
    """Compile named nodes once. Each evaluation gets its own read-only result."""

    order: tuple[str, ...]
    dependencies: Mapping[str, tuple[str, ...]]
    types: Mapping[str, str]
    symbols: frozenset[str]
    history: int
    _steps: tuple[_Compute, ...] = field(repr=False)

    def __init__(self, nodes: dict) -> None:
        if not isinstance(nodes, dict):
            raise ValueError("nodes must be an object")
        dependencies = {}
        for name, spec in nodes.items():
            _name(name)
            if not isinstance(spec, dict) or "op" not in spec:
                raise ValueError(f"node {name!r} requires an op")
            _name(spec["op"])
            args = spec.get("args", [])
            if not isinstance(args, list):
                raise ValueError(f"node {name!r} requires an array of references")
            for ref in args:
                if _name(ref) not in nodes:
                    raise ValueError(f"unknown node {ref!r} in {name!r}")
            dependencies[name] = tuple(args)
        try:
            order = tuple(TopologicalSorter(dependencies).static_order())
        except CycleError as error:
            raise ValueError(f"node cycle: {' -> '.join(error.args[1])}") from error

        types = {}
        steps = []
        symbols = set()
        history = 0
        for name in order:
            spec = nodes[name]
            try:
                if "args" in spec:
                    kind, compute = _expression(spec, dependencies[name], types)
                else:
                    kind, compute, needed = _source(spec)
                    history = max(history, needed)
                    if "symbol" in spec:
                        symbols.add(spec["symbol"])
            except ValueError as error:
                raise ValueError(f"node {name!r}: {error}") from error
            types[name] = kind
            steps.append(compute)
        object.__setattr__(self, "order", order)
        object.__setattr__(self, "dependencies", MappingProxyType(dependencies))
        object.__setattr__(self, "types", MappingProxyType(types))
        object.__setattr__(self, "symbols", frozenset(symbols))
        object.__setattr__(self, "history", history)
        object.__setattr__(self, "_steps", tuple(steps))

    def evaluate(self, context: Context) -> Mapping[str, NodeValue]:
        """Return None for missing observations, incomplete windows or division by zero."""
        values = {}
        for name, compute in zip(self.order, self._steps):
            values[name] = compute(context, values)
        return MappingProxyType(values)
