# Stock synchronization

## Purpose

Keep the employer's training FBS warehouse in sync with the seller's CSV export and report the evidence and exceptions for each attempted cycle.

## ADDED Requirements

### Requirement: Controlled execution
The service SHALL start an initial cycle and poll the configured CSV every 60 seconds by default, without overlapping cycles for the same database. It SHALL also support one explicit cycle without a web server and a read-only dashboard view without synchronization.

#### Scenario: Another process holds the database lock
- **WHEN** a second worker or one-shot invocation uses the same database file
- **THEN** it stops before synchronizing or changing the running worker's state

#### Scenario: One-shot execution
- **WHEN** an operator invokes `run.bat --once` with a valid configuration and a usable export
- **THEN** it executes exactly one cycle with the same stock-update rules as the periodic worker, persists the result, and exits

#### Scenario: Dashboard-only viewing
- **WHEN** an operator invokes `run.bat --dashboard-only`
- **THEN** the local status panel serves saved SQLite results without starting the sync scheduler, without WB or Telegram API calls, without requiring those tokens, and without altering stocks, sync history, or notification state

### Requirement: Validate rows without hiding valid data
The service SHALL read a stable UTF-8 snapshot with optional BOM and a `баркод;остаток` header. It SHALL report bad rows with their source row number and exclude malformed or conflicting data from writes.

#### Scenario: A malformed row is followed by a valid row
- **WHEN** a damaged CSV row, non-finite value or fractional amount occurs before a valid record
- **THEN** only the valid record is eligible for update and the rejected line is reported

#### Scenario: Conflicting aliases
- **WHEN** valid values for barcodes mapping to the same `chrtId` disagree
- **THEN** no update for that `chrtId` is sent, including via another alias

#### Scenario: Explicit zero for one product
- **WHEN** a valid CSV row carries amount `0` for a mapped product
- **THEN** the service updates that product's stock to zero and does not treat the row as a blocking export problem

### Requirement: Complete and durable mapping
The service SHALL obtain the barcode-to-size mapping from validated Content API pages. It SHALL atomically replace a same-configuration snapshot only with a complete non-empty mapping, saving its actual refresh time.

#### Scenario: Paginated catalogue
- **WHEN** `cursor.total` reaches the requested limit of 100
- **THEN** the next request includes `limit`, `updatedAt`, and `nmID` inside `settings.cursor` and retains filter and sort

#### Scenario: Damaged refresh
- **WHEN** a cursor repeats, the page limit is exceeded, a malformed page occurs, or no usable mapping is returned
- **THEN** a previously valid same-configuration mapping and its refresh time are preserved

### Requirement: Limit the destination and request contract
The service MUST restrict stock writes to warehouse `564411` on a configured approved HTTPS host. It MUST NOT follow redirects or modify cards, orders, or warehouses.

#### Scenario: Valid stock write
- **WHEN** the allowed warehouse is confirmed accessible and mapped rows are available
- **THEN** the service sends PUT requests with at most 1000 unique `chrtId` and integer `amount` values between 0 and 100000; only HTTP 204 counts as acceptance

#### Scenario: Wrong warehouse or production origin
- **WHEN** an operator configures warehouse `853138`, a production API origin, or an origin containing credentials
- **THEN** no HTTP requests are made with that configuration

### Requirement: Bound transient work
The service SHALL limit retries to temporary network errors and HTTP 429, 500, 502, 503 or 504. It SHALL pace Content and Marketplace separately, recognize server cooldowns, and share a single diagnostic budget across all batches in a cycle.

#### Scenario: Long server cooldown
- **WHEN** a valid rate-limit header asks for more than ten seconds of waiting
- **THEN** the current operation ends without sleeping for the full delay and later requests to that API respect the advertised cooldown in the same process

#### Scenario: HTTP 400 on a batch
- **WHEN** an otherwise valid multi-item PUT receives HTTP 400
- **THEN** the service can diagnose individual items only within the remaining cycle budget; it does not split auth, rate-limit, or network errors

### Requirement: Fail closed on unusable export without touching WB stocks
The service MUST NOT change any WB stocks when the configured export is missing, empty, header-only, damaged, unstable, or has no correct product rows. It MUST report the problem immediately and resume automatically when a usable export appears.

