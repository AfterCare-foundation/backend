"""Wake-up pushes run in parallel, with a time limit, and results reach the right device."""

import asyncio
import logging
import time
from uuid import uuid4

import pytest

from app import cron
from app.services import push
from app.services.push import PUSH_DEAD_TOKEN, PUSH_FAILED, PUSH_OK, wake_all
from tests.conftest import push_token_for

MARKER = "SECRET-MARKER-9137"


async def _ok(_token):
    return PUSH_OK


async def _fail(_token):
    return PUSH_FAILED










def test_pushes_waiting_for_a_slot_are_not_timed_out(monkeypatch):
    monkeypatch.setattr(push, "WAKE_TIMEOUT_SECONDS", 0.3)

    async def send(token, platform, lang="en"):
        await asyncio.sleep(0.2)
        return PUSH_OK

    targets = [(f"t{i}", "ios", "en") for i in range(15)]  # more than the 10 slots
    assert asyncio.run(wake_all(targets, send=send)) == [PUSH_OK] * 15
