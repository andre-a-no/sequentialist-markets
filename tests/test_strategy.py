"""Contracts of the rule builder, sizing, validation and independent runs."""

import unittest
from dataclasses import FrozenInstanceError
from decimal import Decimal as D, localcontext

from sequentialist_markets import (
    Cancel,
    Funding,
    Mark,
    PaperBook,
    PaperPortfolio,
    Position,
    Snapshot,
    StrategyBuilder,
    Target,
    Trade,
    all_of,
    any_of,
    long_only,
    max_gross,
    on,
    ready,
)


class BuilderTest(unittest.TestCase):
    def test_bad_configuration_fails_early(self):
        for bad in (True, -1, 0.1):
            with self.assertRaises(ValueError):
                StrategyBuilder(history=bad)
        with self.assertRaises(ValueError):
            StrategyBuilder().build()
        with self.assertRaises(ValueError):
            StrategyBuilder().when("a", on(Trade))
        with self.assertRaises(TypeError):
            StrategyBuilder().when("a", on(Trade), "x")
        with self.assertRaises(ValueError):
            StrategyBuilder().when("a", on(Trade), Target("X", D(1)), Cancel("X"))
        builder = StrategyBuilder().when("a", on(Trade), Cancel("X"))
        with self.assertRaises(ValueError):
            builder.when("a", on(Mark), Cancel("X"))
        with self.assertRaises(TypeError):
            builder.guard(0)
        with self.assertRaises(ValueError):
            Target("X", D(1), post_only=True)
        with self.assertRaises(ValueError):
            Target("X", D("NaN"))
        with self.assertRaises(ValueError):
            Target("X", D(1), limit=D(-1))
        with self.assertRaises(TypeError):
            Target("X", 0.1)
        with self.assertRaises(TypeError):
            Target("X", D(0), reduce_only=1)
        with self.assertRaises(ValueError):
            Target.weight("X", D(1), budget=D(1), lot=D(0))
        with self.assertRaises(ValueError):
            Target.weight("X", D(1), budget=D(-1), lot=D(1))
        with self.assertRaises(TypeError):
            all_of()
        with self.assertRaises(ValueError):
            ready()
        with self.assertRaises(ValueError):
            on(str)

    def test_start_rejects_bad_universe_and_live_orders(self):
        s = StrategyBuilder().when("rule", on(Trade), Cancel("X")).build()
        with self.assertRaisesRegex(ValueError, "unknown symbol"):
            s.start([PaperBook("Y")])
        book = PaperBook("X")
        book.submit("before", "buy", D(1), limit=D(2))
        with self.assertRaisesRegex(ValueError, "open orders"):
            s.start([book])
        self.assertEqual(len(book.open_orders), 1)

    def test_first_match_builder_snapshot_and_independent_runs(self):
        builder = StrategyBuilder().when("first", on(Mark), Cancel("X"))
        first = builder.build()
        second = builder.when(
            "second", any_of(on(Mark), on(Trade)), Target("X", D(1), limit=D(3))
        ).build()
        a = first.start([PaperBook("X")])
        b = second.start([PaperBook("X")])
        self.assertEqual(b.apply(Mark("X", 0, D(5))).rule, "first")
        signal = Trade("X", 1, "sell", D(4), D(1))
        self.assertIsNone(a.apply(signal).rule)
        self.assertEqual(b.apply(signal).rule, "second")
        self.assertEqual(a.portfolio["X"].open_orders, ())
        c = second.start([PaperBook("X")])
        c.apply(signal)
        self.assertEqual(b.portfolio["X"].open_orders, c.portfolio["X"].open_orders)

    def test_bounded_history_is_read_only_and_per_instrument(self):
        contexts = []

        def check(c):
            contexts.append(c)
            return True

        run = (
            StrategyBuilder(history=2)
            .when("watch", all_of(ready("X", "Y", prices=1), on(Mark, "X"), check), Cancel("X"))
            .build()
            .start([PaperBook("X"), PaperBook("Y")])
        )
        list(
            run.replay(
                [
                    Mark("X", 1, D(1)),
                    Trade("Y", 9, "sell", D(2), D(1)),
                    Funding("X", 2, D(8), D(".01")),
                    Mark("X", 3, D(3)),
                    Mark("X", 4, D(4)),
                ]
            )
        )
        self.assertEqual(len(contexts), 2)
        self.assertEqual(contexts[0]["X"].prices, (1, 3))
        self.assertEqual(contexts[1]["X"].prices, (3, 4))
        self.assertEqual(contexts[1]["Y"].prices, (2,))
        self.assertEqual(contexts[0]["X"].position.mark, 3)
        with self.assertRaises(TypeError):
            contexts[0].books["X"] = None
        with self.assertRaises(FrozenInstanceError):
            contexts[0]["X"].position.qty = D(0)

    def test_replay_does_not_read_ahead(self):
        run = StrategyBuilder().when("c", on(Mark), Cancel("X")).build().start([PaperBook("X")])

        def source():
            yield Mark("X", 0, D(1))
            self.fail("read future event")

        result = run.replay(source())
        self.assertIsNone(run.portfolio["X"].sequence)
        self.assertEqual(next(result).event.sequence, 0)

    def test_callback_cannot_advance_runner_before_current_decision(self):
        def condition(c):
            with self.assertRaises(RuntimeError):
                run.apply(Mark("X", c.event.sequence + 1, D(10)))
            return True

        x = PaperBook("X")
        run = (
            StrategyBuilder()
            .when("open", condition, Target("X", D(1), limit=D(9)))
            .guard(max_gross(D(10)))
            .build()
            .start([x])
        )
        run.apply(Mark("X", 1, D(10)))
        self.assertEqual(x.sequence, 1)
        self.assertEqual(len(x.open_orders), 1)
        run.apply(Trade("X", 2, "sell", D(8), D(10)))
        self.assertEqual(x.position.qty, 1)

    def test_weight_uses_shared_budget_and_signed_lot_rounding(self):
        x, y = PaperBook("X"), PaperBook("Y")
        run = (
            StrategyBuilder()
            .when(
                "basket",
                all_of(on(Mark), ready("X", "Y")),
                Target.weight("X", D(".5"), budget=D("99.999"), lot=D(".25"), limit=D(2)),
                Target.weight(
                    "Y",
                    lambda c: D("-.2"),
                    budget=lambda c: D(100) + c.pnl.net,
                    lot=D(".5"),
                    limit=D(10),
                ),
            )
            .build()
            .start(PaperPortfolio([x, y]))
        )
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertIsNone(run.apply(Mark("X", 0, D(10))).rule)
            step = run.apply(Mark("Y", 0, D(6)))
        self.assertEqual([o.target for o in step.changes], [D("4.75"), D(-3)])
        self.assertEqual(y.open_orders[0].side, "sell")
        self.assertEqual(x.open_orders[0].quantity, D("4.75"))

    def test_replacement_does_not_collide_with_retained_id(self):
        x = PaperBook("X")
        x.submit("strategy-1", "buy", D(1), limit=D(10))
        x.cancel("strategy-1")
        run = (
            StrategyBuilder()
            .when("rule", on(Mark), Target("X", D(1), limit=lambda c: c.event.price))
            .build()
            .start([x])
        )
        a = run.apply(Mark("X", 0, D(2))).changes[0]
        b = run.apply(Mark("X", 1, D(3))).changes[0]
        self.assertNotEqual(a.order.order_id, "strategy-1")
        self.assertEqual(b.status, "replace")
        self.assertEqual(b.cancelled.order_id, a.order.order_id)
        self.assertNotEqual(b.order.order_id, a.order.order_id)

    def test_failed_preflight_preserves_other_orders(self):
        for target, reason in [
            (Target("Y", D(1), limit=D(3), post_only=True), "post-only"),
            (Target("Y", D(1), limit=D(3), reduce_only=True), "reduce-only"),
            (Target("Y", D(-1), limit=D(4)), "long_only"),
        ]:
            with self.subTest(reason=reason):
                x, y = PaperBook("X"), PaperBook("Y")
                run = (
                    StrategyBuilder()
                    .when("initial", on(Mark), Target("X", D(1), limit=D(1)))
                    .when("replace", on(Snapshot), Cancel("X"), target)
                    .guard(long_only)
                    .build()
                    .start([x, y])
                )
                orig = run.apply(Mark("X", 0, D(2))).changes[0].order
                step = run.apply(Snapshot("Y", 2, (), ((D(3), D(4)),)))
                self.assertIn(reason, step.reason)
                self.assertEqual(step.changes, ())
                self.assertEqual(x.open_orders, (orig,))
                self.assertEqual(y.open_orders, ())

    def test_prior_fills_survive_rejected_basket(self):
        x, y = PaperBook("X"), PaperBook("Y")
        run = (
            StrategyBuilder()
            .when("initial", on(Mark), Target("X", D(1), limit=D(10)))
            .when("bad", on(Trade), Target("X", D(2), limit=D(10)), Target("Y", D(2)))
            .build()
            .start([x, y])
        )
        run.apply(Mark("X", 0, D(12)))
        answer = run.apply(Trade("X", 1, "sell", D(9), D(5)))
        self.assertIn("snapshot", answer.reason)
        self.assertEqual(answer.fills[0].quantity, 1)
        self.assertEqual(answer.pnl.net, -1)
        self.assertEqual(x.open_orders, ())

    def test_invalid_callback_result_cannot_route_earlier_leg(self):
        for amount in (float("nan"), None, D("Infinity")):
            x, y = PaperBook("X"), PaperBook("Y")
            run = (
                StrategyBuilder()
                .when(
                    "bad",
                    on(Mark),
                    Target("X", D(2), limit=D(3)),
                    Target("Y", D(1), limit=lambda c, value=amount: value),
                )
                .build()
                .start([x, y])
            )
            with self.assertRaises((ValueError, TypeError)):
                run.apply(Mark("X", 0, D(2)))
            self.assertEqual(x.open_orders, ())

    def test_gross_limit_reserves_pending_exposure_across_symbols(self):
        x, y = PaperBook("X"), PaperBook("Y")
        run = (
            StrategyBuilder()
            .when("bid", on(Mark, "X"), Target("X", D(2), limit=D(5)))
            .when("ask", on(Mark, "Y"), Target("Y", D(-1), limit=D(5)))
            .when("switch", on(Funding), Cancel("X"), Target("Y", D(-1), limit=D(5)))
            .guard(max_gross(D(10)))
            .build()
            .start([x, y])
        )
        run.apply(Mark("X", 1, D(5)))
        self.assertIn("gross", run.apply(Mark("Y", 1, D(5))).reason)
        self.assertEqual(y.open_orders, ())
        step = run.apply(Funding("X", 2, D(5), D(0)))
        self.assertIsNone(step.reason)
        self.assertEqual([a.status for a in step.changes], ["cancel", "submit"])

    def test_unmarked_open_position_is_not_valued_at_zero(self):
        x = PaperBook("X", position=Position(qty=D(1), average_price=D(5)))
        y = PaperBook("Y")
        run = (
            StrategyBuilder()
            .when("add", on(Mark, "Y"), Target("Y", D(1), limit=D(2)))
            .guard(max_gross(D(10)))
            .build()
            .start([x, y])
        )
        blocked = run.apply(Mark("Y", 1, D(3)))
        self.assertIsNone(blocked.pnl)
        self.assertIn("mark", blocked.reason)
        self.assertEqual(run.apply(Mark("X", 0, D(6))).pnl.net, D(1))

    def test_command_on_a_different_symbol_refreshes_the_next_view(self):
        x, y = PaperBook("X"), PaperBook("Y")
        x.apply(Snapshot("X", 0, (), ((D(9), D(1)),)))
        seen = []

        def observe(c):
            seen.append(c["X"])
            return True

        run = (
            StrategyBuilder()
            .when("take", on(Mark, "Y"), Target("X", D(1)))
            .when("watch", observe, Cancel("Y"))
            .build()
            .start([x, y])
        )
        entry = run.apply(Mark("Y", 1, D(7)))
        self.assertEqual(len(entry.fills), 1)
        repeated = run.apply(Mark("Y", 2, D(7)))
        self.assertEqual(repeated.changes[0].status, "idle")
        run.apply(Trade("Y", 3, "buy", D(6), D(1)))
        self.assertEqual(seen[0].position.qty, 1)
        self.assertEqual(seen[0].depth.asks, ())

    def test_custom_check_is_read_only_and_refusal_ends_decision(self):
        def deny(context, goals):
            with self.assertRaises(TypeError):
                goals["X"] = D(0)
            return "suspended"

        x = PaperBook("X")
        run = (
            StrategyBuilder()
            .when("first", on(Mark), Target("X", D(1), limit=D(2)))
            .when("second", on(Mark), Cancel("X"))
            .guard(deny)
            .build()
            .start([x])
        )
        step = run.apply(Mark("X", 0, D(3)))
        self.assertEqual((step.rule, step.reason), ("first", "suspended"))
        self.assertEqual(step.changes, ())
        self.assertEqual(x.open_orders, ())
