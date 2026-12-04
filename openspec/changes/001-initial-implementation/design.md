# Design: wb-stock-sync Architecture

## Component Diagram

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
        │  / (HTML)           │
        │  /status-json       │
        └─────────────────────┘
```

## Module Structure

```
wb_stock_sync/
├── main.py                 # Entry point: uvicorn, --once, or --dashboard-only
├── runtime.py              # Shared startup/cleanup, worker lock, dashboard backend
├── config.py               # Pydantic Settings (.env)
├── models/
│   ├── stock.py            # CSVRow, ValidatedStockRow, StockBatch, VerificationResult, SyncCycleResult
│   └── status.py           # ServiceStatus for template
├── services/
│   ├── csv_reader.py       # CSV read/validate, duplicate detection
│   ├── mapping_cache.py    # In-memory + SQLite cache, collision rules
│   ├── wb_client.py        # Async HTTPX client, rate limiter, retry
│   ├── sync_engine.py      # Orchestration: read→map→batch→PUT→verify
│   ├── telegram_client.py  # Dedicated Telegram Bot API client
│   ├── telegram_notifier.py# Appear/clear CSV-problem alerts with dedupe
│   └── status_service.py   # Aggregate data for status page
├── storage/
│   └── sqlite.py           # Thread-safe SQLite: mapping, history, errors
├── utils/
│   ├── logging.py          # JSON-lines + token masking formatter
│   └── retry.py            # Transient error classification (shared by WBClient)
└── web/
    ├── routes.py           # FastAPI app, lifespan, /, /status-json, /health
    └── templates/
        └── status.html     # Modern Operations Dashboard (themes, KPI, process, tabs)
