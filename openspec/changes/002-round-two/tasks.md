# Tasks

## 1. Synchronization

- [x] 1.1 Parse and validate warehouse-scoped inputs and account for applicable orders; cover independent balances, restart and unavailable order data with offline tests.
- [x] 1.2 Implement marking verification and record only safe outcomes in cycle history; cover mixed results and code redaction with offline tests.

## 2. Monitoring and operator guide

- [x] 2.1 Show round-two results in the existing dashboard and status JSON; test saved mixed results, legacy history and suppression of code fields without external requests.
- [x] 2.2 Document round-two operation, the meaning of the new monitoring fields and verification limits in the README.

## 3. Integration verification

- [x] 3.1 Run the full pytest suite, Ruff and strict OpenSpec validation with network dependencies mocked.
