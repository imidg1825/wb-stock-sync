# Tasks: wb-stock-sync implementation and acceptance

## Phase 1: Foundation (Config, Models, Logging, SQLite) ✅

### Task 1.1: Project setup & .gitignore ✅
- [x] Create `pyproject.toml` with dependencies
- [x] Create `.gitignore` (before any commit)
- [x] Create `.env.example` without secrets
- [x] Create `run.bat` for Windows
- [x] **Test**: `pytest tests/unit/test_config.py -v` (passes)

### Task 1.2: Config & Models ✅
- [x] Implement `wb_stock_sync/config.py` (Pydantic Settings)
- [x] Implement `wb_stock_sync/models/stock.py` (all Pydantic models)
- [x] Implement `wb_stock_sync/models/status.py` (ServiceStatus)
- [x] **Test**: `pytest tests/unit/test_config.py tests/unit/test_models.py -v` (passes)

### Task 1.3: SQLite Storage ✅
- [x] Implement `wb_stock_sync/storage/sqlite.py` (thread-safe, 4 tables: mapping_cache, sync_history, sync_errors, problematic_rows)
- [x] **Test**: `pytest tests/unit/test_sqlite.py -v` (passes)

### Task 1.4: Logging & Retry Utils ✅
- [x] Implement `wb_stock_sync/utils/logging.py` (JSON-lines + token masking)
- [x] Classify transient vs permanent HTTP failures in `wb_stock_sync/utils/retry.py`
- [x] **Test**: `pytest tests/unit/test_retry_logic.py tests/unit/test_logging.py -v` (passes)

## Phase 2: CSV Reader & Mapping Cache ✅

### Task 2.1: CSV Reader ✅
- [x] Implement `wb_stock_sync/services/csv_reader.py` (read, validate, duplicates, 6 file states)
- [x] **Test**: `pytest tests/unit/test_csv_validation.py tests/unit/test_mapping_collisions.py tests/integration/test_csv_reader.py -v` (passes)

### Task 2.2: Mapping Cache ✅
- [x] Implement `wb_stock_sync/services/mapping_cache.py` (in-memory + SQLite, collisions, refresh from WB)
- [x] **Test**: Covered by integration tests

## Phase 3: WB HTTP Client ✅

### Task 3.1: WB Client Core ✅
- [x] Implement `wb_stock_sync/services/wb_client.py` (HTTPX, rate limiter, retry, 4 methods)
- [x] **Test**: `pytest tests/unit/test_rate_limit.py tests/integration/test_wb_client.py -v` (passes)

## Phase 4: Sync Engine ✅

### Task 4.1: Sync Engine ✅
- [x] Implement `wb_stock_sync/services/sync_engine.py` (full cycle orchestration)
- [x] Fail closed on missing/empty/header-only/damaged/unusable CSV without automatic bulk zeroing (employer clarification 04.12.2026).
- [x] **Test**: `pytest tests/integration/test_sync_engine.py tests/integration/test_sync_safety.py -v` (passes)

## Phase 5: Status Service & Web UI ✅

### Task 5.1: Status Service ✅
- [x] Implement `wb_stock_sync/services/status_service.py`
- [x] **Test**: Covered by integration tests

### Task 5.2: Web Routes & Template ✅
- [x] Implement `wb_stock_sync/web/routes.py` (FastAPI, lifespan, sync loop with drift correction)
- [x] Implement `wb_stock_sync/web/templates/status.html` with distinct CSV, delivery and verification metrics
- [x] Redesign status panel: industrial layout, grouped metrics, four tables, Telegram block, no grace/auto-zero UI
- [x] Extend `ServiceStatus` / `StatusService` presentation fields (warehouse, duration, Telegram factual state)
- [x] Deduplicate Telegram problem notification text without changing send/dedupe/recovery logic
- [x] Redesign to Modern Operations Dashboard: theme toggle, KPI cards, process strip, diagnostics tabs, verified-share
- [x] Harden responsive adaptation for 320–1920 px (touch targets, stacked process, table scroll, no page x-scroll)
- [x] Visual polish after owner review: RU labels/number formats, tabs/search/scrollbars, full-width tables
- [x] **Test**: `pytest tests/integration/test_status_page.py tests/integration/test_status_ui_redesign.py tests/unit/test_telegram_message_text.py -v`

## Phase 6: Main Entry & Integration ✅

### Task 6.1: Main Entry Point ✅
- [x] Implement `wb_stock_sync/main.py` and `wb_stock_sync/__main__.py`
- [x] **Test**: `pytest tests/e2e/test_full_cycle.py -v` (passes)

### Task 6.2: Verify technical behavior offline
- [x] Pin exact cards/stock contracts and warehouse/destination guards in mocked HTTP tests.
- [x] Cover stable CSV parsing, conflicts, fail-closed missing/empty/unusable export handling, recovery, and cache retention.
- [x] Cover incomplete verification, diagnostic budget, cancellation, status after restart, and single-pass startup.
- [x] Cover redaction of authorization, cookies, nested credentials and the configured token in HTTP logs.
- [x] Remove artificial HTTP body truncation; cover full large request/response logging with secret redaction.
- [x] Document owner manual acceptance results for training WB API and Telegram in project documentation.
- [x] Record offline verification after the 04.12.2026 fail-closed change: full pytest, Ruff, `git diff --check`, and strict OpenSpec validation.

### Task 6.3: Training-instance acceptance and submission
- [x] Owner completed a controlled training-instance sync after `c83908b`.
- [x] Owner completed a full training-API assortment run on warehouse `564411` (3038 CSV rows; 2949 sent/accepted/verified; 87 skipped; 2 duplicates; 0 send/verify errors; 0 mismatches; 14.94 s; `partial` due to skipped rows).
- [x] Owner verified Telegram through the working service: problem notice 14:10, no duplicate at 14:11, no WB requests while CSV missing, clearance at 14:13, resync 8.46 s with all 2949 verified.
- [x] Owner visual acceptance: light/dark themes, mobile browser emulation, barcode search, pagination, Telegram bot button, `--dashboard-only` on saved real results, unfinished-cycle presentation.
- [x] Owner independent checks: pytest 174 passed; Ruff all checks passed; Git history token-pattern scan found no matches (not an absolute secrecy guarantee).
- [x] Three launch modes accepted: `run.bat`, `run.bat --once`, `run.bat --dashboard-only`.
- [ ] Confirm ongoing catalogue pagination, stock API response shape, timing and rate-limit headers remain stable on authorized training data only.
- [ ] Confirm how the production export is published (atomic replace vs in-place write).
- [x] Implement optional Telegram appearance/clearance alerts with SQLite dedupe, separate HTTP client, and mocked delivery tests.
- [x] Harden Telegram delivery: no inline permanent retries, 429 `retry_after` without blocking sync, separated CSV/delivery state, token redaction for httpx errors, `--once` completes one attempt.
- [x] Add `run.bat --dashboard-only`: read-only status panel from working SQLite without sync loop, WB/Telegram API, or token requirements; «Режим просмотра» indicator; help/SPEC/OpenSpec updated; tests cover no network and no background cycles.
- [x] Add `TELEGRAM_TRUST_ENV` for Telegram-only proxy env handling and readable ConnectTimeout diagnostics.
- [ ] Update README, review the unmodified session export and prepare submission only after acceptance.
- [ ] Official portfolio publication sign-off (not declared complete by owner technical acceptance).