"""Replay strategy actions against real paper books on synthetic streams."""

import unittest
from decimal import Decimal as D

from sequentialist_markets import (
    Cancel,
    DepthUpdate,
    Funding,
    Mark,
    PaperBook,
    SequenceError,
    Snapshot,
    StrategyBuilder,
    Target,
    Trade,
)


class StrategyReplayTests(unittest.TestCase):
    def test_signal_cannot_fill_on_triggering_print(self):
        book = PaperBook("X")
        runner = (
            StrategyBuilder()
            .when(
                "bid",
                lambda ctx: isinstance(ctx.event, Trade),
                Target("X", D(2), limit=D(10), post_only=True),
            )
            .build()
            .start([book])
        )
        first = runner.apply(Trade("X", 0, "sell", D(9), D(5)))
        self.assertEqual(first.rule, "bid")
        self.assertEqual(first.fills, ())
        (order,) = book.open_orders
        self.assertEqual(order.after_sequence, 0)
        touch = runner.apply(Trade("X", 1, "sell", D(10), D(2)))
        self.assertEqual(touch.fills, ())
        self.assertEqual(book.order(order.order_id).last_touch, 1)
        final = runner.apply(Trade("X", 2, "sell", D(9), D(5)))
        (fill,) = final.fills
        self.assertEqual((fill.evidence, fill.price, fill.quantity), ("trade_through", 10, 2))
        self.assertEqual(book.open_orders, ())
        self.assertEqual(book.position.qty, 2)

    def test_keep_queue_on_repeat_and_rejoin_after_repricing(self):
        book = PaperBook("X", fill_mode="queue")
        runner = (
            StrategyBuilder()
            .when(
                "quote",
                lambda ctx: True,
                Target(
                    "X", D(3), limit=lambda ctx: ctx["X"].position.mark or D(10), post_only=True
                ),
            )
            .build()
            .start([book])
        )
        runner.apply(Snapshot("X", 0, ((D(10), D(2)), (D(9), D(3))), ()))
        (initial,) = book.open_orders
        # Four units join behind our order. Re-submitting would lose priority.
        runner.apply(DepthUpdate("X", 1, bids=((D(10), D(6)),)))
        partial = runner.apply(Trade("X", 2, "sell", D(10), D(3)))
        (fill,) = partial.fills
        self.assertEqual((fill.order_id, fill.quantity), (initial.order_id, 1))
        (kept,) = book.open_orders
        self.assertEqual((kept.order_id, kept.remaining), (initial.order_id, 2))
        runner.apply(Mark("X", 3, D(9)))
        self.assertEqual(book.order(initial.order_id).status, "cancelled")
        (moved,) = book.open_orders
        self.assertNotEqual(moved.order_id, initial.order_id)
        self.assertEqual((moved.limit, moved.quantity, moved.external_ahead), (9, 2, 3))
        self.assertEqual(runner.apply(Trade("X", 4, "sell", D(9), D(3))).fills, ())
        final = runner.apply(Trade("X", 5, "sell", D(9), D(2)))
        self.assertEqual(final.fills[0].evidence, "queue")
        self.assertEqual(book.position.qty, 3)
        self.assertEqual(book.open_orders, ())

    def test_basket_legs_fill_independently(self):
        x, y = PaperBook("X"), PaperBook("Y")
        runner = (
            StrategyBuilder()
            .when(
                "both",
                lambda ctx: isinstance(ctx.event, Mark) and ctx.event.symbol == "Y",
                Target("X", D(1), limit=D(9)),
                Target("Y", D(-2), limit=D(12)),
            )
            .build()
            .start([x, y])
        )
        runner.apply(Mark("X", 1, D(10)))
        runner.apply(Mark("Y", 1, D(11)))
        first = runner.apply(Trade("X", 2, "sell", D(8), D(1)))
        self.assertIsNone(first.rule)
        self.assertEqual((x.position.qty, y.position.qty), (1, 0))
        self.assertEqual(y.open_orders[0].remaining, 2)
        second = runner.apply(Trade("Y", 2, "buy", D(13), D(2)))
        self.assertEqual((x.position.qty, y.position.qty), (1, -2))
        self.assertEqual(first.pnl.net, -1)
        self.assertEqual(second.pnl.net, -3)

    def test_cancel_leaves_filled_position_until_target_zero(self):
        book = PaperBook("X")
        runner = (
            StrategyBuilder()
            .when(
                "enter", lambda ctx: isinstance(ctx.event, Snapshot), Target("X", D(2), limit=D(10))
            )
            .when("stop", lambda ctx: bool(ctx.fills), Cancel("X"))
            .when(
                "exit",
                lambda ctx: isinstance(ctx.event, DepthUpdate),
                Target("X", D(0), reduce_only=True),
            )
            .build()
            .start([book])
        )
        runner.apply(Snapshot("X", 0, (), ((D(11), D(1)),)))
        stop = runner.apply(Trade("X", 1, "sell", D(9), D(1)))
        self.assertEqual(stop.rule, "stop")
        self.assertEqual(book.open_orders, ())
        self.assertEqual(book.position.qty, 1)
        self.assertEqual(book.order(stop.fills[0].order_id).remaining, 1)
        exit_step = runner.apply(DepthUpdate("X", 2, bids=((D(9), D(1)),)))
        self.assertEqual(exit_step.rule, "exit")
        self.assertTrue(exit_step.fills[0].closed_position)
        self.assertEqual(book.position.qty, 0)
        self.assertEqual(exit_step.pnl.realized, -1)

    def test_one_step_collects_passive_and_reactive_taker_fills(self):
        x, y = PaperBook("X"), PaperBook("Y")
        runner = (
            StrategyBuilder()
            .when("enter", lambda ctx: isinstance(ctx.event, Mark), Target("X", D(2), limit=D(10)))
            .when(
                "respond",
                lambda ctx: bool(ctx.fills),
                Target("Y", lambda ctx: -ctx["X"].position.qty),
            )
            .build()
            .start([x, y])
        )
        runner.apply(Snapshot("Y", 1, ((D(12), D(2)),), ()))
        runner.apply(Mark("X", 0, D(11)))
        step = runner.apply(Trade("X", 1, "sell", D(9), D(1)))
        self.assertEqual(step.rule, "respond")
        self.assertEqual(
            [(f.symbol, f.liquidity, f.quantity) for f in step.fills],
            [("X", "maker", 1), ("Y", "taker", 1)],
        )
        self.assertEqual((x.position.qty, y.position.qty), (1, -1))
        self.assertEqual(x.open_orders[0].remaining, 1)

    def test_market_order_walks_depth_and_cancels_remainder_before_funding(self):
        book = PaperBook("X", taker_fee=D("0.01"))
        runner = (
            StrategyBuilder()
            .when("take", lambda ctx: isinstance(ctx.event, Snapshot), Target("X", D(3)))
            .build()
            .start([book])
        )
        entry, funded = runner.replay(
            [
                Snapshot("X", 0, (), ((D(11), D(1)), (D(10), D(1)))),
                Funding("X", 1, D(12), D("0.01")),
            ]
        )
        self.assertEqual([f.price for f in entry.fills], [10, 11])
        order = book.order(entry.fills[0].order_id)
        self.assertEqual((order.status, order.remaining), ("cancelled", 1))
        self.assertEqual(book.open_orders, ())
        self.assertEqual(entry.pnl.fees, D("0.21"))
        self.assertEqual(entry.pnl.funding, 0)
        self.assertEqual(funded.pnl.funding, D("-0.24"))
        self.assertEqual(funded.pnl.net, D("2.55"))
        self.assertEqual(funded.pnl, runner.portfolio.pnl)

    def test_gap_blocks_other_symbols_until_replay_reaches_rejected_event(self):
        x, y = PaperBook("X"), PaperBook("Y")
        runner = (
            StrategyBuilder()
            .when("bid", lambda ctx: ctx.event.symbol == "Y", Target("Y", D(1), limit=D(7)))
            .build()
            .start([x, y])
        )
        runner.apply(Mark("X", 0, D(9)))
        with self.assertRaises(SequenceError):
            runner.apply(Mark("X", 2, D(10)))
        blocked = runner.apply(Mark("Y", 0, D(8)))
        self.assertTrue(blocked.reason)
        self.assertEqual(y.open_orders, ())
        backfill = runner.apply(Mark("X", 1, D(9)))
        self.assertTrue(backfill.reason)
        self.assertFalse(runner.portfolio.synchronized)
        runner.apply(Mark("X", 2, D(10)))
        self.assertTrue(runner.portfolio.synchronized)
        resumed = runner.apply(Mark("Y", 1, D(8)))
        self.assertEqual(resumed.rule, "bid")
        self.assertEqual(y.open_orders[0].remaining, 1)
