# Push token format is checked at the HTTP boundary and again before any send.
# A bad token must give a fixed 422 message, never be echoed or logged, never
# be stored, and a bad token already stored must never reach APNs/FCM.

import asyncio
import logging

import pytest

from app.config import settings
from app.services import push

HEX_MARKER = "deadbeef" * 8  # 64 hex chars, valid iOS token on its own

# (platform, token, marker that must appear nowhere in the response or the logs)
BAD_SUBSCRIBE_TOKENS = [
    pytest.param("ios", "deadbeef" * 12_000, "deadbeef", id="ios-huge"),
    pytest.param("ios", "../3/device/x?y=1", "device/x", id="ios-path-injection"),
    pytest.param("ios", HEX_MARKER + "\n", "deadbeef", id="ios-trailing-newline"),
    pytest.param("ios", "MARKERxyz:APA91b" + "a" * 40, "MARKERxyz", id="ios-fcm-shaped"),
    pytest.param("android", "MARKERxyz" + "a" * 30 + "/" + "b" * 10, "MARKERxyz", id="android-slash"),
]


