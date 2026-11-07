# app/routes/v2.py
#
# v2.1 routes, mounted under /v2 (docs/CRYPTO.md section 4). Thin: the logic is
# in app/services/v2_flow.py.

import asyncpg
from fastapi import APIRouter, Depends, HTTPException

from app.database import get_db
from app.models import (
    V2ConfirmRequest,
    V2ForgetRequest,
    V2InboxRequest,
    V2JoinRequest,
    V2KeysConfirmRequest,
    V2NotifyRequest,
    V2ResealRequest,
)
from app.services import breakers, stats, v2_flow

router = APIRouter()


@router.post("/slots")
async def join_slot(body: V2JoinRequest, conn: asyncpg.Connection = Depends(get_db)):
    await v2_flow.join_slot(conn, body)
    return {"status": "ok"}


@router.post("/slots/reseal")
async def reseal(body: V2ResealRequest, conn: asyncpg.Connection = Depends(get_db)):
    await v2_flow.reseal_cards(conn, body.cards)
    return {"status": "ok"}


@router.post("/notify")
async def notify(body: V2NotifyRequest, conn: asyncpg.Connection = Depends(get_db)):
    # Reserve a unit before any work, give it back unless the notify was accepted.
    hour = breakers.notifies.try_acquire()
    if hour is None:
        if breakers.notifies.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise HTTPException(status_code=503, detail="busy")
    accepted = False
    try:
        result = await v2_flow.run_notify(conn, body)
        accepted = True
        return result
    finally:
        if not accepted:
            breakers.notifies.release(hour)


@router.post("/inbox")
async def inbox(body: V2InboxRequest, conn: asyncpg.Connection = Depends(get_db)):
    return await v2_flow.fetch_inbox(conn, body)


@router.post("/inbox/confirm")
async def inbox_confirm(body: V2ConfirmRequest, conn: asyncpg.Connection = Depends(get_db)):
    return await v2_flow.confirm_messages(conn, body)


@router.post("/keys/confirm")
async def keys_confirm(body: V2KeysConfirmRequest, conn: asyncpg.Connection = Depends(get_db)):
    await v2_flow.confirm_keys(conn, body.cards)
    return {"status": "ok"}


@router.post("/forget")
async def forget(body: V2ForgetRequest, conn: asyncpg.Connection = Depends(get_db)):
    await v2_flow.forget_cards(conn, body.cards)
    return {"status": "ok"}
