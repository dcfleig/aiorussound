"""Tests for satellite (XM/Sirius) tuner commands and now-playing fields."""

from __future__ import annotations

import asyncio

import pytest

from aiorussound.rnet import RussoundRNETClient, SatelliteInfo
from aiorussound.rnet import protocol as p
from tests import test_rnet
from tests.test_rnet import handler_of

client = test_rnet.client  # shared fixture


def events_sent(client: RussoundRNETClient) -> list[int]:
    return [
        p.parse_event_message(p.decode(raw).body).event_id
        for raw in handler_of(client).sent
    ]


@pytest.mark.parametrize(
    ("call", "events"),
    [
        (("satellite_category_up",), [0x54]),
        (("satellite_category_down",), [0x55]),
        (("satellite_category_channel_up",), [0x58]),
        (("satellite_category_channel_down",), [0x59]),
        (("satellite_select_category", 4), [0x4D, 0x04]),
        (("satellite_select_category", 12), [0x4D, 0x01, 0x02]),
        (("satellite_select_channel", 34), [0x17, 0x03, 0x04]),
        (("satellite_select_channel", 100), [0x17, 0x01, 0x0A, 0x0A]),
    ],
)
@pytest.mark.asyncio
async def test_satellite_commands(
    client: RussoundRNETClient, call: tuple[object, ...], events: list[int]
) -> None:
    """Satellite commands."""
    name, *args = call
    await getattr(client, str(name))(1, *args, source=3)
    assert events_sent(client) == events
    frame = p.decode(handler_of(client).sent[0])
    assert frame.target == p.DeviceId(0, p.ZONE_PERIPHERAL, 2)


@pytest.mark.parametrize(
    ("call", "value"),
    [
        ("satellite_select_category", 0),
        ("satellite_select_category", 1000),
        ("satellite_select_channel", -1),
        ("satellite_select_channel", 1000),
    ],
)
@pytest.mark.asyncio
async def test_satellite_commands_validate(
    client: RussoundRNETClient, call: str, value: int
) -> None:
    """Satellite commands validate."""
    with pytest.raises(ValueError):
        await getattr(client, call)(1, value, source=3)
    assert handler_of(client).sent == []


def field(source: int, field_id: int, text: str) -> str:
    """A satellite tuner on controller 1 broadcasting one display field."""
    data = bytes([p.DISPLAY_MULTI_FIELD | (source - 1), field_id, 0])
    data += text.encode() + b"\x00"
    body = [0x02, 0x01, 0x01, 0x02, 0x01, 0x01, 0, 0, 1, 0, len(data), 0, *data]
    return p.encode(
        p.DeviceId(0x7D, 0, p.KEYPAD_SOURCE_BROADCAST),  # as captured
        p.DeviceId(0, p.ZONE_PERIPHERAL, source - 1),
        p.MSG_SET_DATA,
        body,
    ).hex()


@pytest.mark.asyncio
async def test_satellite_fields(client: RussoundRNETClient) -> None:
    """Satellite fields."""
    handler = handler_of(client)
    handler.feed(  # captured: satellite tuner multi-field channel
        "F0 7D 00 79 00 7D 02 00 02 01 01 02 01 01 00 00 01 00 0E 00 22 07 1C "
        "33 34 3A 4C 69 74 68 69 75 6D 00 60 F7"
    )
    handler.feed(field(3, 0x01, "Smells Like Teen Spirit"))
    handler.feed(field(3, 0x02, "Nirvana"))
    handler.feed(field(3, 0x03, "Rock"))
    await asyncio.sleep(0.02)
    assert client.satellite == {
        (1, 3): SatelliteInfo(
            "34", "Lithium", "Smells Like Teen Spirit", "Nirvana", "Rock"
        )
    }


@pytest.mark.asyncio
async def test_satellite_channel_number_fields(client: RussoundRNETClient) -> None:
    """Satellite channel number fields."""
    handler = handler_of(client)
    handler.feed(field(2, 0x06, "XM034"))
    await asyncio.sleep(0.02)
    assert client.satellite[(1, 2)].channel_number == "34"
    handler.feed(field(2, 0x06, "XM1--"))  # digits still being entered
    handler.feed(field(2, 0x07, "Lithium"))  # name only
    handler.feed(field(2, 0x0E, "Title"))
    handler.feed(field(2, 0x0D, "Artist"))
    await asyncio.sleep(0.02)
    assert client.satellite[(1, 2)] == SatelliteInfo(
        "34", "Lithium", "Title", "Artist", ""
    )
