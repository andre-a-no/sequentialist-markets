# Конструктор портфельных стратегий

[Полное описание API на английском](strategy-builder.md) · [Эмуляция заявок](paper-book.md)

Стратегия состоит из правил. Каждое правило связывает условие с целевыми позициями, сеткой или отменой заявок. Порядок задаёт приоритет. На одном событии срабатывает первое подходящее правило для всего портфеля.

## Граф вычислений и сетка на одном инструменте

Готовый пример двусторонней сетки лежит в [grid.json](../examples/grid.json). Передайте текст файла в `StrategyGraph.from_json(text)`. При первом событии `Mark` с ценой 100 по X появятся две заявки на покупку по 99 и 98 и две на продажу по 101 и 102. Пример допускает шорт.

В примере ниже обе заявки стоят на покупку.

Первая заявка покупает до двух единиц X по 9. Цена второй равна последней оценке X минус 3. Рыночная сделка по 6 проходит через оба уровня, но её объёма хватает лишь на одну единицу. Она достаётся заявке с лучшей ценой. Когда оценка растёт до 11, второй уровень сдвигается с 7 до 8. Первая заявка сохраняет остаток и место в очереди.

```python
from decimal import Decimal as D
from sequentialist_markets import Mark, PaperBook, StrategyGraph, Trade

spec = StrategyGraph.from_dict({
    "version": 1,
    "nodes": {
        "tick": {"op": "event", "type": "mark", "symbol": "X"},
        "price": {"op": "mark", "symbol": "X"},
        "offset": {"op": "const", "value": "3"},
        "far_price": {"op": "sub", "args": ["price", "offset"]},
    },
    "rules": [{
        "name": "quote",
        "when": "tick",
        "actions": [{
            "type": "grid", "symbol": "X",
            "levels": [
                {"key": "near", "side": "buy", "quantity": "2", "limit": "9"},
                {"key": "far", "side": "buy", "quantity": "1", "limit": {"ref": "far_price"}},
            ],
        }],
    }],
    "guards": [{"type": "long_only"}, {"type": "max_gross", "limit": "33"}],
})

book = PaperBook("X")
run = StrategyGraph.from_json(spec.to_json()).build().start([book])
first = run.apply(Mark("X", 0, D(10)))
assert first.values["far_price"] == 7 and len(book.open_orders) == 2
near_id = next(o.order_id for o in book.open_orders if o.key == "near")

trade = run.apply(Trade("X", 1, "sell", D(6), D(1)))
assert [(f.key, f.quantity) for f in trade.fills] == [("near", D(1))]
moved = run.apply(Mark("X", 2, D(11)))
assert moved.values["far_price"] == 8
assert {c.key: c.status for c in moved.changes} == {"near": "keep", "far": "replace"}
assert book.order(near_id).status == "partial" and book.order(near_id).remaining == 1

before = book.open_orders
refused = run.apply(Mark("X", 3, D(12)))
assert refused.reason and book.open_orders == before
```

При оценке 12 позиция с учётом обеих покупок стоила бы `12 × (1 + 1 + 1) = 36`. Лимит 33 блокирует перестановку, обе заявки сохраняются. Проверка при выставлении не защищает от превышения лимита при последующем движении цены.

### Как читать конфигурацию

