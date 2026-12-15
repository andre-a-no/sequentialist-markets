"""Reconcile keyed levels on the same book and bound independent fills."""

import unittest
from decimal import Decimal as D

from sequentialist_markets import (
    Cancel,
    DepthUpdate,
    Funding,
    Grid,
    GridLevel,
    Mark,
    PaperBook,
    Position,
    Snapshot,
    StrategyBuilder,
    Target,
    Trade,
    long_only,
    max_gross,
    on,
)


BID = GridLevel("bid", "buy", D(2), D(10))
ASK = GridLevel("ask", "sell", D(2), D(12))
PAIR = Grid("X", (BID, ASK))


class GridTests(unittest.TestCase):
    def test_invalid_levels_and_conflicting_actions(self):
        for key, side, size, price in [
            (" ", "buy", D(1), D(2)),
            ("a", "bid", D(1), D(2)),
            ("a", "buy", D(0), D(2)),
            ("a", "sell", D(2), D("NaN")),
            ("a", "sell", D(2), D(-1)),
        ]:
            with self.subTest(key=key, side=side, size=size, price=price):
                with self.assertRaises(ValueError):
                    GridLevel(key, side, size, price)
        with self.assertRaises(TypeError):
            GridLevel("a", "buy", 1.0, D(10))
        with self.assertRaises(ValueError):
            Grid("X", ())
        with self.assertRaises(ValueError):
            Grid("X", (BID, GridLevel("bid", "sell", D(1), D(12))))
        with self.assertRaises(ValueError):
            StrategyBuilder().when("mixed", on(Mark), PAIR, Cancel("X"))

    def test_strict_shared_print_price_then_fifo_and_partial_reentry(self):
        book = PaperBook("X", maker_fee=D(".01"), history=1)
        far = GridLevel("far", "buy", D(2), D(9))
        twin = GridLevel("twin", "buy", D(2), D(10))
        grid = Grid("X", (far, BID, twin, ASK))
        run = StrategyBuilder().when("grid", on(Trade), grid).build().start([book])
        first = run.apply(Trade("X", 0, "sell", D(8), D(20)))
        self.assertEqual(first.fills, ())
        ids = {c.key: c.order.order_id for c in first.changes}
        self.assertEqual(ids, {o.key: o.order_id for o in book.open_orders})
        self.assertEqual(run.apply(Trade("X", 1, "sell", D(10), D(8))).fills, ())
        partial = run.apply(Trade("X", 2, "sell", D(8), D(3)))
        self.assertEqual([f.key for f in partial.fills], ["bid", "twin"])
        self.assertEqual(
            [(f.order_id, f.quantity) for f in partial.fills], [(ids["bid"], 2), (ids["twin"], 1)]
        )
        changes = {c.key: c for c in partial.changes}
        self.assertEqual(changes["twin"].status, "keep")
        self.assertEqual(changes["twin"].order.remaining, 1)
        new_bid = changes["bid"].order.order_id
        self.assertNotEqual(new_bid, ids["bid"])
        # Re-entry joins behind the partially filled order, ahead of the cheaper bid.
        sweep = run.apply(Trade("X", 3, "sell", D(8), D(4)))
        self.assertEqual(
            [(f.order_id, f.quantity) for f in sweep.fills],
            [(ids["twin"], 1), (new_bid, 2), (ids["far"], 1)],
        )
        self.assertEqual((book.position.qty, sweep.pnl.fees), (7, D(".69")))
        self.assertEqual(len(book.open_orders), 4)

    def test_reprice_preserves_other_levels_queue_position(self):
        book = PaperBook("X", fill_mode="queue")
        moving = GridLevel("move", "buy", lambda c: D(1), lambda c: c["X"].position.mark or D(9))
        grid = Grid("X", (moving, BID))
        run = StrategyBuilder().when("grid", lambda c: True, grid).build().start([book])
        run.apply(Snapshot("X", 0, ((D(10), D(1)),), ()))
        moving_order, bid = book.open_orders
        run.apply(DepthUpdate("X", 1, bids=((D(10), D(6)),)))
        changes = {c.key: c for c in run.apply(Mark("X", 2, D(10))).changes}
        self.assertEqual(changes["move"].status, "replace")
        self.assertEqual(changes["move"].cancelled.order_id, moving_order.order_id)
        self.assertEqual(changes["move"].order.external_ahead, 6)
        self.assertEqual(changes["bid"].order.external_ahead, 1)
        (fill,) = run.apply(Trade("X", 3, "sell", D(10), D(2))).fills
        self.assertEqual((fill.order_id, fill.quantity), (bid.order_id, 1))

    def test_remove_stale_levels_before_crossing_the_old_grid_and_cancel_all(self):
        book = PaperBook("X")
        moved = Grid(
            "X", (GridLevel("bid", "buy", D(2), D(13)), GridLevel("b", "buy", D(1), D(11)))
        )
        run = (
            StrategyBuilder()
            .when("initial", on(Mark), PAIR)
            .when("shift", on(Snapshot), moved)
            .when("stop", on(Funding), Cancel("X"))
            .build()
            .start([book])
        )
        run.apply(Mark("X", 0, D(11)))
        step = run.apply(Snapshot("X", 1, (), ()))
        self.assertEqual(
            {c.key: c.status for c in step.changes},
            {"bid": "replace", "ask": "cancel", "b": "submit"},
        )
        self.assertEqual({o.limit for o in book.open_orders}, {11, 13})
        stop = run.apply(Funding("X", 2, D(12), D(0)))
        self.assertEqual({c.key for c in stop.changes if c.status == "cancel"}, {"bid", "b"})
        self.assertEqual(book.open_orders, ())

    def test_target_and_grid_replace_each_other_even_at_identical_price(self):
        book = PaperBook("X")
        run = (
            StrategyBuilder()
            .when("initial", on(Mark), PAIR)
            .when("single", on(Snapshot), Target("X", D(2), limit=D(10)))
            .build()
            .start([book])
        )
        run.apply(Mark("X", 0, D(11)))
        old = book.open_orders
        run.apply(Snapshot("X", 1, (), ()))
        (target,) = book.open_orders
        self.assertIsNone(target.key)
        self.assertTrue(all(book.order(o.order_id).status == "cancelled" for o in old))
        run.apply(Mark("X", 2, D(11)))
        self.assertEqual(book.order(target.order_id).status, "cancelled")
        self.assertEqual(len(book.open_orders), 2)

    def test_rejected_grid_preserves_old_orders_and_other_symbols(self):
        exit_one = GridLevel("exit", "sell", D(1), D(14), reduce_only=True)
        exit_two = GridLevel("exit2", "sell", D(2), D(15), reduce_only=True)
        for bad in [
            Grid("X", (BID, GridLevel("lock", "sell", D(1), D(10)))),
            Grid("X", (BID, GridLevel("take", "buy", D(1), D(13)))),
            Grid("X", (exit_one, exit_two)),
        ]:
            with self.subTest(grid=bad):
                x, y = PaperBook("X", position=Position(D(2), D(11))), PaperBook("Y")
                run = (
                    StrategyBuilder()
                    .when("initial", on(Mark), PAIR)
                    .when("invalid", on(Snapshot), Target("Y", D(1), limit=D(8)), bad)
                    .build()
                    .start([x, y])
                )
                run.apply(Mark("X", 0, D(11)))
                old = x.open_orders
                step = run.apply(Snapshot("X", 1, (), ((D(13), D(3)),)))
                self.assertTrue(step.reason)
                self.assertEqual((step.changes, step.fills), ((), ()))
                self.assertEqual((x.open_orders, y.open_orders), (old, ()))

    def test_balanced_grid_still_has_short_and_gross_exposure(self):
        for guard in (long_only, max_gross(D(21))):
            book = PaperBook("X")
            run = StrategyBuilder().when("pair", on(Mark), PAIR).guard(guard).build().start([book])
            self.assertTrue(run.apply(Mark("X", 0, D(11))).reason)
            self.assertEqual(book.open_orders, ())

    def test_partial_reduce_only_exit_reserves_just_the_remainder(self):
        x = PaperBook("X", position=Position(D(3), D(10)))
        first = GridLevel("a", "sell", D(2), D(11), reduce_only=True)
        second = GridLevel(
            "b", "sell", D(1), lambda c: c["X"].position.mark + D(2), reduce_only=True
        )
        run = (
            StrategyBuilder()
            .when("exit", on(Mark), Grid("X", (first, second)))
            .guard(long_only)
            .build()
            .start([x])
        )
        run.apply(Mark("X", 0, D(10)))
        run.apply(Trade("X", 1, "buy", D(14), D(1)))
        moved = run.apply(Mark("X", 2, D(11)))
        self.assertEqual([c.status for c in moved.changes], ["keep", "replace"])
        closed = run.apply(Trade("X", 3, "buy", D(14), D(4)))
        self.assertEqual([f.quantity for f in closed.fills], [1, 1])
        self.assertEqual(x.position.qty, 0)
        self.assertIn("reduce-only", run.apply(Mark("X", 4, D(10))).reason)
        self.assertEqual(x.open_orders, ())

    def test_keys_are_local_to_each_symbol(self):
        x, y = PaperBook("X"), PaperBook("Y")
        run = (
            StrategyBuilder()
            .when("pair", on(Mark, "Y"), PAIR, Grid("Y", (BID, ASK)))
            .when("one", on(Mark, "X"), Grid("X", (BID,)))
            .build()
            .start([x, y])
        )
        run.apply(Mark("Y", 1, D(11)))
        first, _ = x.open_orders
        prior = y.open_orders
        step = run.apply(Mark("X", 1, D(11)))
        self.assertEqual({c.key: c.status for c in step.changes}, {"bid": "keep", "ask": "cancel"})
        self.assertEqual(x.open_orders, (first,))
        self.assertEqual(y.open_orders, prior)

    def test_other_symbol_reserves_only_unfilled_remainders_after_partial_fill(self):
        seen = []

        def capture(ctx, goals):
            seen.append((goals["X"], goals.bounds["X"]))
            with self.assertRaises(TypeError):
                goals.bounds["X"] = (D(0), D(0))

        x, y = PaperBook("X"), PaperBook("Y")
        run = (
            StrategyBuilder()
            .when("pair", on(Mark, "X"), PAIR)
            .when("other", on(Mark, "Y"), Target("Y", D(1), limit=D(3)))
            .guard(capture)
            .guard(max_gross(D(22)))
            .build()
            .start([x, y])
        )
        run.apply(Mark("X", 0, D(11)))
        run.apply(Trade("X", 1, "sell", D(9), D(1)))
        self.assertIn("gross", run.apply(Mark("Y", 0, D(5))).reason)
        self.assertIsNone(run.apply(Mark("Y", 1, D(4))).reason)
        self.assertEqual(seen, [(0, (-2, 2)), (0, (-1, 2)), (0, (-1, 2))])
