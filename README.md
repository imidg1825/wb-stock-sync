# WB Stock Sync

Портфельный проект: сервис автоматической синхронизации остатков склада с API Wildberries (схема FBS).

Проект разрабатывался и тестировался на **учебном API**. Для локального просмотра UI без токена и без сети используйте **демонстрационный режим** (`demo.ps1` / `demo.py`).

## Назначение

WB Stock Sync помогает оператору склада, где остатки обновляются внешней выгрузкой `stocks.csv`, а ручное обновление в кабинете продавца не успевает за изменениями.

Сервис периодически читает файл остатков, проверяет данные, сопоставляет баркоды с идентификаторами размеров (`chrtId`), отправляет остатки на разрешённые склады и подтверждает фактические значения через API. Оператор видит итог цикла на локальной веб-панели: сколько строк принято, что пропущено, есть ли расхождения и блокирующие проблемы с выгрузкой.

Поддерживаются склады `564411` («Основной склад») и `853138` («Химки»).

## Возможности

- периодическая синхронизация с интервалом **60 секунд** по умолчанию (первый цикл — сразу при запуске);
- чтение стабильного снимка CSV с остатками по складам, UTF-8 с BOM или без;
- валидация строк и отдельный учёт проблемных позиций;
- построение и кэширование соответствия баркод → `chrtId` через Content API;
- пакетная отправка остатков **до 1000 позиций** в одном запросе;
- проверка фактических остатков после успешного принятия обновления (HTTP 204);
- обработка точных дубликатов, конфликтующих значений и некорректных строк;
- ограниченные повторные попытки при временных ошибках HTTP/транспорта;
- защита от параллельных рабочих процессов на одном файле SQLite;
- локальное хранение истории циклов, ошибок и проблемных строк в SQLite;
- подробное JSON-журналирование HTTP-запросов и ответов с маскированием секретов;
- опциональные Telegram-уведомления о блокирующей проблеме с CSV и о восстановлении выгрузки;
- локальная веб-панель мониторинга с темами, диагностикой, поиском и пагинацией;
- режимы `run.bat`, `run.bat --once` и безопасный просмотр `run.bat --dashboard-only`;
- циклический **демонстрационный режим** на синтетических данных без токена и без внешних API.

## Заказы, склады и маркировка

- Остатки рассчитываются из CSV по `(warehouseId, chrtId)` как `max(0, остаток − число заказов)`. Задание учитывается один раз по ID; отмены не вычитаются. При недостоверных данных запись блокируется для затронутого склада.
- Маркировка автоматизирована для артикулов `TS-0298` и `TS-0499` из локального файла кодов (`MARKING_CODES_PATH`). Коды не выводятся в журнал и панель.
- В разделе «Раунд 2: склады и маркировка» видны учтённые заказы, позиции, расчётные остатки и статус записи; в блоке маркировки — проверенные заказы, поставки и безопасные причины проблем.

