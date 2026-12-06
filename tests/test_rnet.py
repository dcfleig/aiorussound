"""Tests for the RNET protocol and client.

Packets marked "spec" are copied from Russound's RNET protocol documents.
Packets marked "captured" were recorded from a pair of linked CAM 6.6
controllers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from aiorussound.connection import RussoundConnectionHandler
from aiorussound.rnet import (
    RNETTimeoutError,
    RNETUpdate,
    RNETUpdateKind,
    RussoundRNETClient,
)
from aiorussound.rnet import protocol as p


def h(text: str) -> bytes:
    return bytes.fromhex(text)


# --- protocol ---------------------------------------------------------------


def test_checksum_spec_example() -> None:
    # spec 4.3.1
    assert p.calculate_checksum(h("F0 00 67 7C F1 0F")) == 0x59


def test_unescape_spec_example() -> None:
    # spec 4.2.1: F1 6A decodes to 0x95
    assert p.unescape(h("00 67 7C F1 6A")) == [0x00, 0x67, 0x7C, 0x95]
    assert p.escape([0x95]) == [0xF1, 0x6A]


def test_escape_round_trip() -> None:
    data = list(range(256))
    assert p.unescape(p.escape(data)) == data


def test_volume_down_is_escaped_0x80() -> None:
    body = p.event_body((0x02, 0x00), 0x80)
    packet = p.encode(p.DeviceId(0, 0, 0x7F), p.THIRD_PARTY_ID, p.MSG_EVENT, body)
    assert h("F1 7F") in packet


@pytest.mark.parametrize(
    "packet",
    [
        # spec: zone 1 volume up, zone 2 mute, tuner 1 tune up, event handshake
        "F0 00 00 7F 00 00 70 05 02 02 00 00 7F 00 00 00 00 00 01 7B F7",
        "F0 00 00 7F 00 01 70 05 02 02 00 00 F1 40 00 00 00 0D 00 01 3C F7",
        "F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 2F 00 70 00 00 00 01 1D F7",
        "F0 00 00 60 00 7D 00 02 06 5E F7",
        # captured: zone info reply, tuner text, zone power event, keypad ack
        (
            "F0 00 00 70 00 00 7F 00 00 04 02 00 00 07 00 00 01 00 0C 00 00 01 0A 12 "
            "0F 01 0A 00 00 00 00 00 50 F7"
        ),
        (
            "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 20 "
            "39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
        ),
        "F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7",
        "F0 01 00 7F 01 00 01 02 02 7F F7",
    ],
)
def test_decode_reencode(packet: str) -> None:
    raw = h(packet)
    frame = p.decode(raw)
    assert p.encode(frame.target, frame.source, frame.msg_type, frame.body) == raw


def test_decode_rejects_bad_checksum() -> None:
    with pytest.raises(p.RNETProtocolError):
        p.decode(h("F0 00 00 7F 00 00 70 05 02 02 00 00 7F 00 00 00 00 00 01 7C F7"))


def test_decode_zone_power_event() -> None:
    frame = p.decode(
        h("F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7")
    )
    event = p.parse_event_message(frame.body)
    assert event.event_id == p.EVENT_ZONE_ON_OFF
    assert event.timestamp == 1  # zone on


def test_frame_reader_resyncs_and_splits() -> None:
    reader = p.FrameReader()
    a = h("F0 01 00 7F 01 00 01 02 02 7F F7")
    b = h("F0 00 00 60 00 7D 00 02 06 5E F7")
    stream = b"\x12\x34" + h("F0 00 01") + a + b
    out = reader.feed(stream[:7]) + reader.feed(stream[7:])
    assert out == [a, b]


def test_parse_source_text() -> None:
    frame = p.decode(
        h(
            "F0 7D 00 79 00 7D 02 00 02 01 01 02 01 01 00 00 01 00 0E 00 22 07 1C "
            "33 34 3A 4C 69 74 68 69 75 6D 00 60 F7"
        )
    )
    data = p.parse_data_message(frame.body).data
    assert p.parse_source_text(data) == (p.DISPLAY_MULTI_FIELD, 2, 7, "34:Lithium")


def test_build_ack() -> None:
    reply = p.decode(
        h(
            "F0 00 00 70 01 00 7F 00 00 04 02 00 00 07 00 00 01 00 0C 00 00 00 10 "
            "0A 0A 00 0A 00 00 00 00 00 48 F7"
        )
    )
    ack = p.build_ack(reply)
    assert ack[:9] == h("F0 01 00 7F 00 00 70 02 02")
    assert p.decode(ack).msg_type == p.MSG_HANDSHAKE


# --- client -----------------------------------------------------------------


class FakeWriter:
    def __init__(self) -> None:
        self.data: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data.append(bytes(data))

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class FakeHandler(RussoundConnectionHandler):
    async def connect(self) -> None:
        self.reader = asyncio.StreamReader()
        self.writer = FakeWriter()  # type: ignore[assignment]

    @property
    def sent(self) -> list[bytes]:
        return self.writer.data  # type: ignore[union-attr]

    def feed(self, packet: str) -> None:
        assert self.reader is not None
        self.reader.feed_data(h(packet))


ZONE_REPLY_C1 = (
    "F0 00 00 70 00 00 7F 00 00 04 02 00 00 07 00 00 01 00 0C 00 00 01 0A 12 "
    "0F 01 0A 00 00 00 00 00 50 F7"
)
ZONE_REPLY_C2 = (
    "F0 00 00 70 01 00 7F 00 00 04 02 00 00 07 00 00 01 00 0C 00 00 00 10 "
    "0A 0A 00 0A 00 00 00 00 00 48 F7"
)


async def _wait_for_writes(handler: FakeHandler, count: int) -> None:
    for _ in range(200):
        if len(handler.sent) >= count:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"expected {count} writes, got {handler.sent}")


@pytest_asyncio.fixture
async def client() -> AsyncIterator[RussoundRNETClient]:
    handler = FakeHandler()
    rnet = RussoundRNETClient(
        handler, request_timeout=0.2, send_interval=0, refresh_delay=0.01
    )
    await rnet.connect(announce=False)
    yield rnet
    await rnet.disconnect()


@pytest.mark.asyncio
async def test_get_all_zone_info_acks_and_parses(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    updates: list[RNETUpdate] = []
    client.register_state_update_callback(updates.append)

    task = asyncio.create_task(client.get_all_zone_info(1, 1))
    await _wait_for_writes(handler, 1)
    # Same request the old Elve driver sent (captured).
    assert handler.sent[0] == h("F0 00 00 7F 00 00 70 01 04 02 00 00 07 00 00 7C F7")
    handler.feed(ZONE_REPLY_C1)
    info = await task

    assert (info.power, info.source, info.volume) == (False, 2, 10)
    assert (info.bass, info.treble, info.loudness, info.balance) == (8, 5, True, 0)
    await _wait_for_writes(handler, 2)
    assert handler.sent[1][:9] == h("F0 00 00 7F 00 00 70 02 02")
    assert client.zones[(1, 1)] == info
    assert updates == [RNETUpdate(RNETUpdateKind.ZONE, 1, 1)]


@pytest.mark.asyncio
async def test_second_controller_is_addressed(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    task = asyncio.create_task(client.get_all_zone_info(2, 1))
    await _wait_for_writes(handler, 1)
    assert handler.sent[0] == h("F0 01 00 7F 00 00 70 01 04 02 00 00 07 00 00 7D F7")
    # A reply from controller 1 must not answer a request to controller 2.
    handler.feed(ZONE_REPLY_C1)
    await asyncio.sleep(0.02)
    assert not task.done()
    handler.feed(ZONE_REPLY_C2)
    info = await task
    assert info.volume == 16


@pytest.mark.asyncio
async def test_request_timeout_retries_once(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    with pytest.raises(RNETTimeoutError):
        await client.get_all_zone_info(1, 3)
    assert len(handler.sent) == 2


@pytest.mark.asyncio
async def test_bus_activity_refreshes_watched_zone(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    client.watch_zones([(1, 1)])
    # Controller tells zone 1 keypads the zone turned on (captured).
    handler.feed(
        "F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7"
    )
    await _wait_for_writes(handler, 1)
    assert handler.sent[0] == h("F0 00 00 7F 00 00 70 01 04 02 00 00 07 00 00 7C F7")


@pytest.mark.asyncio
async def test_unwatched_activity_is_ignored(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    handler.feed(
        "F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7"
    )
    await asyncio.sleep(0.05)
    assert handler.sent == []


@pytest.mark.asyncio
async def test_tuner_text_is_tracked(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    updates: list[RNETUpdate] = []
    client.register_state_update_callback(updates.append)
    handler.feed(
        "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 20 "
        "39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
    )
    await asyncio.sleep(0.02)
    assert client.source_text[(2, 1)] == "99.1 MHz FM"
    assert updates == [RNETUpdate(RNETUpdateKind.SOURCE_TEXT, 2, 1)]
    assert handler.sent == []  # broadcasts are not acknowledged


@pytest.mark.asyncio
async def test_commands_match_spec(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    await client.volume_up(1, 1)
    await client.toggle_mute(1, 2)
    await client.tuner_tune_up(1)
    await client.set_zone_power(2, 3, True)
    await client.set_bass(1, 1, -2)
    await client.select_source(1, 3, 1)
    assert handler.sent[0] == h(
        "F0 00 00 7F 00 00 70 05 02 02 00 00 7F 00 00 00 00 00 01 7B F7"
    )
    assert handler.sent[1] == h(
        "F0 00 00 7F 00 01 70 05 02 02 00 00 F1 40 00 00 00 0D 00 01 3C F7"
    )
    assert handler.sent[2] == h(
        "F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 2F 00 70 00 00 00 01 1D F7"
    )
    power = p.decode(handler.sent[3])
    assert power.target == p.DeviceId(1, 0, 0x7F)
    event = p.parse_event_message(power.body)
    assert (event.event_id, event.timestamp, event.data) == (0xDC, 1, 2)
    bass = p.decode(handler.sent[4])
    assert bass.body == h("05 02 00 00 00 00 00 00 00 01 00 01 00 08")
    source = p.decode(handler.sent[5])
    assert source.source.zone == 2
    assert p.parse_event_message(source.body).event_id == p.EVENT_SELECT_SOURCE


@pytest.mark.asyncio
async def test_tune_frequency_sends_digits(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    await client.tuner_tune_frequency(1, "101.7")
    events = [
        p.parse_event_message(p.decode(raw).body).event_id for raw in handler.sent
    ]
    assert events == [0x17, 0x01, 0x0A, 0x01, 0x07]


@pytest.mark.asyncio
async def test_connection_loss_notifies(client: RussoundRNETClient) -> None:
    handler: FakeHandler = client.connection_handler  # type: ignore[assignment]
    updates: list[RNETUpdate] = []
    client.register_state_update_callback(updates.append)
    assert handler.reader is not None
    handler.reader.feed_eof()
    await asyncio.sleep(0.02)
    assert updates == [RNETUpdate(RNETUpdateKind.CONNECTION)]
    assert not client.is_connected
