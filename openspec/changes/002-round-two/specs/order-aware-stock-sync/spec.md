# Order-aware stock synchronization

## Purpose

Publish warehouse balances that account for applicable orders and show the operator the stock and marking outcome of each cycle.

## ADDED Requirements

### Requirement: Calculate and write stock independently per warehouse
The service SHALL account for applicable orders against the current export by warehouse and product. The resulting quantity MUST NOT be negative. Writes MUST remain in the approved training environment and be limited to warehouses `564411` and `853138`.

#### Scenario: Same item at both warehouses
- **WHEN** an item occurs in both warehouses with different export quantities and applicable orders
- **THEN** each published quantity uses only its own warehouse's input and orders; a repeat cycle does not deduct again from the previously published balance

#### Scenario: Order data is not reliable
- **WHEN** the service cannot establish which orders to count for a warehouse
- **THEN** the service does not write speculative balances for that warehouse and reports the skipped write

#### Scenario: An order moves to a supply, sells, or is canceled
- **WHEN** a known order is confirmed in a supply, shipped, or sold against the unchanged CSV
- **THEN** it continues consuming one unit at its own warehouse even after restart
- **AND** an order canceled by supplier, client, or because of a defect no longer consumes a unit

#### Scenario: An unknown warehouse appears in the export
- **WHEN** a row's warehouse name does not map to either approved ID
- **THEN** the service reports that row without publishing it

#### Scenario: Export is unusable
- **WHEN** the export is missing, empty, or otherwise unusable
- **THEN** the service does not write stock and reports the export problem

### Requirement: Match marking candidates by catalog ownership
The service SHALL process only FBS orders for `TS-0298` and `TS-0499` whose seller article and variant match the catalog and whose code GTIN matches that variant unambiguously.

#### Scenario: An order is ready for marking
- **WHEN** an eligible order matches an available code and can be placed in a compatible supply
- **THEN** the service places the order if necessary, applies the marking and counts it as verified only after obtaining matching metadata from WB

### Requirement: Reconcile marking metadata without exposing codes
The service SHALL attach a reserved code only to a confirmed supply member when WB exposes SGTIN via `metaDetails`, with legacy `meta.sgtin` only as a training-host fallback. Marking codes MUST NOT appear in logs, persisted diagnostics, or monitoring output.

#### Scenario: A write outcome is uncertain
- **WHEN** creating a supply, adding an order, or attaching a code may already have succeeded
- **THEN** the service reconciles supplies by its journaled name, membership by order ID, and codes by metadata readback
- **AND** it does not allocate a reserved code to a second order, blindly duplicate a supply, move another order, or hand a supply to delivery

#### Scenario: Mixed marking results
- **WHEN** some eligible orders pass verification and other orders cannot be completed
- **THEN** the report shows the verified count, supply IDs and affected order IDs with reasons, without including any marking codes

### Requirement: Present the latest saved round-two outcomes
The dashboard and status JSON SHALL report the counted orders, resulting stock positions and total units, and write outcome by warehouse, plus the marking summary. The dashboard SHALL keep its existing themes, responsive layout, and refresh behavior.

#### Scenario: Reading a mixed cycle
- **WHEN** an operator opens or refreshes the dashboard after a round-two cycle with different outcomes per warehouse
- **THEN** the page and JSON expose each warehouse's actual status and the marking results from that same cycle

#### Scenario: Reading historical data
- **WHEN** the latest saved cycle has no round-two data, including in dashboard-only mode
- **THEN** no round-two results are inferred, and the original monitoring metrics remain available