- `StrategyGraph.from_dict` и `.from_json` принимают описание версии 1. Получить копию можно через `.to_dict()` и `.to_json()`. Конструктор проверяет ссылки, типы и отсутствие циклов. `spec.graph.order` показывает порядок вычислений, `spec.graph.dependencies` — входы каждого узла, `spec.graph.history` — сколько наблюдений будет храниться для каждого инструмента.
- `nodes` задаёт именованные узлы. В `args` перечисляются имена входов. Например, `sub` вычитает второй вход из первого. Для `mean`, `min` и `max` задайте `symbol` и `window` в наблюдениях Trade и Mark. Для `lag` укажите `periods`, где 1 означает предыдущее наблюдение. [Все операции](strategy-builder.md#graph-reference).
- На каждом событии синхронизированного портфеля узлы вычисляются по одному разу. Результаты видны в `step.values`. Поле `step.trace` хранит пары из имени узла и его значения в порядке вычисления. При нехватке истории, отсутствии котировки или делении на ноль узел возвращает `None`. Наличие значения проверяет `available`.
- В `rules` каждое правило связывает имя логического узла в `when` со списком действий `actions`. Срабатывает только `True`. Допустимы `target`, `weight`, `grid` и `cancel`. Количество, цену, долю и бюджет задавайте строкой, целым числом или ссылкой `{"ref": "имя_узла"}`. Если значение недоступно, шаг вернёт причину отказа в `reason`, сохранив заявки. К следующему правилу перехода нет.
- В необязательном списке `guards` можно задать `long_only` и `max_gross`. Лимит риска и размер лота для `weight` задаются константами.
- В Python тот же граф можно передать в `StrategyBuilder(graph=ComputationGraph(nodes))` и читать `context.values` из своих функций.

### Как обновляются уровни

В Python для одного уровня достаточно `Grid("X", (GridLevel("near", "buy", D(2), D(9)),))`. Каждое действие `Grid` задаёт полный непустой набор лимитных заявок по инструменту. Все они выставляются с флагом post-only. Уровень можно проследить по `Order.key`, `Fill.key` и `OrderChange.key`. Вне сетки конструктор оставляет в этих полях `None`.

- Ключ уникален в пределах инструмента. Смена стороны, исходного размера, цены или флага `reduce_only` заменяет только соответствующую заявку. Частичное исполнение само по себе её не пополняет.
- Пропущенные уровни снимаются. Переход между `Grid` и `Target` отменяет прежние заявки. `Cancel("X")` снимает все заявки X, сохраняя позицию.
- После полного исполнения уровень выставляется заново при следующем срабатывании правила. Оно может произойти сразу после обработки той же сделки. Её объём повторно использовать нельзя.
- До отмены и выставления заявок проверяется весь план. Максимальная цена покупки должна быть ниже минимальной цены продажи. Новый уровень не должен забирать видимую ликвидность. Суммарный объём заявок `reduce_only` не может превышать закрываемую позицию.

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

В этом примере покупка проходит по 9, продажа по 10. Из одной единицы прибыли вычтены комиссии 0,009 и 0,020.

## Как менять поведение

- Условие получает текущий контекст. Сочетайте условия через `all_of` и `any_of` или передайте собственную функцию. Количество, долю, бюджет и лимитную цену тоже можно вычислять функцией.
- Для последних наблюдений задайте `StrategyBuilder(history=20)` и используйте `ready("X", prices=20)`. В `context["X"].prices` попадут цены последних 20 событий Trade и Mark по X. Длительность наблюдений задаёт входной поток.
- `Target` задаёт итоговое количество. Отрицательная цель означает шорт. Нулевая цель закрывает позицию в пределах доступного объёма. Для рыночного исполнения нужен снимок стакана.
- В проверке риска `goals["X"]` даёт итоговую позицию при исполнении всех заявок, а `goals.bounds["X"]` — границы при исполнении одних продаж или одних покупок. Из нулевой позиции при заявках на две единицы в каждую сторону получится ноль с границами `(-2, 2)`. Учитываются и остатки заявок по инструментам, пропущенным в правиле.
- `long_only` по нижней границе запрещает открывать или наращивать шорт. `max_gross` суммирует по инструментам большую из абсолютных величин границ, умноженную на текущую оценку. Незавершённая продажа не освобождает лимит. Баланс денег, залог и требования биржи задаёт приложение.
- По умолчанию действует `strict`. Для сравнения режимов создавайте новые книги с `fill_mode="queue"` или `fill_mode="touch"`. Для каждого запуска нужны отдельные книги без активных заявок. В правиле на инструмент приходится одно действие, в том числе сетка из нескольких заявок.
- Каждый шаг возвращает правило, изменения заявок, причину отказа, исполнения и PnL. Сохраняйте эти результаты в приложении. Публичный поток не доказывает фактического исполнения на бирже.
