import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, tuple_, update

from webhooks.auth import DbSession, TenantId
from webhooks.endpoints import decode_cursor, encode_cursor
from webhooks.models import Delivery, DeliveryAttempt, Endpoint

router = APIRouter(prefix="/v1/deliveries", tags=["deliveries"])

Status = Literal["pending", "succeeded", "dead_lettered"]


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    event_id: uuid.UUID
    endpoint_id: uuid.UUID
    status: str
    attempt_count: int
    next_attempt_at: datetime
    created_at: datetime


class AttemptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    attempt_number: int
    response_status: int | None
    response_body: str | None
    duration_ms: int
    error: str | None
    attempted_at: datetime


class DeliveryDetail(DeliveryOut):
    attempts: list[AttemptOut]


class DeliveryPage(BaseModel):
    data: list[DeliveryOut]
    next_cursor: str | None


@router.get("")
async def list_deliveries(
    tenant: TenantId,
    session: DbSession,
    status: Status | None = None,
    endpoint_id: uuid.UUID | None = None,
    event_id: uuid.UUID | None = None,
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = None,
) -> DeliveryPage:
    """Newest first, so the log reads like a log."""
    q = select(Delivery).where(Delivery.tenant_id == tenant)
    if status:
        q = q.where(Delivery.status == status)
    if endpoint_id:
        q = q.where(Delivery.endpoint_id == endpoint_id)
    if event_id:
        q = q.where(Delivery.event_id == event_id)
    if cursor:
        q = q.where(tuple_(Delivery.created_at, Delivery.id) < decode_cursor(cursor))
    order = (Delivery.created_at.desc(), Delivery.id.desc())
    rows = list(await session.scalars(q.order_by(*order).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    return DeliveryPage(
        data=[DeliveryOut.model_validate(r) for r in rows],
        next_cursor=encode_cursor(rows[-1]) if more else None,
    )


@router.get("/{id}")
async def get_delivery(id: uuid.UUID, tenant: TenantId, session: DbSession) -> DeliveryDetail:
    d = await session.scalar(
        select(Delivery).where(Delivery.id == id, Delivery.tenant_id == tenant)
    )
    if d is None:
        raise HTTPException(404, "delivery not found")
    attempts = await session.scalars(
        select(DeliveryAttempt)
        .where(DeliveryAttempt.delivery_id == id, DeliveryAttempt.tenant_id == tenant)
        .order_by(DeliveryAttempt.attempt_number)
    )
    return DeliveryDetail(
        **DeliveryOut.model_validate(d).model_dump(),
        attempts=[AttemptOut.model_validate(a) for a in attempts],
    )


@router.post("/{id}/replay", status_code=202)
async def replay_delivery(id: uuid.UUID, tenant: TenantId, session: DbSession) -> DeliveryOut:
    """Send a finished delivery again, with a fresh retry budget. It keeps its id, so
    X-Webhook-Id is unchanged and a receiver that already processed it can dedupe."""
    # One conditional UPDATE: two concurrent replays can't both succeed, and a pending
    # delivery (possibly mid-attempt) is never touched.
    d = await session.scalar(
        update(Delivery)
        .where(
            Delivery.id == id,
            Delivery.tenant_id == tenant,
            Delivery.status != "pending",
            Delivery.endpoint_id.in_(select(Endpoint.id).where(Endpoint.deleted_at.is_(None))),
        )
        .values(status="pending", next_attempt_at=func.now(), attempt_offset=Delivery.attempt_count)
        .returning(Delivery)
    )
    if d is None:
        exists = await session.scalar(
            select(Delivery.status).where(Delivery.id == id, Delivery.tenant_id == tenant)
        )
        if exists is None:
            raise HTTPException(404, "delivery not found")
        raise HTTPException(409, "delivery is still pending or its endpoint was deleted")
    out = DeliveryOut.model_validate(d)
    await session.commit()
    return out
