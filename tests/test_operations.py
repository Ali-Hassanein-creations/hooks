import json
import logging
from collections.abc import Awaitable, Callable

import httpx
import pytest
from sqlalchemy import select, text

from webhooks import worker
from webhooks.db import Session
from webhooks.models import Delivery, Endpoint

Headers = dict[str, str]
MakeTenant = Callable[[], Awaitable[Headers]]


async def _setup(client: httpx.AsyncClient, make_tenant: MakeTenant, events: int = 1) -> Headers:
    h = await make_tenant()
    body = {"url": "https://example.com/hook", "event_types": ["order.created"]}
    assert (await client.post("/v1/endpoints", json=body, headers=h)).status_code == 201
    for i in range(events):
        ev = {"event_type": "order.created", "payload": {"n": i}}
        r = await client.post("/v1/events", json=ev, headers={**h, "Idempotency-Key": f"e{i}"})
        assert r.status_code == 202
    return h


def _http(status: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status)))


async def _sql(stmt: str) -> None:
    async with Session() as s:
        await s.execute(text(stmt))
        await s.commit()


async def _endpoint() -> Endpoint:
    async with Session() as s:
        ep = await s.scalar(select(Endpoint))
        assert ep is not None
        return ep


# --- circuit breaker -------------------------------------------------------------------


async def test_circuit_opens_after_consecutive_failures_and_closes_on_success(
    client: httpx.AsyncClient, make_tenant: MakeTenant
) -> None:
    await _setup(client, make_tenant, events=worker.CIRCUIT_THRESHOLD)
    async with _http(500) as http:
        assert await worker.run_once(http) == worker.CIRCUIT_THRESHOLD
    ep = await _endpoint()
    assert ep.consecutive_failures == worker.CIRCUIT_THRESHOLD
    assert ep.circuit_open_until is not None

    # Due again, but the endpoint is paused: nothing is claimed and no retry is spent.
    await _sql("UPDATE deliveries SET next_attempt_at = now() - interval '1 second'")
    async with _http(200) as http:
        assert await worker.run_once(http) == 0

        # Cooldown over: the next success closes the circuit.
        await _sql("UPDATE endpoints SET circuit_open_until = now() - interval '1 second'")
        assert await worker.run_once(http) == worker.CIRCUIT_THRESHOLD
    ep = await _endpoint()
    assert (ep.consecutive_failures, ep.circuit_open_until) == (0, None)


async def test_failures_below_the_threshold_keep_the_circuit_closed(
    client: httpx.AsyncClient, make_tenant: MakeTenant
) -> None:
    await _setup(client, make_tenant, events=worker.CIRCUIT_THRESHOLD - 1)
    async with _http(500) as http:
        await worker.run_once(http)
    ep = await _endpoint()
    assert (ep.consecutive_failures, ep.circuit_open_until) == (worker.CIRCUIT_THRESHOLD - 1, None)


async def test_re_enabling_an_endpoint_closes_its_circuit(
    client: httpx.AsyncClient, make_tenant: MakeTenant
) -> None:
    h = await _setup(client, make_tenant, events=worker.CIRCUIT_THRESHOLD)
    async with _http(500) as http:
        await worker.run_once(http)
    ep = await _endpoint()
    r = await client.patch(f"/v1/endpoints/{ep.id}", json={"status": "enabled"}, headers=h)
    assert (r.json()["consecutive_failures"], r.json()["circuit_open_until"]) == (0, None)


# --- deliveries API and replay ---------------------------------------------------------


async def test_list_filter_and_paginate_deliveries(
    client: httpx.AsyncClient, make_tenant: MakeTenant
) -> None:
    h = await _setup(client, make_tenant, events=3)
    other = await make_tenant()

    page = (await client.get("/v1/deliveries?limit=2", headers=h)).json()
    assert len(page["data"]) == 2 and page["next_cursor"]
    rest = await client.get(f"/v1/deliveries?cursor={page['next_cursor']}", headers=h)
    ids = [d["id"] for d in page["data"] + rest.json()["data"]]
    assert len(set(ids)) == 3 and rest.json()["next_cursor"] is None

    r = await client.get("/v1/deliveries?status=succeeded", headers=h)
    assert r.json()["data"] == []
    assert (await client.get("/v1/deliveries", headers=other)).json()["data"] == []
    assert (await client.get(f"/v1/deliveries/{ids[0]}", headers=other)).status_code == 404
    r = await client.post(f"/v1/deliveries/{ids[0]}/replay", headers=other)
    assert r.status_code == 404


