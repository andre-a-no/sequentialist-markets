"""Portfolio checks for signed target quantities, including pending orders."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal

from .contracts import _finite
from .pnl import _add, _product
from .strategy import Context, ProjectedGoals


def _bounds(
    context: Context, goals: Mapping[str, Decimal]
) -> Mapping[str, tuple[Decimal, Decimal]]:
    _finite(*goals.values())
    if isinstance(goals, ProjectedGoals):
        return goals.bounds
    # Plain mappings describe a single final target per symbol.
    return {
        s: (min(context[s].position.qty, q), max(context[s].position.qty, q))
        for s, q in goals.items()
    }


def long_only(context: Context, goals: Mapping[str, Decimal]) -> str | None:
    """Block new or larger shorts while allowing an existing short to unwind."""
    for symbol, (low, _) in _bounds(context, goals).items():
        if low < min(0, context[symbol].position.qty):
            return f"long_only rejects a new or larger short in {symbol}"
    return None


def max_gross(limit: Decimal) -> Callable[[Context, Mapping[str, Decimal]], str | None]:
    """Cap gross marked exposure in a shared quote currency.

    Use the larger exposure from filling only buys or only sells.
    Count both sides of a rotation until the exit actually fills.
    A plan that only holds or reduces positions
    may proceed even with missing marks or an existing breach.
    """
    _finite(limit)
    if limit <= 0:
        raise ValueError("gross limit must be positive")

    def guard(context: Context, goals: Mapping[str, Decimal]) -> str | None:
        bounds = _bounds(context, goals)
        for symbol, (low, high) in bounds.items():
            qty = context[symbol].position.qty
            if low < min(qty, 0) or high > max(qty, 0):
                break
        else:
            return None

        amounts = []
        for symbol, (low, high) in bounds.items():
            position = context[symbol].position
            size = max(low.copy_abs(), high.copy_abs())
            if size:
                if position.mark is None:
                    return f"max_gross requires a mark for {symbol}"
                amounts.append(_product(size, position.mark))
        gross = _add(*amounts)
        if gross > limit:
            return f"gross exposure {gross} exceeds limit {limit}"
        return None

    return guard
