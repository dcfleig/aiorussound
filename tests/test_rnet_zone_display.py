"""Tests for keypad background color and the last text shown per zone."""

from __future__ import annotations

import asyncio

import pytest

from aiorussound.rnet import (
    BackgroundColor,
    RNETUpdate,
    RNETUpdateKind,
    RNETZoneInfo,
    RussoundRNETClient,
)
from aiorussound.rnet import protocol as p
from tests import test_rnet
from tests.test_rnet import collect, h, handler_of

client = test_rnet.client  # shared fixture


@pytest.mark.parametrize(
    ("color", "raw"),
    [(BackgroundColor.OFF, 0), ("amber", 1), (BackgroundColor.GREEN, 2)],
)
@pytest.mark.asyncio
async def test_set_background_color_matches_spec(
    client: RussoundRNETClient, color: BackgroundColor | str, raw: int
) -> None:
    """Set background color matches spec."""
    await client.set_background_color(2, 3, color)
    # spec 8.9.2 layout
    assert handler_of(client).sent[0][:-2] == h(
        "F0 01 00 7F 00 00 70 00 05 02 00 02 00 05 00 00 00 01 00 01 00"
    ) + bytes([raw])


@pytest.mark.asyncio
async def test_toggle_background_color_matches_spec(
    client: RussoundRNETClient,
) -> None:
    """Toggle background color matches spec."""
    await client.toggle_background_color(1, 1)
    # spec 8.9.1 with cc = zz = 0, Plus
    assert handler_of(client).sent[0][:-2] == h(
        "F0 00 00 7F 00 00 70 05 05 02 00 00 00 05 00 69 00 00 00 06 00 01"
    )


@pytest.mark.asyncio
async def test_background_color_validates(client: RussoundRNETClient) -> None:
    """Background color validates."""
    with pytest.raises(ValueError):
        await client.set_background_color(1, 1, "blue")


def text_to_zone(controller: int, zone: int, text: str, first: int = 0) -> str:
    """A controller showing text on one zone's keypads (0-based ids)."""
    return p.encode(
        p.DeviceId(controller, zone, p.KEYPAD_ALL_ON_ZONE),
        p.DeviceId(controller, 0, p.KEYPAD_CONTROLLER),
        p.MSG_SET_DATA,
        p.display_text_body(text, first, 0),
    ).hex()


@pytest.mark.asyncio
async def test_zone_text_from_bus(client: RussoundRNETClient) -> None:
    """Zone text from bus."""
    handler = handler_of(client)
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    handler.feed(text_to_zone(1, 2, "Doorbell"))
    handler.feed(text_to_zone(1, 2, "Doorbell"))  # unchanged: one update
    handler.feed(text_to_zone(0, 0, "Left", first=0x01))
    await asyncio.sleep(0.02)
    assert client.zone_text == {(2, 3): "Doorbell", (1, 1): "Left"}
    assert updates == [
        RNETUpdate(RNETUpdateKind.ZONE_TEXT, 2, 3),
        RNETUpdate(RNETUpdateKind.ZONE_TEXT, 1, 1),
    ]
    assert handler.sent == []  # not for us: no ack


@pytest.mark.asyncio
async def test_zone_text_from_our_messages(client: RussoundRNETClient) -> None:
    """Zone text from our messages."""
    client.watch_zones([(1, 1), (1, 2)])
    await client.display_text("Dinner is ready!", 2, 4)
    assert client.zone_text == {(2, 4): "Dinner is re"}  # keypads show 12
    await client.display_text("Hello")
    assert client.zone_text == {(1, 1): "Hello", (1, 2): "Hello", (2, 4): "Hello"}


@pytest.mark.asyncio
async def test_zone_text_from_source_text(client: RussoundRNETClient) -> None:
    """Zone text from source text."""
    on_src2 = RNETZoneInfo.from_data(h("01 01 0A 0A 0A 00 0A 00 00 00 00 00"))
    off_src2 = RNETZoneInfo.from_data(h("00 01 0A 0A 0A 00 0A 00 00 00 00 00"))
    on_src3 = RNETZoneInfo.from_data(h("01 02 0A 0A 0A 00 0A 00 00 00 00 00"))
    client.zones.update({(1, 1): on_src2, (1, 2): off_src2, (2, 1): on_src3})
    await client.display_source_text(2, "Now Playing")
    assert client.zone_text == {(1, 1): "Now Playing"}
