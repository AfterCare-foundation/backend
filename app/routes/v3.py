# app/routes/v3.py
#
# v3 routes, mounted under /v3 (docs/CRYPTO.md section 5). Thin: the logic is in
# app/services/v3_flow.py and app/services/devices.py.

import asyncpg
from fastapi import APIRouter, BackgroundTasks, Depends

import app.database as database
from app.database import get_db
from app.models import (
    V3CardAlertRequest,
    V3CardProof,
    V3CreateInboxRequest,
    V3DeleteDeviceRequest,
    V3DeleteInboxesRequest,
    V3DeviceRequest,
    V3InboxConfirmRequest,
    V3InboxRequest,
    V3JoinCardRequest,
    V3NotifyRequest,
)
from app.services import devices, v3_flow

router = APIRouter()


@router.post("/devices")
async def register_device(body: V3DeviceRequest, conn: asyncpg.Connection = Depends(get_db)):
    await devices.register_device(conn, body)
    return {"status": "ok"}


@router.delete("/devices")
async def delete_device(body: V3DeleteDeviceRequest, conn: asyncpg.Connection = Depends(get_db)):
    await devices.delete_device(conn, body)
    return {"status": "ok"}


@router.post("/inboxes")
async def create_inbox(body: V3CreateInboxRequest, conn: asyncpg.Connection = Depends(get_db)):
    await v3_flow.create_inbox(conn, body)
    return {"status": "ok"}


@router.delete("/inboxes")
async def delete_inboxes(body: V3DeleteInboxesRequest, conn: asyncpg.Connection = Depends(get_db)):
    return {"status": "ok", "deleted": await devices.delete_inboxes(conn, body)}


@router.post("/cards")
async def join_card(body: V3JoinCardRequest, conn: asyncpg.Connection = Depends(get_db)):
    return await v3_flow.join_card(conn, body)


@router.post("/cards/pickup")
async def pickup_card(body: V3CardProof, conn: asyncpg.Connection = Depends(get_db)):
    return await v3_flow.pickup_card(conn, body)


@router.post("/cards/confirm")
async def confirm_card(body: V3CardProof, conn: asyncpg.Connection = Depends(get_db)):
    await v3_flow.confirm_card(conn, body)
    return {"status": "ok"}


@router.post("/cards/withdraw")
async def withdraw_card(body: V3CardProof, conn: asyncpg.Connection = Depends(get_db)):
    await v3_flow.withdraw_card(conn, body)
    return {"status": "ok"}


@router.post("/cards/alert")
async def leave_alert(body: V3CardAlertRequest, conn: asyncpg.Connection = Depends(get_db)):
    return await v3_flow.leave_alert(conn, body)


@router.post("/notify")
async def notify(body: V3NotifyRequest, background: BackgroundTasks):
    # Its own connection, given back before the response. The wake-up task below needs one
    # from the same pool; a connection from Depends(get_db) is held until that task ends,
    # so enough notifies at once held every connection while their wake-ups waited: a hang.
    async with database.pool.acquire() as conn:
        device_hashes = await v3_flow.run_notify(conn, body)
    if device_hashes:
        # After the response: a push and no push take the same time (invariant 4).
        background.add_task(v3_flow.wake_devices, device_hashes)
    return {"status": "ok"}


@router.post("/inbox")
async def inbox(body: V3InboxRequest, conn: asyncpg.Connection = Depends(get_db)):
    return await v3_flow.fetch_inbox(conn, body)


@router.post("/inbox/confirm")
async def inbox_confirm(body: V3InboxConfirmRequest, conn: asyncpg.Connection = Depends(get_db)):
    return await v3_flow.confirm_messages(conn, body)
