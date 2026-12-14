"""Risk statistics for externally supplied observations."""

from collections.abc import Iterable
from math import isfinite


def max_drawdown(equity: Iterable[float]) -> float:
    """Largest observed peak-to-trough loss as a positive fraction.

    The first observation must be positive. Remaining observations may
    reach zero. The result only reflects the provided sampling frequency.
    """
    peak = worst = 0.0
    for value in equity:
        if not isfinite(value) or value < 0 or (peak == 0 and value == 0):
            raise ValueError("equity must be finite, nonnegative and start above zero")
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak)
    if peak == 0:
        raise ValueError("equity must contain at least one observation")
    return worst
