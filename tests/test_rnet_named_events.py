"""Tests for named RNET events and assumed mute state tracking.

Event IDs 0x05, 0xD4 and 0xD5 come from the old Elve driver; they are not
in Russound's published spec and were not seen in our captures.
"""

from __future__ import annotations

import asyncio

import pytest

from aiorussound.rnet import (
    RNETEvent,
    RNETEventKind,
    RussoundRNETClient,
)
from aiorussound.rnet import protocol as p
from tests import test_rnet
from tests.test_rnet import (
    REQUEST_C1_Z1,
    ZONE_POWER_EVENT,
    collect,
    handler_of,
    wait_for_writes,
)

client = test_rnet.client  # shared fixture


def controller_event(
    controller: int, zone: int, event_id: int, timestamp: int = 0
) -> str:
    """A controller event sent to one zone's keypads (0-based ids)."""
    return p.encode(
        p.DeviceId(controller, zone, p.KEYPAD_ALL_ON_ZONE),
        p.DeviceId(controller, 0, p.KEYPAD_CONTROLLER),
        p.MSG_EVENT,
        p.event_body((0x02, 0x00), event_id, timestamp, zone),
    ).hex()


def keypad_event(controller: int, zone: int, event_id: int, timestamp: int = 0) -> str:
    return p.encode(
        p.DeviceId(controller, 0, p.KEYPAD_CONTROLLER),
        p.DeviceId(controller, zone, 0x01),
        p.MSG_EVENT,
        p.event_body((0x02, 0x00), event_id, timestamp),
    ).hex()


REMOTE_MUTE_C1_Z2 = p.encode(
    p.DeviceId(0, 0, 0x7F),
    p.DeviceId(0, 1, 0x01),
    p.MSG_EVENT,
    p.event_body((0x02, 0x00), p.EVENT_REMOTE_KEY_RELEASE, data=0x0D),
).hex()


async def feed_events(client: RussoundRNETClient, *packets: str) -> list[RNETEvent]:
    events: list[RNETEvent] = []
    await client.register_event_callbacks(collect(events))
    for packet in packets:
        handler_of(client).feed(packet)
    await asyncio.sleep(0.02)
    return events


@pytest.mark.asyncio
async def test_named_events(client: RussoundRNETClient) -> None:
    """Named events."""
    events = await feed_events(
        client,
        controller_event(1, 0, p.EVENT_CONTROLLER_RESTART),
        controller_event(0, 2, p.EVENT_DO_NOT_DISTURB, timestamp=0x0101),
        controller_event(0, 2, p.EVENT_DO_NOT_DISTURB, timestamp=0x0100),
        controller_event(0, 3, p.EVENT_KEYPAD_SETUP, timestamp=7),
        keypad_event(1, 4, p.EVENT_KEYPAD_SETUP, timestamp=2),
    )
    assert [(e.kind, e.controller, e.zone, e.value) for e in events] == [
        (RNETEventKind.CONTROLLER_RESTART, 2, 0, 0),
        (RNETEventKind.DO_NOT_DISTURB, 1, 3, 1),
        (RNETEventKind.DO_NOT_DISTURB, 1, 3, 0),
        (RNETEventKind.KEYPAD_SETUP, 1, 4, 7),
        (RNETEventKind.KEYPAD_SETUP, 2, 5, 2),
    ]


@pytest.mark.asyncio
async def test_controller_restart_refreshes_its_zones(
    client: RussoundRNETClient,
) -> None:
    """Controller restart refreshes its zones."""
    handler = handler_of(client)
    client.watch_zones([(1, 1), (2, 1)])
    handler.feed(controller_event(0, 0, p.EVENT_CONTROLLER_RESTART))
    await wait_for_writes(handler, 1)
    await asyncio.sleep(0.05)
    assert handler.sent == [REQUEST_C1_Z1]


@pytest.mark.asyncio
async def test_keypad_mute_flips_assumed_state(client: RussoundRNETClient) -> None:
    """Keypad mute flips assumed state."""
    await feed_events(client, REMOTE_MUTE_C1_Z2)
    assert client.is_muted(1, 2)
    await feed_events(client, REMOTE_MUTE_C1_Z2)
    assert not client.is_muted(1, 2)


@pytest.mark.asyncio
async def test_power_events_clear_mute(client: RussoundRNETClient) -> None:
    """Power events clear mute."""
    client.muted.update({(1, 1): True, (1, 2): True, (2, 1): True})
    await feed_events(client, ZONE_POWER_EVENT)  # controller 1 zone 1
    assert client.muted == {(1, 2): True, (2, 1): True}
    await feed_events(client, controller_event(1, 0, p.EVENT_CONTROLLER_RESTART))
    assert client.muted == {(1, 2): True}
    await feed_events(  # a controller's All Off
        client,
        p.encode(
            p.DeviceId(p.CONTROLLER_ALL_CONTROLLERS, 0, p.KEYPAD_CONTROLLER),
            p.DeviceId(0, 0, p.KEYPAD_CONTROLLER),
            p.MSG_EVENT,
            p.event_body((0x02, 0x00), p.EVENT_ALL_ON_OFF),
        ).hex(),
    )
    assert client.muted == {}


@pytest.mark.asyncio
async def test_step_commands_refresh_watched_zone(client: RussoundRNETClient) -> None:
    """Step commands refresh watched zone."""
    handler = handler_of(client)
    client.watch_zones([(1, 1)])
    await client.bass_up(1, 1)
    await wait_for_writes(handler, 2)
    assert handler.sent[1] == REQUEST_C1_Z1
