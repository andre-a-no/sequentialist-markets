"""Portfolio checks for signed target quantities, including pending orders."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal

from .contracts import _finite
from .pnl import _add, _product
from .strategy import Context


def long_only(context: Context, goals: Mapping[str, Decimal]) -> str | None:
    """Block new or larger shorts while allowing an existing short to unwind."""
    for symbol, goal in goals.items():
        _finite(goal)
        if goal < 0 and goal < context[symbol].position.qty:
            return f"long_only rejects a new or larger short in {symbol}"
    return None


def max_gross(limit: Decimal) -> Callable[[Context, Mapping[str, Decimal]], str | None]:
    """Cap gross marked exposure in a shared quote currency.

    With at most one working order per symbol, the largest possible absolute
    quantity is at one of the two endpoints. Count both sides of a rotation
    until the exit actually fills. A plan that only holds or reduces positions
    may proceed even with missing marks or an existing breach.
    """
    _finite(limit)
    if limit <= 0:
        raise ValueError("gross limit must be positive")

    def guard(context: Context, goals: Mapping[str, Decimal]) -> str | None:
        _finite(*goals.values())
        for symbol, goal in goals.items():
            qty = context[symbol].position.qty
            if not min(qty, 0) <= goal <= max(qty, 0):
                break
        else:
            return None

        amounts = []
        for symbol, goal in goals.items():
            position = context[symbol].position
            size = max(position.qty.copy_abs(), goal.copy_abs())
            if size:
                if position.mark is None:
                    return f"max_gross requires a mark for {symbol}"
                amounts.append(_product(size, position.mark))
        gross = _add(*amounts)
        if gross > limit:
            return f"gross exposure {gross} exceeds limit {limit}"
        return None

    return guard