async def test_replay_resends_with_a_fresh_retry_budget(
    client: httpx.AsyncClient, make_tenant: MakeTenant
) -> None:
    h = await _setup(client, make_tenant)
    [d] = (await client.get("/v1/deliveries", headers=h)).json()["data"]
    # Still pending: replay would race the worker, so it's refused.
    assert (await client.post(f"/v1/deliveries/{d['id']}/replay", headers=h)).status_code == 409

    # Dead-lettered after using every attempt.
    async with Session() as s:
        stmt = "UPDATE deliveries SET status = 'dead_lettered', attempt_count = :n"
        await s.execute(text(stmt), {"n": worker.MAX_ATTEMPTS})
        await s.commit()
    r = await client.post(f"/v1/deliveries/{d['id']}/replay", headers=h)
    assert r.status_code == 202 and r.json()["status"] == "pending"

    # A failure now is attempt 1 of the new run, so it retries instead of dead-lettering.
    async with _http(500) as http:
        assert await worker.run_once(http) == 1
    detail = (await client.get(f"/v1/deliveries/{d['id']}", headers=h)).json()
    assert (detail["status"], detail["attempt_count"]) == ("pending", worker.MAX_ATTEMPTS + 1)
    assert [a["attempt_number"] for a in detail["attempts"]] == [worker.MAX_ATTEMPTS + 1]
    assert detail["attempts"][0]["response_status"] == 500


async def test_replay_of_a_deleted_endpoints_delivery_is_refused(
    client: httpx.AsyncClient, make_tenant: MakeTenant
) -> None:
    h = await _setup(client, make_tenant)
    [d] = (await client.get("/v1/deliveries", headers=h)).json()["data"]
    assert (await client.delete(f"/v1/endpoints/{d['endpoint_id']}", headers=h)).status_code == 204
    assert (await client.post(f"/v1/deliveries/{d['id']}/replay", headers=h)).status_code == 409
    async with Session() as s:
        assert await s.scalar(select(Delivery.status)) == "dead_lettered"


# --- metrics, request ids, logs, dashboard ---------------------------------------------


async def test_metrics_report_totals(client: httpx.AsyncClient, make_tenant: MakeTenant) -> None:
    await _setup(client, make_tenant, events=2)
    async with _http(200) as http:
        await worker.run_once(http, batch=1)
    body = (await client.get("/metrics")).text
    assert 'webhooks_deliveries{status="succeeded"} 1' in body
    assert 'webhooks_deliveries{status="pending"} 1' in body
    assert 'webhooks_delivery_attempts_total{outcome="success"} 1' in body
    assert "webhooks_endpoints_circuit_open 0" in body


async def test_metrics_token_is_enforced_when_set(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from webhooks import metrics

    monkeypatch.setattr(metrics, "METRICS_TOKEN", "s3cret")
    assert (await client.get("/metrics")).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert (await client.get("/metrics", headers=bad)).status_code == 401
    good = {"Authorization": "Bearer s3cret"}
    assert (await client.get("/metrics", headers=good)).status_code == 200


@pytest.mark.parametrize(
    ("sent", "echoed"), [("abc-123", True), ("bad id\nwith newline", False), ("", False)]
)
async def test_request_id_is_echoed_only_when_well_formed(
    client: httpx.AsyncClient, sent: str, echoed: bool
) -> None:
    rid = (await client.get("/healthz", headers={"X-Request-ID": sent})).headers["X-Request-ID"]
    assert (rid == sent) is echoed and len(rid) > 0


def test_json_log_lines_carry_request_id_and_fields() -> None:
    from webhooks.logs import JsonFormatter, request_id

    record = logging.LogRecord("t", logging.INFO, "", 0, "hello %s", ("x",), None)
    record.delivery_id = "d1"
    token = request_id.set("r1")
    try:
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id.reset(token)
    assert line["msg"] == "hello x"
    assert (line["request_id"], line["delivery_id"], line["level"]) == ("r1", "d1", "INFO")


async def test_dashboard_is_served_with_a_strict_csp(client: httpx.AsyncClient) -> None:
    r = await client.get("/dashboard")
    assert r.status_code == 200 and "<table>" in r.text
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]
    js = (await client.get("/dashboard.js")).text
    assert ".innerHTML" not in js  # everything is rendered with textContent