```

## Data Models (SQLite)

### `mapping_cache`
| Column | Type | Constraints |
|--------|------|-------------|
| barcode | TEXT | PK(part), NOT NULL |
| chrt_id | INTEGER | PK(part), NOT NULL |
| updated_at | TIMESTAMP | DEFAULT CURRENT_TIMESTAMP |
| **Indexes** | | `idx_mapping_barcode`, `idx_mapping_chrt_id` |

### `sync_history`
| Column | Type | Constraints |
|--------|------|-------------|
| id | INTEGER | PK, AUTOINCREMENT |
| started_at | TIMESTAMP | NOT NULL |
| finished_at | TIMESTAMP | |
| status | TEXT | NOT NULL (running/success/partial/failed/idle) |
| rows_read | INTEGER | DEFAULT 0 |
| rows_valid | INTEGER | DEFAULT 0 |
| rows_updated | INTEGER | DEFAULT 0 |
| rows_verified | INTEGER | DEFAULT 0 |
| rows_skipped | INTEGER | DEFAULT 0 |
| rows_failed | INTEGER | DEFAULT 0 |
| rows_duplicates, rows_targeted, rows_attempted, rows_verify_failed, verification_was_performed | INTEGER | Additive migration |
| missing_file_timer_active | BOOLEAN | DEFAULT FALSE |
| missing_file_timer_remaining_sec | INTEGER | |

### `sync_errors`
| Column | Type | Constraints |
|--------|------|-------------|
| id | INTEGER | PK, AUTOINCREMENT |
| sync_id | INTEGER | FK → sync_history.id |
| error_type | TEXT | NOT NULL (send/verification/read/mapping) |
| barcode | TEXT | |
| chrt_id | INTEGER | |
| message | TEXT | NOT NULL |
| expected, actual | INTEGER | Nullable; structured verification mismatch |
| created_at | TIMESTAMP | DEFAULT CURRENT_TIMESTAMP |

### `problematic_rows`
| Column | Type | Constraints |
|--------|------|-------------|
| id | INTEGER | PK, AUTOINCREMENT |
| sync_id | INTEGER | FK → sync_history.id |
| row_number | INTEGER | NOT NULL |
| barcode | TEXT | NOT NULL |
| stock_raw | TEXT | |
| reason | TEXT | NOT NULL |
| details | TEXT | |

`mapping_snapshot` holds the scope and actual completion time of the current mapping; it commits with the mapping rows. Legacy tables `absence_state` and `managed_items` remain for SQLite compatibility with existing databases but are no longer used for automatic stock zeroing after the 04.12.2026 requirement change. `telegram_alert_state` persists per-scope CSV-problem alert delivery so appear/clear notifications survive restarts without minute-level duplicates. Scope fingerprints tie state to API configuration and token without storing the raw token. Legacy mapping without provenance is refreshed before production reuse. On startup, previously interrupted `running` rows are finalized as failed.

## Key Algorithms

### CSV Validation (per SPEC §2.3)
1. Barcode: 8-14 digits regex
2. Stock: exact decimal parsing, integer, ≥0, ≤100000; no rounding
3. Duplicates: same barcode+stock → dedupe; conflicting → skip all
4. Mapping: missing/ambiguous → skip; equal aliases for one `chrtId` coalesce, incompatible aliases or a conflicting duplicate block that item

### Rate Limiting (WB API headers)
- Independent pacing for Content (1.0 s) and Marketplace (0.6 s); timed exhaustion/cooldowns use a monotonic clock.
- Track `X-Ratelimit-Remaining`, `X-Ratelimit-Limit`, `X-Ratelimit-Reset`, `X-Ratelimit-Retry` and `Retry-After`. Durations are seconds; inspect the actual training contract before tuning.
- Avoid occupying a cycle for server waits greater than 10 s; later requests in the process respect the deadline.

### Retry Policy
- Transient: 429, 500, 502, 503, 504 and suitable network exceptions → at most 3 attempts.
- Permanent failures: no retry. A logical write consumes at most one attempt in diagnostic mode.

### Batch Splitting (SPEC §2.13)
- On 400 for a multi-item batch, send limited diagnostic requests using a shared cycle budget.
- Do not split systemic failures. Verify only HTTP 204 items, with no inference for missing verification response entries.

### Unusable export fail-closed (SPEC §2.2)
- Missing path, 0-byte file, header-only CSV, damaged/unstable snapshot, and exports with no correct product rows fail immediately.
- No Marketplace stock PUT/POST is issued for those states; the reason is persisted for the status page and journal.
- A later cycle with a stable export and valid product rows resumes ordinary synchronization automatically.
- Explicit per-row amount `0` remains a normal targeted update.
- Periodic and `--once` modes share the same stock-update rules. Scheduled mode is single-worker with a file-specific SQLite write lock; a run finalizes its metrics and details atomically.

### Optional Telegram alerts
- Dedicated HTTPX client to `api.telegram.org`; never reuses WB Authorization headers. `TELEGRAM_TRUST_ENV` (default true) controls proxy env handling for Telegram only; WB client stays on `trust_env=False`.
- Disabled by default (`TELEGRAM_ENABLED=false`). Incomplete token/chat configuration logs a warning and skips API calls.
- Empty httpx transport errors such as `ConnectTimeout("")` are mapped to explicit Russian diagnostics before logging.
- SQLite `telegram_alert_state` stores factual `csv_issue`, delivery phase (`idle` / `need_problem` / `problem_sent` / `need_clearance`), and `retry_not_before`.
- One send attempt per cycle; no in-cycle sleep. Permanent 400/401/403/404 use a multi-minute inter-cycle cooldown; 429 stores `parameters.retry_after` without blocking the sync loop; transient failures retry on a later cycle.
- A failed clearance followed by a new CSV problem transitions back to `need_problem` so the new episode is not missed.
- `--once` awaits the single attempt and exits; no background Telegram tasks.
- Bot token is redacted from app logs, exception text, and httpx/httpcore log filters (including Bot API path URLs).
- Problem message text prefers the cycle detail once and avoids repeating the short title or a second “stocks unchanged” line when the detail already says so.

### Status monitoring panel
- FastAPI + Jinja2 SSR with auto-refresh JSON; no external CDN/fonts/UI frameworks.
- Modern Operations Dashboard: graphite header, approved SaaS palette, light/dark themes via `localStorage`, local SVG icons, KPI cards, process strip with verified/attempted share (null-safe), compact secondary metrics, Telegram card, diagnostics tabs.
- Presentation fields: warehouse name/id, cycle duration, Moscow timestamps, verified share, split exception tables, Telegram enablement/configuration/delivery labels without secrets.
- Auto-refresh preserves active diagnostics tab and search queries; mismatch actual values use warning tone, never success green.
- Responsive breakpoints cover 320/360/390/430/768/1024/1920: stacked header actions, vertical process strip, touch targets ≥44px, table-only horizontal scroll, `overflow-x: hidden` on the page shell.
- Polish: Russian product subtitle «Центр управления остатками», Russian decimal commas in duration/share formats, themed scrollbars, full-width diagnostic tables on desktop, two-row touch tabs on phones, search icon inset in the field.
- Obsolete grace-timer / auto-zero UI removed; fail-closed CSV messaging states that WB stocks were unchanged.
- `demo.py` marks demonstration mode for owner visual acceptance without live APIs.
- `--dashboard-only` opens SQLite via `DashboardBackend` / `open_dashboard` without worker lock, WBClient, TelegramNotifier, sync loop, or `mark_interrupted_cycles`; UI shows «Режим просмотра» over saved results (or waiting state) without demo substitution.
- In view-only mode, a leftover `running` row (no `finished_at`) is presented as «Цикл не завершён» without rewriting history; empty history remains «Ожидание».
- Owner manual acceptance 04.12.2026 confirmed: full training assortment sync (3038 CSV rows / 2949 verified, `partial` due to skipped rows), Telegram appear/clear via the working service without WB calls while CSV is missing, themes/mobile/search/pagination/Telegram button, and `--dashboard-only` on saved real results.

## Security
- Token from environment or ignored `.env`; no eager config on import
- `.env.example` without secrets
- Raw `Authorization`, cookies, configured WB/Telegram tokens and nested credential fields masked; HTTP bodies are logged in full (no artificial 256 KiB preview truncation); logs rotate (5 MiB, three backups)
- Configured HTTPS origins are allowed only under `wildberries.ru` or reserved `.test`; redirects and environment proxies are disabled
- `564411` is checked in configuration, before sends, and at the HTTP client boundary
- No token in model context / terminal output
- Claude session export checked manually for secrets (no history editing)

## Configuration (Pydantic Settings)
All parameters via `.env` / env vars with validation:
- `WB_API_TOKEN` (required)
- `WB_MARKETPLACE_URL`, `WB_CONTENT_URL`, `WB_COMMON_URL` (defaults from assignment)
- `WB_WAREHOUSE_ID` (required, only `564411`)
- `STOCKS_CSV_PATH` (default `./stocks.csv`)
- `DB_PATH` (default `./wb_sync.db`)
- `SYNC_INTERVAL_SECONDS` (default 60, 10-3600)
- `STATUS_PORT` (default 8080)
- `LOG_PATH`, `LOG_LEVEL`
- `MAPPING_CACHE_REFRESH_HOURS` (default 1)
- `MAX_DIAGNOSTIC_REQUESTS_PER_CYCLE` (default 10)
- `TELEGRAM_ENABLED` (default false), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_TRUST_ENV` (default true)