"""Tests for discovering controllers, zones and tuners."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from aiorussound.rnet import RNETDiscovery, RussoundRNETClient
from aiorussound.rnet import protocol as p
from tests import test_rnet
from tests.test_rnet import FakeHandler, data_reply, h, handler_of

client = test_rnet.client  # shared fixture

ZONE_DATA = h("00 01 0A 12 0F 01 0A 00 00 00 00 00")  # captured zone data


async def fake_system(handler: FakeHandler, zones: dict[int, int]) -> None:
    """Answer zone requests for ``zones`` = {controller: zone count}."""
    answered = 0
    while True:
        await asyncio.sleep(0.002)
        for raw in handler.sent[answered:]:
            answered += 1
            frame = p.decode(raw)
            if frame.msg_type != p.MSG_REQUEST_DATA:
                continue
            controller = frame.target.controller
            path = tuple(frame.body[1 : 1 + frame.body[0]])
            if path[:2] == (2, 0) and path[2] < zones.get(controller + 1, 0):
                handler.feed(data_reply(controller, path, ZONE_DATA))


@contextlib.asynccontextmanager
async def running(handler: FakeHandler, zones: dict[int, int]):  # type: ignore[no-untyped-def]
    task = asyncio.create_task(fake_system(handler, zones))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_discover_controllers_and_zones(client: RussoundRNETClient) -> None:
    """Discover controllers and zones."""
    handler = handler_of(client)
    async with running(handler, {1: 6, 2: 6}):
        found = await client.discover(timeout=0.02)
    assert found.controllers == [1, 2]
    assert found.zones == [(c, z) for c in (1, 2) for z in range(1, 7)]
    assert sorted(client.zones) == found.zones
    assert client.watched_zones == found.zones
    # Controllers 1-2: all 8 zones probed; 3-6: zone 1 only, then skipped.
    requests = [p.decode(raw) for raw in handler.sent]
    probed = [f.target.controller for f in requests if f.msg_type == p.MSG_REQUEST_DATA]
    assert [probed.count(c) for c in range(6)] == [8, 8, 1, 1, 1, 1]


@pytest.mark.asyncio
async def test_discover_max_zones_and_no_watch(client: RussoundRNETClient) -> None:
    """Discover max zones and no watch."""
    handler = handler_of(client)
    async with running(handler, {1: 8}):
        found = await client.discover(timeout=0.02, max_zones=6, watch=False)
    assert found == RNETDiscovery([1], [(1, z) for z in range(1, 7)], [])
    assert client.watched_zones == []


@pytest.mark.asyncio
async def test_discover_validates(client: RussoundRNETClient) -> None:
    """Discover validates."""
    with pytest.raises(ValueError):
        await client.discover(max_zones=9)


@pytest.mark.asyncio
async def test_tuners_from_text_and_names(client: RussoundRNETClient) -> None:
    """Tuners from text and names."""
    handler = handler_of(client)
    handler.feed(  # captured: internal tuner on controller 2 sends station text
        "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 "
        "20 39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
    )
    handler.feed("F0 00 01 7D 00 00 7F 06 3C 00 00 00 05 41 F7")  # c1 src1 "Tuner"
    handler.feed("F0 01 01 7D 01 00 7F 06 4E 02 00 00 05 57 F7")  # custom name
    for index, source in ((48, 4), (0, 5)):  # "Satellite", "Aux 1"
        handler.feed(
            p.encode(
                p.DeviceId(0, 0, 0x7D),
                p.DeviceId(0, 0, 0x7F),
                p.MSG_RENDERED_DISPLAY,
                [index, source - 1, 0, 0, p.RENDER_SOURCE_NAME],
            ).hex()
        )
    await asyncio.sleep(0.02)
    assert client.tuners == [(1, 1), (1, 4), (2, 1)]
    async with running(handler, {1: 1}):
        found = await client.discover(timeout=0.02)
    assert found.tuners == [(1, 1), (1, 4), (2, 1)]
