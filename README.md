# sequentialist-markets

Independent Python utilities for market data, contract arithmetic and risk
measurement. Python 3.10 or later is required. The package uses the standard
library and performs no network or file operations.

## Installation

From a local checkout, run `python -m pip install .`.

## Streaming replay

[PaperBook and PaperPortfolio](docs/paper-book.md) track resting orders,
public depth, partial fills and net P&L in memory. Pass one normalized
event at a time. By default a resting limit order fills only when a trade
passes through its price. Set `fill_mode="queue"` to model visible volume
ahead at the limit or `fill_mode="touch"` to assume first priority over
external orders. Each execution records which rule triggered it.
Public data alone cannot guarantee an exchange fill.

| Interface | Purpose |
|---|---|
| `PaperBook` | Submit or cancel simulated orders, apply events, inspect depth and fill history. |
| `Position` | Track signed units, average cost, realized and unrealized P&L, fees and funding. |
| `PaperPortfolio` | Route interleaved symbol events and total P&L in a common quote currency. |

## Standalone functions

| Function | Contract |
|---|---|
| `as_of_index(timestamps, cutoff)` | Last available observation in sorted input, including ties, or `None` if no observation qualifies. |
| `walk_forward(size, *, history, horizon, step, gap=0)` | Iterator over complete pairs of half-open slices, measured in observations. |
| `round_quantity(quantity, step)` | Largest nonnegative lot multiple at or below the supplied quantity. |
| `funding_cashflow(quantity, mark, rate)` | Signed payment in quote units for one settlement of a linear contract. A credit is positive. |
| `max_drawdown(equity)` | Largest observed loss from a preceding peak, as a nonnegative fraction. |

Use availability times for temporal lookups. The two contract functions accept
finite `decimal.Decimal` arguments. Drawdown depends on the sampling frequency
and assumes the caller has accounted for external cash movements.

### Standalone example

```python
from decimal import Decimal
from sequentialist_markets import round_quantity

assert round_quantity(Decimal("3.87"), Decimal("0.25")) == Decimal("3.75")
```

### Tests

After installation, run `python -m unittest discover -s tests`. The tests use
synthetic inputs and run offline.

## Conceptual framework: the Sequentialist ecosystem

The ecosystem studies sequential decisions: observations arrive, evidence
changes, and a policy chooses whether to continue, act, wait or stop. It separates
three questions within the mathematical and cybernetic methods layer:

| Library | Central question | Responsibility |
|---|---|---|
| [sequential-analysis](https://github.com/andre-a-no/sequential-analysis) | What can we infer from the observations available so far? | Statistical tests, estimation, filtering, prediction and procedure-specific uncertainty guarantees. |
| [sequential-search](https://github.com/andre-a-no/sequential-search) | Which step should we explore next to reach an answer or a goal? | Search and reasoning over alternatives, experiments and rules, with explicit evidence, provenance and resource costs. |
| [sequential-games](https://github.com/andre-a-no/sequential-games) | How do participants pursue their own goals while their actions change a shared environment? | Interaction models for cooperation, competition and partially aligned interests, including asynchronous actions, local information and deliberate waiting. |

These are complementary responsibilities. A participant's policy can use search
to plan and statistical analysis to interpret observations; other participants
continue to act according to their own objectives. This describes how the
methods can be composed. Each package's implementation status is stated
separately below.

The naming convention expresses a further separation into three layers:

| Layer | Packages | Responsibility |
|---|---|---|
| Mathematical and cybernetic methods | `sequential-*`: analysis, search, games | Models, algorithms, explicit state and the assumptions under which a result holds. |
| Reusable engineering platform | `sequentialist-*`, including [core](https://github.com/andre-a-no/sequentialist-core) and [visuals](https://github.com/andre-a-no/sequentialist-visuals) | Durable application execution, storage, recovery, audit and presentation, according to each package's implemented scope. |
| Domain applications | `sequentialist-*`, including [ab](https://github.com/andre-a-no/sequentialist-ab), [quality](https://github.com/andre-a-no/sequentialist-quality), [monitor](https://github.com/andre-a-no/sequentialist-monitor), [clinical](https://github.com/andre-a-no/sequentialist-clinical) and [agentic](https://github.com/andre-a-no/sequentialist-agentic) | Subject-specific goals, workflows, adapters and user-facing decisions built from the methods and engineering components they need. |

Both the engineering platform and applications use the `sequentialist-*`
prefix. The platform is an open family of reusable packages; `core` currently
provides durable tasks built around `sequential-analysis` runs. This organization
does not imply that every combination already has an integration.

Across the ecosystem, state, information available to a decision, randomness,
costs and stopping reasons should be explicit. Evidence, resource expenditure
and real-world effects have separate meanings. Statistical validity, derivability
under supplied rules, properties of an interaction model and reliable execution
each require their own justification; a guarantee in one layer does not
automatically establish a guarantee in another.

### This package's role

The market utilities implement small, independently testable operations.
Applications own their decisions, constraints and execution. This package
provides no trading policy, order routing or performance guarantee.

The [planning overview](https://github.com/andre-a-no/sequentialist-markets/blob/docs/planned-scope-and-discovery/docs/overview.md)
describes ideas beyond the public API listed above.
