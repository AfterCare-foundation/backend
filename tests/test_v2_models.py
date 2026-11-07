"""v2 request models: strict input, fixed error text, no echo of the bad value."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models import (
    V2ConfirmRequest,
    V2Delivery,
    V2ForgetRequest,
    V2InboxRequest,
    V2JoinRequest,
    V2NotifyRequest,
    V2ResealRequest,
    V2SealedCard,
)
from tests.test_sealing import SEALED_PUSH

HEX = "ab" * 32
HEX2 = "cd" * 32
BAD_HEX = [HEX.upper(), HEX[:63], HEX + "\n", None, 5, "zz" * 32]


def card(route=HEX, **extra):
    return {"route_id": route, "slot_secret": HEX2, **extra}


def refused(model, body, forbidden=()):
    with pytest.raises(ValidationError) as info:
        model(**body)
    text = str(info.value)
    for value in forbidden:
        assert value not in text
    return text


@pytest.mark.parametrize("bad", BAD_HEX)
@pytest.mark.parametrize("field", ["route_id", "slot_secret"])
def test_card_hex_fields_refuse_bad_values(field, bad):
    body = {**card(), "sealed_push": SEALED_PUSH, "key_box": SEALED_PUSH, field: bad}
    refused(V2JoinRequest, body, [bad] if isinstance(bad, str) and bad.strip() else [])


@pytest.mark.parametrize("bad", BAD_HEX)
def test_seal_key_refuses_bad_values(bad):
    refused(V2Delivery, {**card(), "seal_key": bad, "payload": SEALED_PUSH})


@pytest.mark.parametrize("bad", [SEALED_PUSH[:379], SEALED_PUSH + "A", "!" + SEALED_PUSH[1:], None, 5])
def test_blob_fields_refuse_bad_values(bad):
    refused(V2SealedCard, {**card(), "sealed_push": bad}, [SEALED_PUSH[:40]])
    refused(V2Delivery, {**card(), "seal_key": HEX, "payload": bad}, [SEALED_PUSH[:40]])


def test_good_bodies_pass():
    V2JoinRequest(**card(), sealed_push=SEALED_PUSH, key_box=SEALED_PUSH)
    V2NotifyRequest(campaign_id=str(uuid4()), deliveries=[{**card(), "seal_key": HEX, "payload": SEALED_PUSH}])


def test_duplicate_route_ids_refused_in_every_card_list():
    sealed = {**card(), "sealed_push": SEALED_PUSH}
    delivery = {**card(), "seal_key": HEX, "payload": SEALED_PUSH}
    assert "unique" in refused(V2ResealRequest, {"cards": [sealed, sealed]})
    assert "unique" in refused(V2NotifyRequest, {"campaign_id": str(uuid4()), "deliveries": [delivery, delivery]})
    assert "unique" in refused(V2InboxRequest, {"cards": [card(), card()]})
    assert "unique" in refused(V2ConfirmRequest, {"cards": [card(), card()], "ids": [str(uuid4())]})
    assert "unique" in refused(V2ForgetRequest, {"cards": [card(), card()]})


def test_list_sizes():
    cards = lambda n: [card(f"{i:064x}") for i in range(n)]  # noqa: E731
    refused(V2ForgetRequest, {"cards": []})
    refused(V2ForgetRequest, {"cards": cards(101)})
    V2ForgetRequest(cards=cards(100))
    refused(V2ConfirmRequest, {"cards": cards(1), "ids": []})
    refused(V2ConfirmRequest, {"cards": cards(1), "ids": [str(uuid4()) for _ in range(201)]})
    V2ConfirmRequest(cards=cards(1), ids=[str(uuid4()) for _ in range(200)])
    refused(V2NotifyRequest, {"campaign_id": str(uuid4()), "deliveries": []})


def test_extra_fields_refused():
    # pydantic's own text quotes the input; the HTTP handler (_clean_error) strips it.
    for model, body in (
        (V2JoinRequest, {**card(), "sealed_push": SEALED_PUSH, "key_box": SEALED_PUSH, "extra": "x"}),
        (V2ForgetRequest, {"cards": [card(extra="x")]}),
    ):
        with pytest.raises(ValidationError) as info:
            model(**body)
        assert {e["type"] for e in info.value.errors()} == {"extra_forbidden"}


def test_booleans_are_strict():
    for bad in ("yes", 1, "true"):
        refused(V2JoinRequest, {**card(), "sealed_push": SEALED_PUSH, "key_box": SEALED_PUSH, "new_install": bad})
        refused(V2InboxRequest, {"cards": [card()], "first_open_today": bad})
    assert V2JoinRequest(**card(), sealed_push=SEALED_PUSH, key_box=SEALED_PUSH).new_install is False


def test_reseal_key_box_null_counts_as_absent():
    base = {**card(), "sealed_push": SEALED_PUSH}
    for extra in ({}, {"key_box": None}):
        request = V2ResealRequest(cards=[{**base, **extra}])
        assert request.cards[0].key_box is None
    assert V2ResealRequest(cards=[{**base, "key_box": SEALED_PUSH}]).cards[0].key_box == SEALED_PUSH


@pytest.mark.parametrize("bad", [SEALED_PUSH[:379], SEALED_PUSH + "A", "!" + SEALED_PUSH[1:], 5])
def test_key_box_refuses_bad_values_with_fixed_text(bad):
    base = {**card(), "sealed_push": SEALED_PUSH}
    text = refused(V2ResealRequest, {"cards": [{**base, "key_box": bad}]}, [SEALED_PUSH[:40]])
    if isinstance(bad, str):
        assert "key_box must be 380 Base64 characters" in text
    else:
        assert "valid string" in text and "key_box must be 380" not in text
    refused(V2JoinRequest, {**base, "key_box": bad}, [SEALED_PUSH[:40]])


def test_join_requires_a_key_box():
    refused(V2JoinRequest, {**card(), "sealed_push": SEALED_PUSH})