#### Scenario: Employer clarification for missing or empty file
- **WHEN** the configured export is missing or empty
- **THEN** the service follows the employer clarification dated 04.12.2026 (verbatim): «Нет, если файла нет или он пустой — ничего не трогай на WB и сразу скажи мне»

#### Scenario: Missing or empty export
- **WHEN** the CSV path is absent, the file is 0 bytes, or only a valid header is present
- **THEN** the cycle fails immediately, no stock PUT or stock verification request is sent, and the reason is visible on the status page and in persisted errors

#### Scenario: Damaged, unstable, or fully unusable rows
- **WHEN** the snapshot is damaged or unstable, or every data row is rejected so no correct product update remains
- **THEN** no stock amounts are changed on WB and the blocking or row-level reasons remain visible

#### Scenario: Recovery after a blocking export problem
- **WHEN** a later cycle observes a stable export with at least one correct product row
- **THEN** ordinary synchronization continues without a manual reset

#### Scenario: File checked before Marketplace stock calls
- **WHEN** the export is unusable
- **THEN** the service records the problem before making unnecessary Marketplace stock requests

### Requirement: Distinguish acceptance from verification
The service SHALL check the actual amounts of accepted items, including zero updates, and count only returned values equal to the expectations as verified.

#### Scenario: Verification returns a subset
- **WHEN** a POST response omits one of the requested IDs
- **THEN** the absent ID is a verification error, never a zero value or a confirmed update

#### Scenario: Actual value differs
- **WHEN** a returned amount differs from the requested value
- **THEN** the mismatch is recorded separately from transport and send errors

### Requirement: Persist and present each cycle
The service SHALL persist terminal cycle results and expose them in a Russian-language local status page and JSON endpoint. The status SHALL distinguish CSV row counts from unique stock item counts and show the last successful cycle across restarts.

#### Scenario: Mixed results
- **WHEN** a cycle verifies the accepted goods but skipped invalid rows or has unresolved updates
- **THEN** the status is partial and shows the separate skipped, accepted, verified, send-error, verification-error, and mismatch figures

#### Scenario: Process interruption
- **WHEN** a worker is canceled or restarts after an unfinished cycle
- **THEN** the interrupted attempt is not reported as successful or left indefinitely running

### Requirement: Modern operations dashboard
The local status page SHALL present a Russian Modern Operations Dashboard with approved palette (`#111D30`, `#2563EB`, `#0891B2`, `#10B981`, `#F59E0B`, `#EF4444`), light/dark themes persisted in `localStorage`, KPI cards, a CSV→sent→accepted→verified process strip with verified-share of attempted sends (empty when denominator is zero), compact secondary metrics, and a diagnostics tab center. It MUST NOT invent production metrics or charts and MUST NOT show obsolete auto-zero or grace-timer UI.

#### Scenario: Dashboard composition
- **WHEN** an operator opens the status page after a cycle with mixed outcomes
- **THEN** the page shows warehouse «Основной склад» with id, four KPI cards, the process strip, remaining metrics, and diagnostics tabs for bad CSV rows, send errors, verification errors, and mismatches

#### Scenario: Theme persistence and diagnostics state
- **WHEN** the operator toggles theme or selects a diagnostics tab and search query
- **THEN** theme choice is stored in `localStorage`, and auto-refresh preserves the active tab and search text

#### Scenario: Responsive phones and tablets
- **WHEN** the status page is viewed at widths from 320px through common phone/tablet/desktop sizes
- **THEN** KPI cards and overview reflow, the process strip stacks vertically on narrow screens, diagnostics tabs/search/pagination remain touch-usable, tables scroll horizontally inside their containers, and the page itself does not require horizontal scrolling

#### Scenario: Mismatch actual values are not marked successful
- **WHEN** verification mismatches are rendered
- **THEN** the actual stock column uses a warning tone and MUST NOT use the success green accent

#### Scenario: Unusable CSV without grace UI
- **WHEN** the export is missing or empty
- **THEN** the page explains that WB stocks were not changed and does not show an auto-zero or grace-period waiting panel

#### Scenario: Demo mode for visual acceptance
- **WHEN** the operator runs the local demo entrypoint
- **THEN** the page marks demonstration mode and uses mocked data without calling real Wildberries or Telegram APIs

