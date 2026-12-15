# Language of the generic push: 'en' (default) or 'de', anything else is English.

import asyncio
import logging

import httpx

from app.config import settings
from app.services import push
from tests.conftest import push_token_for

DE = "Du hast eine neue Nachricht. Öffne die App, um sie zu lesen."
EN = "You have a new message. Open the app to read it."


def test_text_and_title_per_language():
    assert push.PUSH_TITLE == "AfterCare"
    assert push.alert_body("en") == EN
    assert push.alert_body("de") == DE
    assert push.alert_body("fr") == EN


def test_apns_payload_has_title_and_the_right_text(monkeypatch, caplog):
    monkeypatch.setattr(push, "_make_apns_jwt", lambda: "jwt")
    monkeypatch.setattr(settings, "push_stub_mode", False)
    seen = []

    class Fake:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def aclose(self): pass
        async def post(self, url, **kw):
            seen.append(kw["json"])
            return httpx.Response(200)

    monkeypatch.setattr(push.httpx, "AsyncClient", Fake)
    with caplog.at_level(logging.DEBUG):  # nothing here may log the language
        asyncio.run(push.send_push(push_token_for("x"), "ios", lang="de"))
        asyncio.run(push.send_push(push_token_for("x"), "ios", lang="xx"))

    assert seen[0]["aps"]["alert"] == {"title": "AfterCare", "body": DE}
    assert seen[1]["aps"]["alert"] == {"title": "AfterCare", "body": EN}
