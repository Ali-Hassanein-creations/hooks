# Spec: operations (and dashboard)

**Status: done (2026-12-08).** Code: `worker.py` (circuit breaker), `deliveries.py`, `metrics.py`, `logs.py`, `main.py`, `static/`. Tests: `tests/test_operations.py`.

## Objective
Make the running system observable and operable: stop a dead receiver from burning retry budgets, let tenants inspect and replay deliveries, and give operators metrics and structured logs.

**Out of scope:** the public deploy itself (needs a hosting account; README → Deploying covers it), a load test, alerting rules.

## Decisions
1. **Circuit breaker per endpoint, state in Postgres.** `consecutive_failures` and `circuit_open_until` on `endpoints`, updated atomically in the record transaction. 5 failures in a row open it for 5 minutes; a success resets it; another failure while open extends it. The claim query skips open circuits, so paused deliveries keep their attempts. `PATCH status=enabled` closes it.
2. **Replay reuses the delivery row.** Allowed from `succeeded` and `dead_lettered` only (409 while `pending` or after the endpoint is deleted). It keeps the delivery id, so `X-Webhook-Id` is stable. `attempt_offset` gives a fresh budget of 7 while attempt numbers stay unique.
3. **Metrics come from Postgres at scrape time**, in the Prometheus text format with no client library. Totals only, no tenant labels. Optional `METRICS_TOKEN`.
4. **JSON logs via the standard library.** A context variable carries the request id; a client's `X-Request-ID` is reused only if it matches `[A-Za-z0-9._-]{1,64}`.
5. **Dashboard is static HTML + JS over the public API.** The key lives in `sessionStorage`; rendering uses `textContent` only; CSP `default-src 'self'`.

## Success criteria
- [x] 5 failures open the circuit; nothing is claimed while open; a success closes it (fails if the claim ignores the circuit)
- [x] 4 failures leave it closed; re-enabling closes it
- [x] `/v1/deliveries` filters, paginates newest-first, and is tenant-isolated (404 cross-tenant)
- [x] replay: 409 while pending, 409 after delete, 202 otherwise; a failure after replay retries instead of dead-lettering (fails without `attempt_offset`)
- [x] `/metrics` reports correct totals and enforces the token when set
- [x] request ids echoed only when well-formed; log lines are JSON with the request id and extra fields
- [x] the dashboard is served with a CSP and never uses `innerHTML`
- [x] Manual, in Docker: migration 0006 downgrades and upgrades; a replay succeeds; a failing receiver opens the circuit and `webhooks_endpoints_circuit_open` shows 1; re-enabling drains the queue; the dashboard shows it all
