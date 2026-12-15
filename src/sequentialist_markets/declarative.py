"""Versioned JSON strategy descriptions compiled into the paper strategy runner."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal

from .graph import ComputationGraph, parse_decimal
from .guards import long_only, max_gross
from .strategy import (
    Action,
    Cancel,
    Context,
    Grid,
    GridLevel,
    Guard,
    Predicate,
    Strategy,
    StrategyBuilder,
    Target,
    Value,
    _Refusal,
)


def _unique(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _fields(obj: dict, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> None:
    if not isinstance(obj, dict):
        raise ValueError("expected an object")
    missing = set(required).difference(obj)
    extra = set(obj).difference(required, optional)
    if missing:
        raise ValueError(f"missing fields {sorted(missing)}")
    if extra:
        raise ValueError(f"unexpected fields {sorted(map(str, extra))}")


def _list(items: list) -> list:
    if not isinstance(items, list):
        raise ValueError("expected an array")
    return items


def _reference(graph: ComputationGraph, name: str, kind: str) -> None:
    if not isinstance(name, str) or name not in graph.types:
        raise ValueError(f"unknown node {name!r}")
    if graph.types[name] != kind:
        raise ValueError(f"expected a {kind} node for {name!r}")


def _when(graph: ComputationGraph, name: str) -> Predicate:
    _reference(graph, name, "bool")
    return lambda c: c.values[name] is True


def _value(graph: ComputationGraph, spec: object) -> Value:
    if not isinstance(spec, dict):
        return parse_decimal(spec)
    _fields(spec, ("ref",))
    name = spec["ref"]
    _reference(graph, name, "number")

    def read(context: Context) -> Decimal:
        result = context.values[name]
        if not isinstance(result, Decimal):
            raise _Refusal(f"node {name!r} is unavailable")
        return result

    return read


def _level(graph: ComputationGraph, spec: dict) -> GridLevel:
    _fields(spec, ("key", "side", "quantity", "limit"), ("reduce_only",))
    return GridLevel(
        spec["key"],
        spec["side"],
        _value(graph, spec["quantity"]),
        _value(graph, spec["limit"]),
        reduce_only=spec.get("reduce_only", False),
    )


def _action(graph: ComputationGraph, spec: dict) -> Action:
    common = ("type", "symbol")
    kind = spec.get("type") if isinstance(spec, dict) else None
    if kind == "cancel":
        _fields(spec, common)
        return Cancel(spec["symbol"])
    if kind == "grid":
        _fields(spec, (*common, "levels"))
        levels = tuple(_level(graph, obj) for obj in _list(spec["levels"]))
        return Grid(spec["symbol"], levels)
    if kind not in ("target", "weight"):
        raise ValueError(f"unknown action {kind!r}")
    required = ("quantity",) if kind == "target" else ("fraction", "budget", "lot")
    _fields(spec, common + required, ("limit", "post_only", "reduce_only"))
    flags = {key: spec[key] for key in ("post_only", "reduce_only") if key in spec}
    limit = _value(graph, spec["limit"]) if "limit" in spec else None
    if kind == "target":
        return Target(spec["symbol"], _value(graph, spec["quantity"]), limit=limit, **flags)
    return Target.weight(
        spec["symbol"],
        _value(graph, spec["fraction"]),
        budget=_value(graph, spec["budget"]),
        lot=parse_decimal(spec["lot"]),
        limit=limit,
        **flags,
    )


def _guard(spec: dict) -> Guard:
    kind = spec.get("type") if isinstance(spec, dict) else None
    if kind == "long_only":
        _fields(spec, ("type",))
        return long_only
    if kind == "max_gross":
        _fields(spec, ("type", "limit"))
        return max_gross(parse_decimal(spec["limit"]))
    raise ValueError(f"unknown guard {kind!r}")


@dataclass(frozen=True, slots=True)
class StrategyGraph:
    """A validated, reusable description with no run-specific state or Python expressions."""

    graph: ComputationGraph
    _strategy: Strategy = field(repr=False)
    _source: str = field(repr=False)

    def __init__(self, config: dict) -> None:
        _fields(config, ("version", "nodes", "rules"), ("guards",))
        if type(config["version"]) is not int or config["version"] != 1:
            raise ValueError("expected strategy version 1")
        graph = ComputationGraph(config["nodes"])
        builder = StrategyBuilder(graph=graph)
        for i, rule in enumerate(_list(config["rules"])):
            try:
                _fields(rule, ("name", "when", "actions"))
                condition = _when(graph, rule["when"])
                actions = [_action(graph, obj) for obj in _list(rule["actions"])]
                builder.when(rule["name"], condition, *actions)
            except (TypeError, ValueError) as error:
                raise ValueError(f"rule {i}: {error}") from error
        for guard in _list(config.get("guards", [])):
            builder.guard(_guard(guard))
        object.__setattr__(self, "graph", graph)
        object.__setattr__(self, "_strategy", builder.build())
        object.__setattr__(
            self, "_source", json.dumps(config, ensure_ascii=False, allow_nan=False, indent=2)
        )

    @classmethod
    def from_dict(cls, config: dict) -> StrategyGraph:
        """Compile a JSON-compatible dictionary without retaining caller-owned containers."""
        return cls(config)

    @classmethod
    def from_json(cls, text: str) -> StrategyGraph:
        """Reject duplicate object keys before checking nodes, rules and guards."""
        return cls(json.loads(text, object_pairs_hook=_unique))

    def to_json(self) -> str:
        return self._source

    def to_dict(self) -> dict:
        return json.loads(self._source)

    def build(self) -> Strategy:
        """Use the same event ordering and preflight checks as StrategyBuilder."""
        return self._strategy
