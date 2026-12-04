# Brainstorming: Архитектура wb-stock-sync

**Дата:** 03.12.2026  
**Методология:** Superpowers brainstorming (Socratic questioning, alternative exploration, incremental validation)

---

## 1. Исходные ограничения и требования

### Жёсткие ограничения (из SPECIFICATION.md)
- **Стек:** Python, FastAPI, HTTPX, SQLite, Pydantic, Jinja2, HTML/CSS/JS, pytest, Git
- **Запуск:** Одна команда на Windows, без обязательного Docker
- **Цикл:** 1 минута, синхронный (нет очереди циклов)
- **Товаров:** ~3 035 уникальных баркодов
- **API:** Учебный WB (content/marketplace/common endpoints из wildberries.ru)
- **Безопасность:** Токен только в .env, не в Git/логах/контексте модели
- **TDD:** Сначала тесты, потом реализация
- **Архитектура:** Маленькая, надёжная, не усложнённая

### Нефункциональные требования (SPEC §3)
- Цикл ≤ 60 сек
- Сервис не падает от ошибок отдельных товаров
- Ошибка в батче не прерывает другие батчи
- Конфигурация через .env / переменные окружения

---

## 2. Socratic Questioning: Ключевые архитектурные решения

### Q1: Как организовать основной цикл синхронизации?

**Варианты:**
- A) `asyncio` + `asyncio.sleep(60)` — простой, нативный для FastAPI
- B) `APScheduler` / `schedule` — внешняя зависимость, но declarative
- C) Отдельный процесс/тред с `time.sleep` — изоляция, но сложнее управление

**Анализ:**
- FastAPI уже асинхронный → `asyncio` нативно
- Никаких сложных расписаний — только "каждую минуту"
- `asyncio.sleep` с drift-коррекцией проще и надежнее
- **Решение:** A — встроенный asyncio loop с drift correction

### Q2: Как структурировать компоненты (модули)?

**Предлагаемая модульность:**
```
wb_stock_sync/
├── main.py                 # Точка входа, lifespan, цикл
├── config.py               # Pydantic Settings (.env)
├── models/
│   ├── __init__.py
│   ├── stock.py            # Pydantic модели: StockRow, StockUpdate, VerificationResult
│   └── status.py           # Модели для статусной страницы
├── services/
│   ├── __init__.py
│   ├── csv_reader.py       # Чтение/валидация CSV
│   ├── mapping_cache.py    # Кэш баркод→chrtId (SQLite + память)
│   ├── wb_client.py        # HTTPX клиент WB API (rate limit, retry)
│   ├── sync_engine.py      # Оркестрация: читать→маппить→батчить→PUT→верифицировать
│   └── status_service.py   # Статусная страница (данные для Jinja2)
├── web/
│   ├── __init__.py
│   ├── routes.py           # FastAPI routes: /status, /health
│   └── templates/
│       └── status.html     # Jinja2 шаблон
├── storage/
│   ├── __init__.py
│   └── sqlite.py           # SQLite: кэш маппинга, история синхронизаций, ошибки
└── utils/
    ├── __init__.py
    ├── logging.py          # Структурированное логирование с маскировкой токена
    └── retry.py            # Retry логика с экспоненциальной задержкой
```

**Вопросы для уточнения:**
- Нужен ли отдельный `sync_engine` или логика в `main.py`? → Отдельный сервис — тестируемость
- SQLite для кэша маппинга + история? Да, персистентность между перезапусками
- HTTPX клиент: sync или async? → Async (FastAPI async, HTTPX async)

### Q3: Модель хранения данных (SQLite)

**Таблицы:**
1. `mapping_cache` — баркод → chrtId (много-к-многим)
   - `barcode` (TEXT, PK часть), `chrt_id` (INTEGER, PK часть), `updated_at`
   - Индексы на barcode и chrt_id

2. `sync_history` — история циклов
   - `id` (PK), `started_at`, `finished_at`, `status` (success/partial/failed)
   - `rows_read`, `rows_valid`, `rows_updated`, `rows_verified`, `rows_skipped`, `rows_failed`
   - `missing_file_timer_active`, `missing_file_timer_remaining_sec`

