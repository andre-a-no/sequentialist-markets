"""Compile data-only descriptions and replay them through the ordinary runner."""

import json
import pickle
import unittest
from dataclasses import asdict
from decimal import Decimal as D

from sequentialist_markets import (
    Cancel,
    ComputationGraph,
    Funding,
    Mark,
    PaperBook,
    SequenceError,
    Snapshot,
    StrategyBuilder,
    StrategyGraph,
    Target,
    Trade,
    on,
)


def config():
    return {
        "version": 1,
        "nodes": {
            "ready": {"op": "and", "args": ["tick", "known"]},
            "known": {"op": "available", "args": ["center"]},
            "tick": {"op": "event", "type": "mark", "symbol": "X"},
            "center": {"op": "mean", "symbol": "Y", "window": 2},
            "half": {"op": "const", "value": ".5"},
            "budget": {"op": "const", "value": 40},
            "last": {"op": "position", "symbol": "X"},
            "stop": {"op": "event", "type": "funding"},
        },
        "rules": [
            {
                "name": "quote",
                "when": "ready",
                "actions": [
                    {
                        "type": "grid",
                        "symbol": "X",
                        "levels": [
                            {
                                "key": "a",
                                "side": "buy",
                                "quantity": {"ref": "half"},
                                "limit": {"ref": "center"},
                            },
                            {"key": "b", "side": "buy", "quantity": 1, "limit": "7"},
                        ],
                    },
                    {
                        "type": "weight",
                        "symbol": "Y",
                        "fraction": {"ref": "half"},
                        "budget": {"ref": "budget"},
                        "lot": ".5",
                        "limit": {"ref": "center"},
                        "post_only": True,
                    },
                ],
            },
            {
                "name": "stop",
                "when": "stop",
                "actions": [
                    {"type": "cancel", "symbol": "X"},
                    {"type": "cancel", "symbol": "Y"},
                ],
            },
        ],
        "guards": [{"type": "long_only"}, {"type": "max_gross", "limit": 40}],
    }


