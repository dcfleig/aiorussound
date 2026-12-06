"""Tests for tuner scan, power, stereo/mono and local/distant helpers."""

from __future__ import annotations

import asyncio

import pytest

from aiorussound.rnet import RNETZoneInfo, RussoundRNETClient
from aiorussound.rnet import protocol as p
from tests import test_rnet
from tests.test_rnet import h, handler_of

client = test_rnet.client  # shared fixture


@pytest.mark.parametrize(
    ("call", "event"),
    [
        (("tuner_scan",), 0x46),
        (("tuner_toggle_band",), 0x1A),
        (("tuner_set_power", True), 0x3A),
        (("tuner_set_power", False), 0x3B),
        (("tuner_set_stereo", True), 0x33),
        (("tuner_set_stereo", False), 0x34),
        (("tuner_toggle_stereo",), 0x13),
        (("tuner_set_local", True), 0x42),
        (("tuner_set_local", False), 0x43),
        (("tuner_toggle_local",), 0x14),
    ],
)
@pytest.mark.asyncio
async def test_tuner_mode_event_ids(
    client: RussoundRNETClient, call: tuple[object, ...], event: int
) -> None:
    """Tuner mode event ids."""
    handler = handler_of(client)
    name, *args = call
    await getattr(client, str(name))(1, *args)
    frame = p.decode(handler.sent[0])
    assert frame.target == p.DeviceId(0, p.ZONE_PERIPHERAL, 0)
    assert p.parse_event_message(frame.body).event_id == event


@pytest.mark.asyncio
async def test_tuner_mode_other_source(client: RussoundRNETClient) -> None:
    """Tuner mode other source."""
    await client.tuner_set_stereo(2, False, source=3)
    frame = p.decode(handler_of(client).sent[0])
    assert frame.target == p.DeviceId(1, p.ZONE_PERIPHERAL, 2)


@pytest.mark.asyncio
async def test_tuner_text_sets_zone_text(client: RussoundRNETClient) -> None:
    """Tuner text sets zone text."""
    on_src1 = RNETZoneInfo.from_data(h("01 00 0A 0A 0A 00 0A 00 00 00 00 00"))
    on_src2 = RNETZoneInfo.from_data(h("01 01 0A 0A 0A 00 0A 00 00 00 00 00"))
    client.zones.update({(2, 1): on_src1, (2, 2): on_src2, (1, 1): on_src1})
    handler_of(client).feed(  # captured: internal tuner on controller 2
        "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 "
        "20 39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
    )
    await asyncio.sleep(0.02)
    assert client.zone_text == {(2, 1): "99.1 MHz FM"}
