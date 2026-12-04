# Design

## Context

См. proposal.md. Текущий `demo.py` один раз гоняет `SyncEngine` на `AsyncMock` без `OrderTracker`/`MarkingService`, с legacy CSV и одноразовым uvicorn. SSR таблицы складов передаёт `status.model_dump(mode="json")` в Jinja, из‑за чего `warehouse.items` резолвится в `dict.items`.

## Goals / Non-Goals

**Goals:**
- Исправить SSR колонки позиций без ломки JSON refresh.
- Расширить demo до циклического round-2 показа на реальных `SyncEngine` + `OrderTracker` + `MarkingService` с локальной имитацией WB API.
- Жёстко изолировать demo от `.env`, сети, Telegram и `wb_sync.db`.
- Покрыть поведение тестами (TDD) и проверками изоляции.

**Non-Goals:**
- Публикация на GitHub, правка `master`/`round-2`, изменение рабочих URL/токенов WB.
- Дублирование правил вычитания заказов или маркировки вне существующих сервисов.
- Полноценный UI redesign.

## Decisions

1. **SSR fix:** в `status.html` читать ключ через `warehouse['items']` (и при необходимости аналогично для любых конфликтующих имён). Альтернатива — передавать pydantic-модели в шаблон — отклонена как более широкий рефакторинг маршрутов.

2. **Demo architecture:** вынести stateful локальную имитацию API и сценарий тиков в модуль(и) рядом с demo (например `wb_stock_sync/demo_support.py` или пакет `wb_stock_sync/demo/`), а `demo.py` оставить тонкой точкой входа: собрать synthetic fixtures → поднять uvicorn → в фоне крутить циклы `engine.run_cycle()` с продвижением сценария между тиками. Альтернатива «всё в одном `demo.py`» отклонена из‑за тестируемости; дублировать SyncEngine — запрещено требованиями.

3. **Reuse production services:** `OrderTracker` и `MarkingService` получают тот же fake client, что и stock-методы. Сценарий меняет только состояние имитации (заказы, статусы, ответы, коды в demo-файле), не бизнес-правила.

4. **Isolation:** `Settings.model_construct` с demo-путями/портом 8082; Telegram выключен; client — не `httpx`-живой `WBClient`, а локальный fake с тем же duck-typed интерфейсом. Тесты проверяют пути БД/лога, отсутствие `Settings()`/`get_settings()` в demo bootstrap, и что fake не открывает сеть.

5. **Cyclic UX:** фоновая задача asyncio продвигает сценарий и вызывает `run_cycle` с паузой; status_service обновляется из той же SQLite `demo.db`, панель поллит `/status-json` как обычно.

## Risks / Trade-offs

- [Риск] Fake API разъедется с `WBClient` → Mitigation: опираться на методы, уже используемые `OrderTracker`/`MarkingService`/`SyncEngine`, покрыть e2e/integration тестом нескольких тиков.
- [Риск] Долгий сценарий трудно наблюдать → Mitigation: короткий детерминированный скрипт тиков (новый заказ → cancel → marking success/fail → transient error → recovery).
- [Риск] Случайный импорт Settings() подхватит `.env` → Mitigation: isolation tests + model_construct only.

## Migration Plan

Локально на ветке `portfolio`: обновить demo-фикстуры; пользователи запускают `demo.ps1` как раньше. Откат — вернуть прежний `demo.py`/шаблон; рабочая конфигурация не затрагивается.