Подробности — в [OpenSpec `002-round-two`](openspec/changes/002-round-two/proposal.md).  
Контракты FBS: [документация WB](https://dev.wildberries.ru/docs/openapi/orders-fbs).

## Архитектура

```mermaid
flowchart LR
  CSV["stocks.csv"] --> Engine["SyncEngine"]
  Engine --> Reader["CSVReader"]
  Engine --> Cache["MappingCache"]
  Engine --> WB["WBClient"]
  Engine --> Store["SQLiteStorage"]
  Engine --> TG["TelegramNotifier"]
  Cache --> Store
  Cache --> Content["Content API<br/>cards/list"]
  WB --> Market["Marketplace API<br/>stocks / orders / supplies / metadata"]
  WB --> Store
  TG --> BotAPI["Telegram Bot API"]
  Store --> Status["StatusService"]
  Status --> UI["Веб-панель<br/>FastAPI + Jinja2"]
```

**Стек:** Python 3.11+, FastAPI, Uvicorn, HTTPX, Pydantic Settings, Jinja2, SQLite, pytest и Ruff.

| Путь | Назначение |
|---|---|
| `wb_stock_sync/main.py` | Точка входа и режимы запуска |
| `wb_stock_sync/runtime.py` | Инициализация движка и режима просмотра |
| `wb_stock_sync/config.py` | Конфигурация из `.env` / окружения |
| `wb_stock_sync/demo_support.py` | Синтетический demo runtime |
| `wb_stock_sync/services/` | CSV, маппинг, WB-клиент, синхронизация, Telegram, статус |
| `wb_stock_sync/storage/` | SQLite |
| `wb_stock_sync/web/` | Маршруты и шаблон панели |
| `demo.py` / `demo.ps1` | Демонстрационный режим без токена |
| `run.bat` | Запуск на Windows с подготовкой `.venv` |
| `docs/` | Спецификация и скриншоты |

## Демонстрационный режим (без токена)

```powershell
.\demo.ps1
```

или `.\.venv\Scripts\python.exe demo.py`

Открывается панель на `http://127.0.0.1:8082`. Используются только `demo_stocks.csv`, `demo.db`, `demo.log` и локальная имитация API. Рабочий `.env`, Telegram, внешние API и `wb_sync.db` не затрагиваются. Сценарий циклически показывает два склада, заказы, отмены, поставки и маркировку.

## Быстрый запуск со своим токеном (Windows)

### Требования

- Windows 10/11
- Python **3.11+**
- Токен Wildberries (для живой синхронизации; для UI достаточно demo)
- Файл остатков в согласованном формате

### Конфигурация

```cmd
copy .env.example .env
```

Минимум для синхронизации:

| Параметр | Назначение |
|---|---|
| `WB_API_TOKEN` | Токен API (без префикса `Bearer`) |
| `WB_WAREHOUSE_ID` | `564411` или `853138` |
| `STOCKS_CSV_PATH` | Путь к CSV, по умолчанию `./stocks.csv` |

Адреса по умолчанию в `.env.example` указывают на официальный **WB Sandbox** / Common API:

- `WB_MARKETPLACE_URL=https://marketplace-api-sandbox.wildberries.ru`
- `WB_CONTENT_URL=https://content-api-sandbox.wildberries.ru`
- `WB_COMMON_URL=https://common-api.wildberries.ru`

Файл `.env` не публикуйте и не включайте в Git.

### Формат CSV

```csv
баркод;склад;остаток
2015441575701;Основной;10
2015441575701;Химки;8
```

Поддерживается и legacy-формат `баркод;остаток` (весь объём относится к основному складу).

### Запуск

```cmd
run.bat
```

Панель: `http://127.0.0.1:8080`

- `run.bat --once` — один цикл без веб-сервера  
- `run.bat --dashboard-only` — только просмотр сохранённой SQLite без WB/Telegram и без требования токенов

## Скриншоты

![Тёмная тема панели](docs/screenshots/dashboard-dark.png)

![Светлая тема панели](docs/screenshots/dashboard-light.png)

![Поиск по диагностике](docs/screenshots/dashboard-search.png)

![Пример Telegram-уведомлений](docs/screenshots/telegram-alerts.jpg)

## Telegram (опционально)

Уведомления выключены по умолчанию. Для включения задайте `TELEGRAM_ENABLED=true`, `TELEGRAM_BOT_TOKEN` и `TELEGRAM_CHAT_ID` в локальном `.env`. Кнопка «Открыть бота» ведёт к настраиваемому URL бота проекта; сам клик не подставляет секреты в конфигурацию.

## Проверки

Автотесты рассчитаны на offline-прогон без живого WB/Telegram:

```cmd
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
```

Живая синхронизация зависит от доступности выбранного API-контура и качества входного CSV.

## Безопасность

- токены только в окружении / локальном `.env` (в Git не входят);
- в журналах маскируются токен WB, токен Telegram, `Authorization`, cookies и чувствительные поля;
- коды маркировки не попадают в панель и историю циклов;
- `--dashboard-only` и demo не требуют токена и не ходят во внешние API;
- HTTPS-origins ограничиваются `*.wildberries.ru` и зарезервированным `.test`.

## Документация

| Документ | Содержание |
|---|---|
| [docs/SPECIFICATION.md](docs/SPECIFICATION.md) | Техническая спецификация |
| [docs/REQUIREMENTS_ANALYSIS.md](docs/REQUIREMENTS_ANALYSIS.md) | Анализ требований и границы решения |
| [openspec/changes/001-initial-implementation/](openspec/changes/001-initial-implementation/) | OpenSpec: первый этап |
| [openspec/changes/002-round-two/](openspec/changes/002-round-two/) | OpenSpec: заказы и маркировка |
| [openspec/changes/portfolio-demo-mode/](openspec/changes/portfolio-demo-mode/) | OpenSpec: демонстрационный режим |
| [.env.example](.env.example) | Шаблон конфигурации без секретов |
