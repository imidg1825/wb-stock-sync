# Design

## Context

The existing worker writes and verifies stock and records one SQLite history row per run. The dashboard reads that history, including in `--dashboard-only`.

## Goals / Non-Goals

Keep stock calculations and outcomes separate by warehouse. Reuse the current cycle structure and dashboard. Do not start a parallel worker, add a new dashboard route, or store marking codes in cycle history.

## Decisions

- Start calculations from the current validated CSV, not previously published WB balances. Use warehouse and product as the accounting scope; this prevents a repeat cycle or the other warehouse's orders from modifying the wrong balance.
- Reuse the existing cycle row with an optional structured `round2` summary instead of a separate monitoring history. `warehouses` is keyed by warehouse ID and provides `orders`, `items`, `quantity` and `write_status`; `marking` contains `verified`, `supplies` and `issues` (`order_id`, `reason`). `items` and `quantity` describe calculated balances, while `write_status` indicates whether those balances were published and verified.
- Add one dashboard section using the current design tokens and refresh path. Expose a typed projection of the saved summary through the existing HTML and JSON responses. Do not derive round-two results from legacy aggregate counters or publish raw marking data.

## Risks / Trade-offs

- Unavailable order information can make a calculated balance unsafe → suppress the affected writes and report the scope of the failure.
- A calculated zero and an unverified write are different outcomes → show the counts with the warehouse write status rather than claiming they represent verified remote stock.
- Older SQLite history lacks round-two data → preserve existing counters and omit the section until a summary is present.

## Migration Plan

Existing run history remains readable without round-two data; no historical metrics are backfilled. Test normal and read-only views against both kinds of run records using local fixtures.
