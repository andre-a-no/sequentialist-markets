"""Decimal arithmetic for linear contracts."""

from decimal import Decimal, localcontext


def _finite(*values: Decimal) -> None:
    for value in values:
        if not isinstance(value, Decimal):
            raise TypeError("use Decimal inputs")
        if not value.is_finite():
            raise ValueError("all amounts must be finite")


def round_quantity(quantity: Decimal, step: Decimal) -> Decimal:
    """Floor a nonnegative amount to an arbitrary positive lot multiple."""
    _finite(quantity, step)
    if quantity < 0 or step <= 0:
        raise ValueError("quantity must be nonnegative and step must be positive")
    if quantity < step:
        return Decimal(0)
    # Allow a large quotient even in a low-precision monetary context.
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, quantity.adjusted() - step.as_tuple().exponent + 2)
        return (quantity // step) * step


def funding_cashflow(quantity: Decimal, mark: Decimal, rate: Decimal) -> Decimal:
    """Return the signed cash receipt at one linear funding settlement.

    Quantity is in base units, positive for long exposure. Mark is the
    positive quote price and rate is a signed fraction for this settlement.
    Positive rates charge longs. Positive output denotes a credit.
    """
    _finite(quantity, mark, rate)
    if mark <= 0:
        raise ValueError("mark must be positive")
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, sum(len(v.as_tuple().digits) for v in (quantity, mark, rate)))
        return -quantity * mark * rate
