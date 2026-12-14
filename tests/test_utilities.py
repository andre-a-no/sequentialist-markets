import unittest
from decimal import Decimal, localcontext

from sequentialist_markets import (
    as_of_index,
    funding_cashflow,
    max_drawdown,
    round_quantity,
    walk_forward,
)


class WindowTests(unittest.TestCase):
    def test_sliding_windows_with_gap(self):
        windows = walk_forward(9, history=3, horizon=2, step=2, gap=1)
        self.assertEqual(
            [(w.history, w.evaluation) for w in windows],
            [(slice(0, 3), slice(4, 6)), (slice(2, 5), slice(6, 8))],
        )

    def test_exact_fit_and_short_input(self):
        options = dict(history=2, horizon=1, step=1)
        self.assertEqual(list(walk_forward(2, **options)), [])
        (window,) = walk_forward(3, **options)
        self.assertEqual(window.evaluation, slice(2, 3))

    def test_invalid_sizes(self):
        options = dict(size=8, history=2, horizon=1, step=1, gap=0)
        invalid = {"size": -1, "history": 0, "horizon": 0, "step": 0, "gap": -1}
        for field, value in invalid.items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                list(walk_forward(**{**options, field: value}))

    def test_window_integrity(self):
        for size in range(25):
            for gap in (0, 1, 4):
                windows = walk_forward(size, history=4, horizon=3, step=1, gap=gap)
                for w in windows:
                    self.assertEqual(w.history.stop + gap, w.evaluation.start)
                    self.assertLessEqual(w.evaluation.stop, size)
                    self.assertEqual(w.evaluation.stop - w.evaluation.start, 3)

    def test_as_of_includes_last_tie(self):
        times = [2, 4, 4, 7]
        self.assertIsNone(as_of_index([], 3))
        self.assertIsNone(as_of_index(times, 1))
        self.assertEqual(as_of_index(times, 4), 2)
        self.assertEqual(as_of_index(times, 6), 2)
        self.assertEqual(as_of_index(times, 9), 3)


class QuantityTests(unittest.TestCase):
    def test_rounding_to_multiples(self):
        step = Decimal("0.25")
        for value, expected in (("0.1", "0"), ("1.5", "1.5"), ("1.74", "1.5")):
            result = round_quantity(Decimal(value), step)
            self.assertIsInstance(result, Decimal)
            self.assertEqual(result, Decimal(expected))

    def test_invalid_quantities_and_steps(self):
        for quantity, step in (("-1", "1"), ("1", "0"), ("1", "-1"), ("NaN", "1")):
            with self.subTest(quantity=quantity, step=step), self.assertRaises(ValueError):
                round_quantity(Decimal(quantity), Decimal(step))

    def test_signed_funding(self):
        cases = [
            ("2", "0.01", "-0.4"),
            ("-2", "0.01", "0.4"),
            ("2", "-0.01", "0.4"),
            ("0", "0.01", "0"),
        ]
        for quantity, rate, expected in cases:
            result = funding_cashflow(Decimal(quantity), Decimal("20"), Decimal(rate))
            self.assertIsInstance(result, Decimal)
            self.assertEqual(result, Decimal(expected))

    def test_low_context_precision(self):
        with localcontext() as ctx:
            ctx.prec = 3
            q = round_quantity(Decimal("12345.66"), Decimal("0.07"))
            self.assertEqual(q, Decimal("12345.62"))
            flow = funding_cashflow(Decimal("3.4"), Decimal("56.7"), Decimal("-0.12"))
            self.assertEqual(flow, Decimal("23.1336"))

    def test_invalid_mark(self):
        with self.assertRaises(ValueError):
            funding_cashflow(Decimal("1"), Decimal("0"), Decimal("0.01"))


class DrawdownTests(unittest.TestCase):
    def test_largest_decline_from_a_prior_peak(self):
        self.assertAlmostEqual(max_drawdown([5, 10, 8, 6, 12]), 0.4)
        self.assertEqual(max_drawdown([3, 4, 5]), 0)
        self.assertEqual(max_drawdown([3, 0, 4]), 1)

    def test_stream(self):
        self.assertAlmostEqual(max_drawdown(iter([5, 4, 8, 6, 9])), 0.25)

    def test_invalid_equity(self):
        for values in ([], [0], [1, -1], [1, float("inf")], [float("nan")]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                max_drawdown(values)
