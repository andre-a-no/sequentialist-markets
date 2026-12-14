"""Index operations for chronological sequences."""

from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Window:
    """Half-open slices into a common sequence in ascending time order."""

    history: slice
    evaluation: slice


def walk_forward(
    size: int, *, history: int, horizon: int, step: int, gap: int = 0
) -> Iterator[Window]:
    """Yield fixed-length windows, omitting incomplete evaluations.

    All arguments count observations. The first history starts at zero.
    The gap excludes observations between the two slices. A step smaller
    than the horizon produces overlapping evaluations.
    """
    for name, value, minimum in (
        ("size", size, 0), ("history", history, 1), ("horizon", horizon, 1),
        ("step", step, 1), ("gap", gap, 0),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    last = size - history - gap - horizon
    for start in range(0, last + 1, step):
        end = start + history
        yield Window(slice(start, end), slice(end + gap, end + gap + horizon))


def as_of_index(timestamps: Sequence[T], cutoff: T) -> int | None:
    """Return the last index available at or before cutoff, or None.

    Supply availability times in nondecreasing order with a common clock.
    Ties resolve to the final observation. Sortedness is a precondition
    to preserve logarithmic lookup time on random-access sequences.
    """
    index = bisect_right(timestamps, cutoff)
    return index - 1 if index else None
