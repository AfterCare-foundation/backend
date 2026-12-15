# Request bodies are capped at 128 KB (app/body_limit.py).
#
# Every 413 test also proves the route did not run: the /subscribe bodies are
# valid apart from a padding field that pydantic would ignore, so without the
# cap they would be stored.

import asyncio
import json
import logging

from app.body_limit import MAX_REQUEST_BODY, LimitRequestBody
from app.main import CatchUnexpectedErrors, app

TOO_LARGE = {"detail": "body_too_large"}




def test_cap_is_inside_the_error_catcher():
    # The last middleware added is outermost, so CatchUnexpectedErrors must come
    # before LimitRequestBody in the list.
    classes = [m.cls for m in app.user_middleware]
    assert classes.index(CatchUnexpectedErrors) < classes.index(LimitRequestBody)




# Direct ASGI tests: what httpx cannot send (a lying Content-Length, a
# disconnect in the middle of a body).


def run_middleware(scope, messages):
    """Drive LimitRequestBody with fake receive messages; return what the app and send saw."""
    seen = {"app_called": False, "app_messages": [], "sent": []}
    queue = list(messages)

    async def receive():
        if queue:
            return queue.pop(0)
        return {"type": "http.disconnect"}

    async def send(message):
        seen["sent"].append(message)

    async def fake_app(scope, receive, send):
        seen["app_called"] = True
        seen["app_messages"].append(await receive())
        seen["app_messages"].append(await receive())

    asyncio.run(LimitRequestBody(fake_app)(scope, receive, send))
    seen["remaining"] = queue
    return seen


def test_lying_short_content_length_is_caught_by_counting():
    third = (MAX_REQUEST_BODY + 100) // 3 + 1
    messages = [
        {"type": "http.request", "body": b"x" * third, "more_body": True},
        {"type": "http.request", "body": b"x" * third, "more_body": True},
        {"type": "http.request", "body": b"x" * third, "more_body": False},
    ]
    seen = run_middleware(http_scope(b"10"), messages)
    assert not seen["app_called"]
    assert seen["sent"][0]["type"] == "http.response.start"
    assert seen["sent"][0]["status"] == 413
    assert json.loads(seen["sent"][1]["body"]) == TOO_LARGE


def test_oversized_body_stops_reading():
    big = b"x" * (MAX_REQUEST_BODY + 1)
    messages = [
        {"type": "http.request", "body": big, "more_body": True},
        {"type": "http.request", "body": b"never read", "more_body": False},
    ]
    seen = run_middleware(http_scope(), messages)
    assert seen["sent"][0]["status"] == 413
    assert len(seen["remaining"]) == 1


def test_disconnect_mid_body_sends_nothing():
    messages = [
        {"type": "http.request", "body": b"abc", "more_body": True},
        {"type": "http.disconnect"},
    ]
    seen = run_middleware(http_scope(b"100"), messages)
    assert seen["sent"] == []
    assert not seen["app_called"]


def test_unparsable_content_length_is_unknown_and_body_is_replayed():
    messages = [
        {"type": "http.request", "body": b"hel", "more_body": True},
        {"type": "http.request", "body": b"lo", "more_body": False},
    ]
    seen = run_middleware(http_scope(b"abc"), messages)
    assert seen["app_called"]
    assert seen["sent"] == []
    assert seen["app_messages"][0] == {
        "type": "http.request", "body": b"hello", "more_body": False,
    }
    # After the body, the app still sees what the server sends next.
    assert seen["app_messages"][1] == {"type": "http.disconnect"}


def test_negative_content_length_is_unknown():
    messages = [{"type": "http.request", "body": b"ok", "more_body": False}]
    seen = run_middleware(http_scope(b"-5"), messages)
    assert seen["app_called"]
    assert seen["app_messages"][0]["body"] == b"ok"


def test_non_http_scope_passes_through_untouched():
    calls = []

    async def fake_app(scope, receive, send):
        calls.append((scope, receive, send))

    async def receive():
        raise AssertionError("must not be read")

    async def send(message):
        raise AssertionError("must not send")

    scope = {"type": "lifespan"}
    asyncio.run(LimitRequestBody(fake_app)(scope, receive, send))
    assert calls == [(scope, receive, send)]


def http_scope(content_length=None):
    headers = []
    if content_length is not None:
        headers.append((b"content-length", content_length))
    return {"type": "http", "method": "POST", "path": "/v3/inboxes", "headers": headers}
