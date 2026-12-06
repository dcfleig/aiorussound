"""Tests for RNET zone step, toggle, source stepping and mute commands."""

from __future__ import annotations

import asyncio

import pytest

from aiorussound.rnet import RussoundRNETClient
from aiorussound.rnet import protocol as p
from tests import test_rnet
from tests.test_rnet import ZONE_REPLY_C1, h, handler_of, wait_for_writes

client = test_rnet.client  # shared fixture


def event_fields(body: bytes) -> tuple[int, int]:
    """Return (event id, data) from an Event message body."""
    i = 2 + body[0] + body[1 + body[0]]
    return body[i] | body[i + 1] << 8, body[i + 4] | body[i + 5] << 8


@pytest.mark.parametrize(
    ("method", "param", "button"),
    [
        ("bass_up", 0x00, 0x69),
        ("bass_down", 0x00, 0x6A),
        ("treble_up", 0x01, 0x69),
        ("treble_down", 0x01, 0x6A),
        ("toggle_loudness", 0x02, 0x69),
        ("balance_left", 0x03, 0x69),
        ("balance_right", 0x03, 0x6A),
        ("turn_on_volume_up", 0x04, 0x69),
        ("turn_on_volume_down", 0x04, 0x6A),
        ("toggle_do_not_disturb", 0x06, 0x69),
    ],
)
@pytest.mark.asyncio
async def test_step_commands_match_spec(
    client: RussoundRNETClient, method: str, param: int, button: int
) -> None:
    """Step commands match spec."""
    handler = handler_of(client)
    await getattr(client, method)(2, 3)
    # spec 8.4.1-8.10.1 layout: F0 cc 00 7F cc zz kk 05 05 02 00 zz 00 pp 00 ##
    # 00 00 00 pp+1 00 01 xx F7
    expected = h("F0 01 00 7F 00 00 70 05 05 02 00 02 00") + bytes(
        [param, 0, button, 0, 0, 0, param + 1, 0, 1]
    )
    assert handler.sent[0][:-2] == expected
    p.decode(handler.sent[0])


@pytest.mark.asyncio
async def test_bass_up_spec_example(client: RussoundRNETClient) -> None:
    """Bass up spec example."""
    await client.bass_up(1, 1)
    # spec 8.4.1 with cc = zz = 0, Plus
    assert handler_of(client).sent[0][:-2] == h(
        "F0 00 00 7F 00 00 70 05 05 02 00 00 00 00 00 69 00 00 00 01 00 01"
    )


@pytest.mark.asyncio
async def test_toggle_power_presses_power_key(client: RussoundRNETClient) -> None:
    """Toggle power presses power key."""
    await client.toggle_power(1, 2)
    # spec 6.1 layout with the Power key (0x6C)
    assert handler_of(client).sent[0][:-2] == h(
        "F0 00 00 7F 00 01 70 05 02 02 00 00 6C 00 00 00 00 00 01"
    )


@pytest.mark.parametrize(
    ("method", "sources", "expected"),
    [
        ("next_source", None, 3),  # zone is on source 2
        ("previous_source", None, 1),
        ("next_source", (1, 2), 1),  # wraps
        ("previous_source", (2, 5), 5),
        ("next_source", (4, 5), 4),  # current source not listed
    ],
)
@pytest.mark.asyncio
async def test_source_stepping(
    client: RussoundRNETClient,
    method: str,
    sources: tuple[int, ...] | None,
    expected: int,
) -> None:
    """Source stepping."""
    handler = handler_of(client)
    args = () if sources is None else (sources,)
    task = asyncio.create_task(getattr(client, method)(1, 1, *args))
    await wait_for_writes(handler, 1)
    handler.feed(ZONE_REPLY_C1)  # controller 1 zone 1 on source 2
    assert await task == expected
    select = [f for f in map(p.decode, handler.sent) if f.msg_type == p.MSG_EVENT][-1]
    assert event_fields(select.body) == (p.EVENT_SELECT_SOURCE, expected - 1)


@pytest.mark.asyncio
async def test_source_stepping_needs_sources(client: RussoundRNETClient) -> None:
    """Source stepping needs sources."""
    with pytest.raises(ValueError):
        await client.next_source(1, 1, ())


def _mute_toggles(client: RussoundRNETClient) -> list[tuple[int, int]]:
    out = []
    for packet in handler_of(client).sent:
        frame = p.decode(packet)
        if event_fields(frame.body) == (p.EVENT_REMOTE_KEY_RELEASE, 0x0D):
            out.append((frame.target.controller + 1, frame.source.zone + 1))
    return out


@pytest.mark.asyncio
async def test_set_mute_only_toggles_on_change(client: RussoundRNETClient) -> None:
    """Set mute only toggles on change."""
    assert not client.is_muted(1, 1)
    await client.set_mute(1, 1, False)  # already unmuted: nothing sent
    assert handler_of(client).sent == []
    await client.set_mute(1, 1, True)
    await client.set_mute(1, 1, True)
    assert client.is_muted(1, 1)
    await client.toggle_mute(1, 1)
    assert not client.is_muted(1, 1)
    assert _mute_toggles(client) == [(1, 1), (1, 1)]


@pytest.mark.asyncio
async def test_mute_state_can_be_corrected(client: RussoundRNETClient) -> None:
    """Mute state can be corrected."""
    client.muted[(1, 2)] = True  # e.g. muted from a keypad
    await client.set_mute(1, 2, False)
    assert _mute_toggles(client) == [(1, 2)]


@pytest.mark.asyncio
async def test_set_mute_all(client: RussoundRNETClient) -> None:
    """Set mute all."""
    client.muted[(2, 1)] = True
    await client.set_mute_all(True, [(1, 1), (1, 2), (2, 1)])
    assert _mute_toggles(client) == [(1, 1), (1, 2)]
    await client.set_mute_all(False, [(1, 1), (1, 2), (2, 1)])
    assert _mute_toggles(client)[2:] == [(1, 1), (1, 2), (2, 1)]
    assert not any(client.muted.values())


@pytest.mark.asyncio
async def test_set_mute_validates(client: RussoundRNETClient) -> None:
    """Set mute validates."""
    with pytest.raises(ValueError):
        await client.set_mute(1, 9, True)
