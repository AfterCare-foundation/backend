# Error paths must not put values into logs or responses (CLAUDE.md, privacy
# invariant 3). Markers stand in for secrets such as a credential hash.

import asyncio
import logging
import traceback
import types
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import cron
from app.database import get_db
from app.main import app

SECRET = "SECRET-MARKER-aaa111"
CAUSE_SECRET = "CAUSE-MARKER-bbb222"
QUERY_SECRET = "QUERY-MARKER-ccc333"
ALL_MARKERS = (SECRET, CAUSE_SECRET, QUERY_SECRET)


class FakeDbError(Exception):
    pass


def _record_text(record: logging.LogRecord) -> str:
    parts = [record.getMessage(), record.exc_text or ""]
    if record.exc_info:
        parts.append("".join(traceback.format_exception(*record.exc_info)))
    parts.append(str(record.__dict__.get("stack_info") or ""))
    return "\n".join(parts)


def assert_no_marker_logged(caplog, markers=ALL_MARKERS):
    for record in caplog.records:
        text = _record_text(record)
        for marker in markers:
            assert marker not in text, f"{marker} leaked via logger {record.name}"


@pytest.fixture
def boom_route():
    """A route that always fails with a secret in the message and in its cause."""
    state = {"raised": 0}

    async def boom(item: str):
        state["raised"] += 1
        try:
            raise ValueError(CAUSE_SECRET)
        except ValueError as cause:
            raise FakeDbError(f"duplicate key Key (credential_hash)=({SECRET})") from cause

    app.add_api_route("/boom/{item}", boom, methods=["GET", "POST"])
    route = app.router.routes[-1]
    yield state
    app.router.routes.remove(route)


@pytest.fixture
def plain_client():
    # raise_server_exceptions=True is the default: if the exception escaped
    # the app (where uvicorn would log it), the request would raise here.
    # These tests fail before any query runs, so they need no database.
    async def no_connection():
        yield None

    app.dependency_overrides[get_db] = no_connection
    yield TestClient(app, raise_server_exceptions=True)
    app.dependency_overrides.pop(get_db, None)


def test_unexpected_errors_are_caught_and_logged_without_values(boom_route, plain_client, caplog):
    caplog.set_level(logging.DEBUG)

    response = plain_client.post("/boom/abc")  # would raise here if it escaped the app

    assert boom_route["raised"] == 1
    assert response.status_code == 500
    assert response.json() == {"detail": "internal_error"}
    for marker in (SECRET, CAUSE_SECRET):
        assert marker not in response.text
    assert_no_marker_logged(caplog)

    app_lines = [r for r in caplog.records if "Unhandled" in r.getMessage()]
    assert len(app_lines) == 1
    line = app_lines[0]
    assert line.getMessage() == "Unhandled FakeDbError on POST /boom/{item}"
    assert line.exc_info is None and line.exc_text is None
    # Nothing else logged the failure: no uvicorn traceback, no other error line.
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == [line]
    assert not [r for r in caplog.records if r.name.startswith("uvicorn")]


def test_query_string_is_not_logged_on_failure(boom_route, plain_client, caplog):
    caplog.set_level(logging.DEBUG)

    response = plain_client.get(f"/boom/abc?token={QUERY_SECRET}")

    assert response.status_code == 500
    assert QUERY_SECRET not in response.text
    assert_no_marker_logged(caplog)
    assert any(r.getMessage() == "Unhandled FakeDbError on GET /boom/{item}" for r in caplog.records)


def test_unmatched_route_still_404s(plain_client, caplog):
    caplog.set_level(logging.DEBUG)
    response = plain_client.get("/nope")
    assert response.status_code == 404
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# ---- 422 ----

ALMOST_CREDENTIAL = "a" * 63 + "G"  # 64 chars, one not hex


def _post_raw(client, path, content):
    return client.post(path, content=content, headers={"content-type": "application/json"})


def _assert_clean_422(response, forbidden):
    assert response.status_code == 422
    payload = response.json()
    assert list(payload) == ["detail"]
    assert payload["detail"], "expected at least one error"
    for err in payload["detail"]:
        assert set(err) == {"loc", "type", "msg"}
    for value in forbidden:
        assert value not in response.text


# ---- cron ----


class StopLoop(BaseException):
    pass




# ---- v3 validation: fixed messages, no echo ----


def test_trailing_newline_is_refused_on_v3_hex_fields(plain_client):
    from tests.conftest import device

    for field in ("device_id", "device_credential"):
        value = device("x")[field] + "\n"
        r = plain_client.post("/v3/devices", json={**device("x"), field: value})
        _assert_clean_422(r, [value.strip()])


def test_v3_validation_errors_do_not_echo_the_input(plain_client, caplog):
    marker = "MARKERxyz"
    bodies = [
        ("/v3/devices", {"device_id": marker, "device_credential": marker, "push_token": marker, "platform": marker}),
        ("/v3/inboxes", {"inbox_id": marker, "inbox_secret": marker}),
        ("/v3/cards", {"route_id": marker, "pickup_secret": marker, "box": marker}),
        ("/v3/notify", {"campaign_id": marker, "deliveries": [{"device_id": marker, "inbox_id": marker, "payload": marker}]}),
        ("/v3/inbox/confirm", {"inboxes": [], "ids": [marker]}),
        ("/v3/cards/withdraw", {"route_id": marker, "pickup_secret": marker}),
    ]
    with caplog.at_level(logging.DEBUG):
        for path, body in bodies:
            _assert_clean_422(plain_client.post(path, json=body), [marker])
    assert marker not in caplog.text


def test_v3_list_lengths_are_enforced(plain_client):
    from tests.conftest import inbox_of

    one = inbox_of("a")
    many = [inbox_of(f"i{n}") for n in range(101)]
    assert plain_client.post("/v3/inbox", json={"inboxes": many}).status_code == 422
    assert plain_client.post("/v3/inbox/confirm", json={"inboxes": [one], "ids": ["6f9619ff-8b86-d011-b42d-00c04fc964ff"] * 201}).status_code == 422
    assert plain_client.request("DELETE", "/v3/devices", json={
        "device_id": "a" * 64, "device_credential": "b" * 64, "inboxes": many,
    }).status_code == 422
    assert plain_client.request("DELETE", "/v3/inboxes", json={"inboxes": many}).status_code == 422


def test_cleanup_failures_log_job_and_type_only(client, monkeypatch, caplog):
    async def boom():
        raise RuntimeError("SECRET-MARKER-9137")

    with caplog.at_level(logging.DEBUG):
        client.portal.call(cron.run_job_once, "cleanup_expired_subscriptions", boom)
    assert "RuntimeError" in caplog.text
    assert "SECRET-MARKER-9137" not in caplog.text