class DeclarativeTests(unittest.TestCase):
    def test_round_trip_forward_references_and_independent_runs(self):
        raw = config()
        spec = StrategyGraph.from_dict(raw)
        saved = StrategyGraph.from_json(spec.to_json())
        raw["rules"][0]["actions"].clear()
        spec.to_dict()["nodes"].clear()
        self.assertEqual(spec.to_dict(), config())
        self.assertEqual(saved.to_dict(), config())
        self.assertEqual(spec.graph.dependencies["ready"], ("tick", "known"))
        with self.assertRaises(TypeError):
            spec.graph.dependencies["ready"] = ()
        self.assertLess(spec.graph.order.index("center"), spec.graph.order.index("ready"))
        self.assertEqual(saved.graph.history, 2)
        events = [
            Mark("X", 0, D(10)),
            Mark("Y", 1, D(8)),
            Mark("Y", 2, D(10)),
            Mark("X", 1, D(10)),
            Trade("X", 2, "sell", D(6), D(".75")),
            Funding("X", 3, D(10), D(".01")),
        ]

        def replay(description):
            run = description.build().start([PaperBook("X"), PaperBook("Y")])
            steps = tuple(run.replay(events))
            self.assertFalse(any(run.portfolio[s].open_orders for s in ("X", "Y")))
            return steps

        result = replay(spec)
        self.assertEqual(result, replay(saved))
        self.assertEqual(result, replay(spec))
        self.assertIsNone(result[0].values["center"])
        self.assertIsNone(result[2].rule)
        entry, trade, stop = result[-3:]
        self.assertEqual(entry.rule, "quote")
        self.assertEqual([x.order.limit for x in entry.changes], [9, 7, 9])
        self.assertEqual(entry.changes[-1].target, 2)
        self.assertEqual(
            [(f.key, f.quantity) for f in trade.fills], [("a", D(".5")), ("b", D(".25"))]
        )
        self.assertEqual(trade.values["last"], D(".75"))
        self.assertEqual(stop.rule, "stop")
        self.assertEqual([c.status for c in stop.changes], ["cancel", "cancel"])
        self.assertEqual(stop.pnl.funding, D("-.075"))

    def test_no_partial_mutation_when_selected_rule_lacks_an_input(self):
        raw = config()
        raw["rules"][0]["when"] = "tick"
        raw["rules"][0]["actions"].insert(0, {"type": "cancel", "symbol": "Z"})
        raw["rules"].append(
            {"name": "fallback", "when": "tick", "actions": [{"type": "cancel", "symbol": "Z"}]}
        )
        raw["nodes"]["seed"] = {"op": "event", "type": "snapshot"}
        raw["rules"].append(
            {
                "name": "seed",
                "when": "seed",
                "actions": [
                    {"type": "target", "symbol": "Z", "quantity": {"ref": "half"}, "limit": "4"}
                ],
            }
        )
        z = PaperBook("Z")
        run = StrategyGraph.from_dict(raw).build().start([PaperBook("X"), PaperBook("Y"), z])
        run.apply(Mark("Z", 0, D(5)))
        run.apply(Snapshot("Z", 1, (), ()))
        (before,) = z.open_orders
        step = run.apply(Mark("X", 0, D(10)))
        self.assertEqual(step.rule, "quote")
        self.assertIn("center", step.reason)
        self.assertEqual(step.changes, ())
        self.assertEqual(z.open_orders, (before,))

    def test_graph_history_includes_recovery_but_decisions_wait_for_backfill(self):
        run = StrategyGraph.from_dict(config()).build().start([PaperBook("X"), PaperBook("Y")])
        run.apply(Mark("Y", 0, D(7)))
        with self.assertRaises(SequenceError):
            run.apply(Mark("Y", 2, D(10)))
        self.assertEqual(run.apply(Mark("Y", 1, D(8))).values, {})
        self.assertIsNotNone(run.apply(Mark("X", 0, D(11))).reason)
        self.assertEqual(run.apply(Mark("Y", 2, D(10))).values["center"], 9)
        self.assertEqual(run.apply(Mark("X", 1, D(10))).rule, "quote")

    def test_python_callbacks_share_one_evaluation_and_steps_are_serializable(self):
        graph = ComputationGraph({"px": {"op": "mark", "symbol": "X"}})
        observed = []

        def check(ctx, goals):
            observed.append(ctx.values)

        def price(ctx):
            observed.append(ctx.values)
            return ctx.values["px"]

        run = (
            StrategyBuilder(graph=graph)
            .when("quote", on(Mark), Target("X", D(1), limit=price))
            .guard(check)
            .build()
            .start([PaperBook("X")])
        )
        step = run.apply(Mark("X", 0, D(5)))
        self.assertIs(observed[0], observed[1])
        self.assertEqual(asdict(step)["trace"], (("px", D(5)),))
        with self.assertRaises(TypeError):
            step.values["px"] = D(3)
        ordinary = StrategyBuilder().when("cancel", on(Mark), Cancel("X")).build()
        plain = ordinary.start([PaperBook("X")]).apply(Mark("X", 0, D(5)))
        for record in (step, plain):
            self.assertEqual(pickle.loads(pickle.dumps(record)), record)
            self.assertEqual(hash(record), hash(pickle.loads(pickle.dumps(record))))

    def test_reject_bad_descriptions_before_start(self):
        for invalid in (
            {"version": True},
            {"version": 2},
            {"extra": []},
            {"guards": {}},
            {"rules": []},
            {"rules": config()["rules"] * 2},
            {"guards": [{"type": "other"}]},
            {"guards": [{"type": "max_gross", "limit": 1.1}]},
            {"guards": [{"type": "long_only", "enabled": False}]},
            {
                "rules": [
                    {
                        "name": "bad",
                        "when": "center",
                        "actions": [{"type": "cancel", "symbol": "X"}],
                    }
                ]
            },
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                StrategyGraph.from_dict(config() | invalid)
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            StrategyGraph.from_json('{"version":1,' + json.dumps(config())[1:])
        with self.assertRaisesRegex(ValueError, "unknown symbol"):
            raw = config()
            raw["nodes"]["center"]["symbol"] = "missing"
            StrategyGraph.from_dict(raw).build().start([PaperBook("X"), PaperBook("Y")])

    def test_reject_invalid_actions_and_non_numeric_references(self):
        target = {"type": "target", "symbol": "X", "quantity": 1}
        for action in (
            target | {"quantity": {"ref": "missing"}},
            target | {"quantity": {"ref": "tick"}},
            target | {"limit": {"ref": "center", "extra": 1}},
            target | {"quantity": True},
            target | {"quantity": 1.1},
            target | {"quantity": "NaN"},
            target | {"reduce_only": 0},
            target | {"post_only": True},
            {"type": "grid", "symbol": "X", "levels": []},
            {"type": "grid", "symbol": "X", "levels": [{"key": "a", "side": "buy", "quantity": 1}]},
            {"type": "cancel", "symbol": "X", "quantity": 10},
            {"type": "unknown"},
        ):
            raw = config()
            raw["rules"][0]["actions"] = [action]
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "rule 0"):
                StrategyGraph.from_dict(raw)
