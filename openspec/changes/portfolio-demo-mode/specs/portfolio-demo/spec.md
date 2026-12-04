# Spec Delta

## Purpose

Обеспечивает безопасный циклический демонстрационный режим и корректное отображение итогов складов на статус-панели для портфельного показа без доступа к учебному стенду.

## ADDED Requirements

### Requirement: Warehouse items count renders as a number on SSR
The status page MUST render the warehouse positions count as a numeric value in the initial HTML response, not as a Python method representation.

#### Scenario: Initial SSR shows numeric items
- **WHEN** the status page is rendered with saved round-two warehouse results that include an `items` count
- **THEN** the warehouse table cell for positions MUST contain that integer as text
- **AND** the HTML MUST NOT contain the substring `built-in method items`

#### Scenario: JSON refresh keeps numeric items
- **WHEN** the client refreshes status data via `/status-json` after round-two results are saved
- **THEN** each warehouse object MUST expose `items` as a JSON number equal to the saved count

### Requirement: Demo mode uses isolated synthetic runtime
The demonstration mode MUST run against synthetic local fixtures only and MUST NOT read the working `.env`, call external network APIs, use real API tokens, send Telegram notifications, or mutate the working production SQLite database.

#### Scenario: Demo paths stay on demo fixtures
- **WHEN** demonstration mode starts
- **THEN** it MUST use dedicated demo database and log paths and listen on port 8082
- **AND** it MUST construct settings without loading the working environment file

#### Scenario: Isolation checks catch leakage
- **WHEN** automated isolation checks run for demonstration mode
- **THEN** they MUST fail if demonstration mode would open the working SQLite path, enable Telegram delivery, or construct a live HTTP WB client for marketplace calls

### Requirement: Cyclic demo shows round-two warehouse and order behaviour
The demonstration mode MUST cycle through synthetic multi-warehouse stock sync so a viewer can observe live panel updates for two warehouses, independent stocks, new orders, order-aware stock reduction, order cancellation, and protection against double subtraction.

#### Scenario: Two warehouses with independent stocks
- **WHEN** a demonstration cycle runs with synthetic inventory for Основной and Химки
- **THEN** the round-two warehouse summary MUST include both warehouse IDs with independent item and quantity outcomes

#### Scenario: Orders reduce stock once
- **WHEN** a synthetic new order is introduced for a mapped item and later remains counted
- **THEN** published stock for that item MUST decrease by the counted orders
- **AND** a subsequent cycle without inventory change MUST NOT subtract the same order again

#### Scenario: Cancelled order stops consuming stock
- **WHEN** a previously counted synthetic order is cancelled in the demo API imitation
- **THEN** later cycles MUST stop counting that order toward stock reduction according to existing order rules

### Requirement: Cyclic demo shows supply and marking behaviour
The demonstration mode MUST exercise supply creation/reuse and marking assignment on synthetic data, including a missing-code case, duplicate API payload handling, and recoverable diagnostic errors, without exposing real marking code contents on the status page.

#### Scenario: Supply reuse and marking verification
- **WHEN** a marked synthetic order becomes eligible across successive demo cycles
- **THEN** the demo MUST create or reuse a synthetic supply
- **AND** verified marking counts or safe issue reasons MUST appear in round-two marking summary

#### Scenario: Missing suitable marking code is visible safely
- **WHEN** a synthetic marked order has no matching free code
- **THEN** the marking summary MUST record a safe reason such as `marking_code_unavailable`
- **AND** raw marking codes MUST NOT appear in status HTML or `/status-json`

#### Scenario: Recoverable API imitation error
- **WHEN** the demo API imitation injects a transient failure and later recovers
- **THEN** a later cycle MUST continue and update the status panel without contacting external hosts
