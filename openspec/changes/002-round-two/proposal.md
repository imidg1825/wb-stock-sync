# Round two: order-aware stock sync and marking verification

## Why

Stock exported from the warehouse can include units already committed to orders. The operator needs cycle-level evidence of the resulting balances and marking verification, without access to the codes themselves.

## What Changes

- Account for applicable orders when determining publishable stock for each warehouse authorized for round two.
- Verify marking for applicable orders and record the affected supplies and failed order IDs with safe reasons.
- Expose the saved warehouse and marking summary in the existing dashboard and status JSON, including in read-only mode.
- Preserve the unusable-export guard and the training API boundary; do not broaden writes beyond the explicitly approved operations and warehouses.

## Capabilities

### New Capabilities
- `order-aware-stock-sync`: Warehouse-level order accounting, marking verification, and cycle reporting.

### Modified Capabilities
None archived. `001-initial-implementation` remains open; this follow-up records the round-two scope separately.

## Impact

Synchronization, Wildberries client, SQLite cycle history, dashboard, and operator documentation. Verification uses offline mocks; this change does not constitute live API acceptance.
