"""Prometheus metrics, read from Postgres at scrape time.

The database is the source of truth for every API and worker replica, so there is no
per-process state to aggregate and no client library to add. Totals across all tenants
only; no tenant ids or URLs. Set METRICS_TOKEN to require `Authorization: Bearer <token>`.
"""

import hmac
import os

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from webhooks.db import Session

router = APIRouter(tags=["operations"])

METRICS_TOKEN = os.environ.get("METRICS_TOKEN", "")

# ponytail: counts scan deliveries and delivery_attempts on every scrape; fine for a demo's
# volume, switch to counters kept by the worker (or a retention job) once tables get big
_QUERIES = {
    "deliveries": "SELECT status, count(*) FROM deliveries GROUP BY status",
    "attempts": """SELECT count(*) FILTER (WHERE response_status BETWEEN 200 AND 299),
                          count(*) FILTER (WHERE response_status IS NULL
                                              OR response_status NOT BETWEEN 200 AND 299)
                   FROM delivery_attempts""",
    # Oldest delivery a worker could send right now but hasn't: the backlog's age.
    "lag": """SELECT coalesce(extract(epoch FROM now() - min(d.next_attempt_at)), 0)
              FROM deliveries d JOIN endpoints e ON e.id = d.endpoint_id
              WHERE d.status = 'pending' AND d.next_attempt_at <= now()
                AND e.status = 'enabled' AND e.deleted_at IS NULL
                AND (e.circuit_open_until IS NULL OR e.circuit_open_until <= now())""",
    "open": """SELECT count(*) FROM endpoints
               WHERE deleted_at IS NULL AND circuit_open_until > now()""",
}


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(authorization: str = Header("")) -> str:
    if METRICS_TOKEN and not hmac.compare_digest(
        authorization.encode(), f"Bearer {METRICS_TOKEN}".encode()
    ):
        raise HTTPException(401, "invalid metrics token")
    async with Session() as s:
        rows = (await s.execute(text(_QUERIES["deliveries"]))).all()
        statuses: dict[str, int] = {st: n for st, n in rows}
        ok, failed = (await s.execute(text(_QUERIES["attempts"]))).one()
        lag = await s.scalar(text(_QUERIES["lag"]))
        open_circuits = await s.scalar(text(_QUERIES["open"]))
    lines = [
        "# HELP webhooks_deliveries Deliveries by current status.",
        "# TYPE webhooks_deliveries gauge",
        *(
            f'webhooks_deliveries{{status="{st}"}} {statuses.get(st, 0)}'
            for st in ("pending", "succeeded", "dead_lettered")
        ),
        "# HELP webhooks_delivery_attempts_total HTTP attempts made, by outcome.",
        "# TYPE webhooks_delivery_attempts_total counter",
        f'webhooks_delivery_attempts_total{{outcome="success"}} {ok}',
        f'webhooks_delivery_attempts_total{{outcome="failure"}} {failed}',
        "# HELP webhooks_queue_lag_seconds Age of the oldest due delivery not yet sent.",
        "# TYPE webhooks_queue_lag_seconds gauge",
        f"webhooks_queue_lag_seconds {float(lag or 0):.3f}",
        "# HELP webhooks_endpoints_circuit_open Endpoints paused by the circuit breaker.",
        "# TYPE webhooks_endpoints_circuit_open gauge",
        f"webhooks_endpoints_circuit_open {open_circuits}",
    ]
    return "\n".join(lines) + "\n"
