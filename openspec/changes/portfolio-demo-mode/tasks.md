# Tasks

## 1. SSR warehouse items fix

- [x] 1.1 Добавить failing regression test: SSR HTML содержит числовые `<td>` позиций и не содержит `built-in method items`; `/status-json` отдаёт `items` числом — verify: pytest red
- [x] 1.2 Исправить шаблон `status.html` на безопасный доступ к ключу `items` — verify: тот же тест green
- [x] 1.3 Добавить проверку, что клиентский refresh path продолжает показывать числовое `items` — verify: assertion в UI-тесте проходит

## 2. Demo support module and isolation

- [x] 2.1 Написать failing isolation tests (пути demo.db/demo.log/8082, нет чтения `.env`, нет Telegram, нет живого WB HTTP client) — verify: pytest red
- [x] 2.2 Реализовать synthetic demo fixtures + stateful API imitation module без дублирования SyncEngine — verify: isolation/unit tests green
- [x] 2.3 Обновить `demo_stocks.csv` и demo marking fixture на два склада и синтетические артикулы — verify: файлы читаются тестами сценария

## 3. Cyclic round-two demo runtime

- [x] 3.1 Написать failing scenario tests на несколько тиков: два склада, заказы, cancel, no double subtract, supply/marking, missing code, duplicates, error recovery — verify: pytest red
- [x] 3.2 Подключить `OrderTracker`/`MarkingService`/`SyncEngine` к demo imitation и циклическому runner в `demo.py` — verify: scenario tests green
- [x] 3.3 Обновить `demo.ps1`/минимальную README-секцию запуска циклического demo — verify: команды из README соответствуют точке входа

## 4. Verification

- [x] 4.1 Прогнать полный `pytest` и Ruff на изменённых путях — verify: exit 0
- [x] 4.2 Выполнить `openspec validate portfolio-demo-mode` (и status) — verify: valid / tasks отмечены
