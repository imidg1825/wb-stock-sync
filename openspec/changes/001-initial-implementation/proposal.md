# Proposal: Initial Implementation of wb-stock-sync

## Summary
Synchronize FBS stock from `stocks.csv` to the employer's training instance and expose the last cycle, verified updates, and errors. Functional development is complete: offline verification passes, and the project owner completed manual acceptance on the training Wildberries API and Telegram on 04.12.2026 (full assortment run, live Telegram appear/clear via the working service, UI/`--dashboard-only`). Official portfolio publication is not declared complete.

## Problem
- Manager manually updates stock on WB → delays → selling out-of-stock items
- ~3,000 products, CSV updated externally
- Training WB API at `wildberries.ru`; only warehouse `564411` is authorized

## Capabilities
### New Capabilities
- `stock-sync`: validate the export, safely update and verify stock from a usable CSV, persist results, and report them locally.

## Solution
Monolithic async Python service with:
- **FastAPI** for status page (Jinja2 SSR)
- **HTTPX** for WB API calls with rate limiting & retry
- **SQLite** for mapping cache (barcode→chrtId) + sync history
- **Pydantic** for config validation & data models
- **TDD** approach: tests first, then implementation

## Scope
The original assignment requests minute polling, per-product writes, immediate zeroing of the entire stock on absence or emptiness, retry on API errors, detailed logs, and a status page. The employer explicitly agreed to batching and to reporting skipped bad CSV rows while processing the others. Verification, diagnostics, and limited transient retry were proposed together and received a general “Ок”.

On 04.12.2026 the employer replaced the original empty/missing-file zeroing rule with a fail-closed rule. Verbatim clarification:

> «Нет, если файла нет или он пустой — ничего не трогай на WB и сразу скажи мне».

The employer also agreed that optional Telegram alerts may notify when such a problem appears and when it clears, without duplicating the same message every minute. This change implements those alerts via the official Telegram Bot API using the existing HTTPX dependency, disabled by default.

In scope:
- Configuration via environment variables or `.env`, with a training-origin and warehouse guard.
- CSV validation and atomic, paginated barcode mapping.
- Batch PUT plus POST verification, bounded retry and diagnostics, and structured sanitized logs.
- Immediate failure with no WB stock changes when the export is missing, empty, header-only, damaged, unstable, or has no correct product rows; per-SKU amount `0` remains a normal update.
- Optional Telegram appear/clear alerts for blocking CSV problems, with SQLite-backed dedupe and a separate HTTP client.
- Periodic status server, separate demo, single-pass mode (`run.bat --once`) using the same stock-update rules, and read-only dashboard viewing (`run.bat --dashboard-only`) from saved SQLite without sync or outbound APIs.

Out of scope: live production WB, writes to any other warehouse, changes to cards/warehouses/orders, Docker, external data stores, WebSocket updates, creating a real Telegram bot for the employer operator, final packaging/README submission, and official portfolio publication sign-off. Owner visual acceptance of the status panel (themes, mobile emulation, search, pagination, Telegram button, `--dashboard-only`) was completed on 04.12.2026.

## Success Criteria
- Offline: mocked contract, fail-closed export handling, full sanitized HTTP journals, counter integrity, one-pass startup, and status page; full pytest, Ruff, and strict OpenSpec validation (owner independently confirmed pytest 174 passed and Ruff clean on 04.12.2026).
- Training-instance, Telegram-via-service, visual UI, and `--dashboard-only` acceptance results from the project owner are recorded in project documentation (manual checks dated 04.12.2026).
- Submission actions (README, history export, `.git` in the archive and size limit) and official portfolio publication remain separate from owner technical acceptance.