3. `sync_errors` — ошибки последнего/предыдущих циклов
   - `id`, `sync_id` (FK), `error_type` (send/verification/read/mapping), `barcode`, `chrt_id`, `message`, `created_at`

3. `problematic_rows` — проблемные строки CSV (для отображения)
   - `id`, `sync_id`, `row_num`, `barcode`, `stock`, `reason`

**Почему не одна таблица?** Разные TTL, разные паттерны запросов. История циклов — редко, ошибки — часто.

### Q4: Обработка rate limits WB API

**Документация WB:**
- Headers: `X-Ratelimit-Remaining`, `X-Ratelimit-Retry`, `X-Ratelimit-Limit`, `X-Ratelimit-Reset`
- 429 → использовать `X-Ratelimit-Retry` для паузы
- 4XX стоит 10 лимитов → НЕ повторять

**Стратегия в HTTPX клиенте:**
- Middleware / event hooks для чтения заголовков
- Локальный token bucket на основе `X-Ratelimit-Remaining` / `X-Ratelimit-Reset`
- При 429: sleep(`X-Ratelimit-Retry` / 1000) + retry
- При 4XX (кроме 429): сразу ошибка, без retry
- При 5xx / network: exponential backoff (max 5 retries)

### Q5: Статусная страница — как отдавать данные?

**Варианты:**
- A) FastAPI + Jinja2 (SSR) — простое, без JS фреймворков
- B) FastAPI (JSON API) + отдельный frontend — оверхед для тестового задания
- C) FastAPI + HTMX — middle ground

**Решение:** A — Jinja2 SSR. Требование: "HTTP-страница, доступная локально", обновление при завершении цикла. Никакого realtime не нужно.

### Q6: Запуск одной командой на Windows

**Варианты:**
- A) `python -m wb_stock_sync` (entry point в pyproject.toml)
- B) `run.bat` / `run.ps1` скрипт
- C) `uv run wb-stock-sync` (если uv есть)

**Решение:** A + B. `pyproject.toml` с `[project.scripts]` + `run.bat` для удобства на Windows. Без Docker, без poetry (только стандартные инструменты или uv).

### Q7: Логирование с маскировкой токена

**Подход:**
- Кастомный `logging.Formatter` или `structlog` processor
- Маскировать `Authorization: Bearer <token>` → `Authorization: Bearer ***`
- Маскировать в URL query params если токен там
- JSON-lines формат для парсируемости

### Q8: Тестирование (TDD)

**Уровни тестов:**
1. **Unit** — валидация CSV, маппинг коллизий, retry логика, rate limit parsing
2. **Integration** — CSV reader + mapping cache, WB client (с моками), sync engine flow
3. **Contract** — Pydantic модели, FastAPI routes (TestClient)

**Моки:** `respx` для HTTPX моков WB API. Не мокать внутренние вызовы — тестировать поведение.

---

## 3. Alternative Exploration: Что НЕ делать

| Идея | Почему отвергнуто |
|------|-------------------|
| Celery/Redis для фоновых задач | Оверхед, нет очереди циклов, синхронный цикл |
| PostgreSQL | Оверхед, SQLite достаточно для ~3к записей |
| Docker Compose | Запрещено: "без обязательного Docker" |
| Разделение на микросервисы | 3к товаров, 1 минута — монолит проще и надежнее |
| WebSocket для статусной страницы | Не требуется realtime, обновление по циклу |
| Полный retry на все ошибки | 4XX стоит 10 лимитов — опасно |
| Округление дробных остатков | SPEC: "не округляются — строка отклоняется" |
| Обнуление через DELETE | SPEC: "PUT с amount=0, не через DELETE" |

---

## 4. Incremental Validation: План поэтапной реализации

