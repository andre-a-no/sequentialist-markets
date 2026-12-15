# Конструктор портфельных стратегий

[Полное описание API на английском](strategy-builder.md) · [Эмуляция заявок](paper-book.md)

Стратегия состоит из правил. Каждое правило связывает условие с целевыми позициями или отменой заявок. Порядок задаёт приоритет. На одном событии срабатывает первое подходящее правило для всего портфеля.

## Два инструмента и один бюджет

В примере на X выделено 40% от 100 расчётных единиц, на Y ещё 30%. Выбор долей и цены условные. Для запуска нужен установленный пакет из этой ветки.

```python
from decimal import Decimal as D
from sequentialist_markets import (
    Mark, PaperBook, StrategyBuilder, Target, Trade,
    all_of, long_only, max_gross, on, ready,
)

budget = D(100)
strategy = (
    StrategyBuilder()
    .when(
        "распределить",
        all_of(on(Mark, "Y"), ready("X", "Y")),
        Target.weight("X", D(".4"), budget=budget, lot=D(1), limit=D(9), post_only=True),
        Target.weight("Y", D(".3"), budget=budget, lot=D(".5"), limit=D(19), post_only=True),
    )
    .guard(long_only)
    .guard(max_gross(D(70)))
    .build()
)
run = strategy.start([PaperBook("X"), PaperBook("Y")])
run.apply(Mark("X", 0, D(10)))
entry = run.apply(Mark("Y", 0, D(20)))
assert [change.target for change in entry.changes] == [D(4), D("1.5")]

# При строгом исполнении касания цены недостаточно.
assert not run.apply(Trade("X", 1, "sell", D(9), D(1))).fills
partial = run.apply(Trade("X", 2, "sell", D(8), D(1)))
assert partial.fills[0].quantity == 1
assert run.portfolio["X"].open_orders[0].remaining == 3
assert run.portfolio["Y"].open_orders[0].remaining == D("1.5")
```

Запуск использует общий снимок портфеля. Обе заявки проходят проверку до отправки, затем исполняются независимо. В примере куплена одна единица X и ни одной Y. Действующие заявки учитываются в лимите риска. При повторении прежней цели сохраняется очередь.

## Отмена заявки и выход из позиции

```python
from decimal import Decimal as D
from sequentialist_markets import Cancel, Mark, PaperBook, Snapshot, StrategyBuilder, Target, Trade, on

run = (
    StrategyBuilder()
    .when("отменить остаток", lambda c: bool(c.fills), Cancel("X"))
    .when("выставить", on(Mark), Target("X", D(2), limit=D(9), post_only=True))
    .when("закрыть", on(Snapshot), Target("X", D(0), reduce_only=True))
    .build()
    .start([PaperBook("X", maker_fee=D(".001"), taker_fee=D(".002"))])
)

entry, partial, exit_step = run.replay([
    Mark("X", 0, D(10)),
    Trade("X", 1, "sell", D(8), D(1)),
    Snapshot("X", 2, bids=((D(10), D(1)),), asks=()),
])
assert partial.changes[0].cancelled.remaining == 1
assert exit_step.fills[0].closed_position
assert exit_step.pnl.net == D(".971")
```

Второй пример показывает покупку по 9 и продажу по 10. Из одной единицы прибыли вычтены комиссии 0,009 и 0,020.

## Как менять поведение

- Условие получает текущий контекст. Сочетайте условия через `all_of` и `any_of` или передайте собственную функцию. Количество, долю, бюджет и лимитную цену тоже можно вычислять функцией.
- Для последних наблюдений задайте `StrategyBuilder(history=20)` и используйте `ready("X", prices=20)`. В `context["X"].prices` попадут цены последних 20 событий Trade и Mark по X. Длительность наблюдений задаёт входной поток.
- `Target` задаёт итоговое количество. Отрицательная цель означает шорт. Нулевая цель закрывает позицию в пределах доступного объёма. `Cancel` снимает только остаток заявки. Для рыночного исполнения нужен снимок стакана.
- `long_only` запрещает открывать или наращивать шорт. `max_gross` ограничивает сумму модулей позиций по последним ценам с учётом заявок. Незавершённая продажа не освобождает лимит. Баланс денег, залог и требования биржи задаёт приложение.
- По умолчанию действует `strict`. Для сравнения режимов создавайте новые книги с `fill_mode="queue"` или `fill_mode="touch"`. Для каждого запуска нужны отдельные книги без активных заявок. На инструмент допускается одна рабочая заявка конструктора.
- Каждый шаг возвращает правило, изменения заявок, причину отказа, исполнения и PnL. Сохраняйте эти результаты в приложении. Публичный поток не доказывает фактического исполнения на бирже.