#### Scenario: View-only mode indicator
- **WHEN** the operator opens the status page via `--dashboard-only`
- **THEN** the page shows a clear «Режим просмотра» indicator, keeps themes/search/pagination/refresh, does not substitute demo data, and correctly presents the waiting state when no prior cycles exist

#### Scenario: Unfinished cycle in view-only mode
- **WHEN** the latest saved sync row has status `running` and no `finished_at`, and the operator uses `--dashboard-only`
- **THEN** the panel presents «Цикл не завершён» without rewriting the SQLite history, without claiming the cycle is actively executing, and without treating it as successful

### Requirement: Status panel Telegram presentation
The status page SHALL show a compact Telegram block with factual enablement, configuration completeness, and delivery phase from available data, plus the public bot URL. It MUST NOT reveal the bot token or chat id and MUST NOT claim Telegram is connected without delivery evidence. Presentation fields MUST NOT change sync or WB contracts.

#### Scenario: Telegram presentation without secrets
- **WHEN** Telegram is disabled, incompletely configured, or has a stored delivery phase
- **THEN** the panel shows factual status text, links to `https://t.me/wb_stock_sync_monitor_bot`, and never renders the bot token, chat id, or a false “connected” claim

### Requirement: Detailed sanitized HTTP logging
The service SHALL retain per-attempt request and response diagnostics with full request and response bodies, including large catalogue payloads, without disclosing Wildberries or Telegram access tokens, Authorization, cookies, or sensitive nested values. Logs MUST remain JSON-lines with rotation, cycle ID, HTTP status, headers, duration, and attempt number.

#### Scenario: A mocked response echoes credentials
- **WHEN** a response contains sensitive headers, nested credential fields, or the configured token in text
- **THEN** the log preserves operational context such as method, status, duration, attempt, and cycle ID without storing the secrets

#### Scenario: Large catalogue body exceeds the former truncation threshold
- **WHEN** a request or response body encodes to more than 262144 JSON characters after redaction
- **THEN** the complete body is retained in the journal without a truncated preview marker

### Requirement: Optional Telegram alerts for export problems
Optional Telegram notifications SHALL report blocking CSV problems and later usable exports without per-minute duplicates, using a dedicated HTTP client and no Wildberries credentials. Observed CSV state MUST stay separate from delivery state; the sync cycle MUST NOT sleep for Telegram cooldowns; the bot token MUST be redacted from logs and exceptions.

#### Scenario: Problem appears once
- **WHEN** a blocking missing/empty/unusable export condition is first observed after a healthy or unknown state and Telegram is fully configured
- **THEN** at most one appearance notification is sent for that episode after a successful Telegram response; the message body uses the cycle detail once and MUST NOT duplicate the short title or a second “stocks unchanged” line when the detail already says so

#### Scenario: Problem clears once
- **WHEN** a usable export appears after a successfully notified blocking episode
- **THEN** at most one clearance notification is sent; the message MUST NOT claim a verified stock synchronization success

#### Scenario: Delivery failure, cooldown, and restart
- **WHEN** Telegram is unreachable, returns HTTP 429 with `parameters.retry_after`, or returns a permanent 400/401/403/404 rejection
- **THEN** synchronization continues without an in-cycle wait, at most one send attempt is made in the cycle, later cycles honor the stored cooldown, and delivery state is persisted in SQLite across restarts

#### Scenario: New problem after undelivered clearance
- **WHEN** clearance delivery failed and the export becomes unusable again
- **THEN** a new appearance notification is attempted for the new episode

#### Scenario: Disabled or incomplete configuration
- **WHEN** Telegram alerts are disabled or the bot token/chat id is missing
- **THEN** no Telegram HTTP requests are made and the main service keeps running

#### Scenario: Proxy environment for Telegram only
- **WHEN** `TELEGRAM_TRUST_ENV` is enabled
- **THEN** the Telegram HTTP client may honor proxy-related environment variables while the Wildberries client keeps `trust_env=False`

#### Scenario: Empty ConnectTimeout diagnostic
- **WHEN** Telegram transport fails with an empty `ConnectTimeout` message
- **THEN** the journal records a clear connection-timeout reason without the bot token