### Этап 1: Фундамент (config, models, logging, SQLite)
- [ ] `pyproject.toml` + зависимости
- [ ] `config.py` — Pydantic Settings с валидацией
- [ ] `models/` — Pydantic модели
- [ ] `storage/sqlite.py` — инициализация БД, миграции (простые CREATE TABLE)
- [ ] `utils/logging.py` — структурированное логирование с маскировкой
- [ ] Тесты: config загрузка, модели валидация, SQLite CRUD

### Этап 2: CSV + Маппинг
- [ ] `services/csv_reader.py` — чтение, валидация, статистика
- [ ] `services/mapping_cache.py` — кэш в памяти + SQLite, правила коллизий
- [ ] Тесты: CSV валидация (все кейсы из SPEC §2.3), маппинг коллизии

### Этап 3: WB HTTP Client
- [ ] `services/wb_client.py` — HTTPX async клиент
- [ ] Rate limit handling (headers, token bucket)
- [ ] Retry логика (экспоненциальная, 429 special handling)
- [ ] PUT stocks, POST verification, GET warehouses, POST cards/list
- [ ] Тесты: моки respx, rate limit симуляция, retry поведение

### Этап 4: Sync Engine (Оркестрация)
- [ ] `services/sync_engine.py` — полный цикл
- [ ] Батчинг до 1000, dedupe по chrtId
- [ ] Grace period timer для отсутствующего файла
- [ ] Запись в sync_history, sync_errors, problematic_rows
- [ ] Тесты: интеграционный полный цикл с моками

### Этап 5: Web UI (Статусная страница)
- [ ] `web/routes.py` — FastAPI app, routes `/`, `/health`, `/status-json`
- [ ] `web/templates/status.html` — Jinja2, все поля из SPEC §2.9
- [ ] `services/status_service.py` — агрегация данных для шаблона
- [ ] Тесты: TestClient, проверка полей в HTML

### Этап 6: Main Entry Point + Polish
- [ ] `main.py` — lifespan, цикл с drift correction, graceful shutdown
- [ ] `run.bat` / entry point
- [ ] README (запуск, сделано/не сделано, подтверждение)
- [ ] `.env.example`, `.gitignore`
- [ ] E2E тест: один цикл с моками

---

## 5. Открытые вопросы (для согласования)

1. **Bulk zero-out** — отменено продуктовым уточнением: при отсутствии/пустоте файла остатки на WB не трогать и сразу сообщить.
2. **Training API actual limits** — будут известны только при первом запуске
3. **WB 400 batch detail level** — возвращает ли детали по позициям?
4. **Grace period default** — 5 мин предложено, требует согласования
5. **Cache refresh frequency** — 1 час предложено
6. **Max retries** — 5 предложено

---

## 6. Резюме архитектуры

```
┌─────────────────────────────────────────────────────────────┐
│                      main.py                                │
│  ┌─────────────┐    ┌──────────────────────────────────┐   │
│  │  Lifespan   │───▶│  Sync Loop (asyncio, 60s drift)  │   │
│  │  (startup)  │    │  ┌────────────────────────────┐  │   │
│  └─────────────┘    │  │     SyncEngine.run_cycle()  │  │   │
│                     │  └─────────────┬───────────────┘  │   │
└─────────────────────┼────────────────┼────────────────────┘
                      ▼              ▼
        ┌─────────────────────┐ ┌──────────────────┐
        │   WB Client         │ │  Mapping Cache   │
        │ (HTTPX + rate limit)│ │ (SQLite + memory)│
        └─────────────────────┘ └──────────────────┘
                      ▲              ▲
                      │              │
        ┌─────────────────────┐ ┌──────────────────┐
        │   CSV Reader        │ │  SQLite Storage  │
        │ (validation, stats) │ │ (history, errors)│
        └─────────────────────┘ └──────────────────┘
                      ▲
                      │
        ┌─────────────────────┐
        │  FastAPI + Jinja2   │
        │  /status (HTML)     │
        │  /health (JSON)     │
        └─────────────────────┘
```

**Принципы:** Single responsibility, тестируемость через DI (передача клиентов в сервисы), явная обработка ошибок, никакого shared mutable state между циклами.

---

*Brainstorming завершён. Переход к написанию детального плана реализации (skill-writing-plans).*