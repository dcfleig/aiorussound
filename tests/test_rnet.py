"""Tests for the RNET protocol and client.

Packets marked "spec" are copied from Russound's RNET protocol documents.
Packets marked "captured" were recorded from a pair of linked CAM 6.6
controllers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio

from aiorussound import RussoundError
from aiorussound.connection import RussoundConnectionHandler
from aiorussound.rnet import (
    PartyMode,
    RNETEvent,
    RNETEventKind,
    RNETTimeoutError,
    RNETUpdate,
    RNETUpdateKind,
    RussoundRNETClient,
    TunerBand,
)
from aiorussound.rnet import protocol as p
from aiorussound.rnet.client import KEYPAD_PLAY


def h(text: str) -> bytes:
    return bytes.fromhex(text)


ZONE_REPLY_C1 = (
    "F0 00 00 70 00 00 7F 00 00 04 02 00 00 07 00 00 01 00 0C 00 00 01 0A 12 "
    "0F 01 0A 00 00 00 00 00 50 F7"
)
ZONE_REPLY_C2 = (
    "F0 00 00 70 01 00 7F 00 00 04 02 00 00 07 00 00 01 00 0C 00 00 00 10 "
    "0A 0A 00 0A 00 00 00 00 00 48 F7"
)


# --- protocol ---------------------------------------------------------------


def test_checksum_spec_example() -> None:
    # spec 4.3.1
    """Checksum spec example."""
    assert p.calculate_checksum(h("F0 00 67 7C F1 0F")) == 0x59


def test_unescape_spec_example() -> None:
    # spec 4.2.1: F1 6A decodes to 0x95
    """Unescape spec example."""
    assert p.unescape(h("00 67 7C F1 6A")) == [0x00, 0x67, 0x7C, 0x95]
    assert p.escape([0x95]) == [0xF1, 0x6A]


def test_escape_round_trip() -> None:
    """Escape round trip."""
    data = list(range(256))
    assert p.unescape(p.escape(data)) == data


def test_unescape_rejects_dangling_invert() -> None:
    """Unescape rejects dangling invert."""
    with pytest.raises(p.RNETProtocolError):
        p.unescape([0x01, p.INVERT])


@pytest.mark.parametrize(
    "packet",
    [
        # spec: zone 1 volume up, zone 2 mute, tuner 1 tune up, event handshake
        "F0 00 00 7F 00 00 70 05 02 02 00 00 7F 00 00 00 00 00 01 7B F7",
        "F0 00 00 7F 00 01 70 05 02 02 00 00 F1 40 00 00 00 0D 00 01 3C F7",
        "F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 2F 00 70 00 00 00 01 1D F7",
        "F0 00 00 60 00 7D 00 02 06 5E F7",
        # captured: zone info replies, tuner text, zone power event, keypad ack
        ZONE_REPLY_C1,
        ZONE_REPLY_C2,
        (
            "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 "
            "20 39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
        ),
        "F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7",
        "F0 01 00 7F 01 00 01 02 02 7F F7",
    ],
)
def test_decode_reencode(packet: str) -> None:
    """Decode reencode."""
    raw = h(packet)
    frame = p.decode(raw)
    assert p.encode(frame.target, frame.source, frame.msg_type, frame.body) == raw


def test_decode_unescapes_body() -> None:
    """Decode unescapes body."""
    frame = p.decode(
        h("F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7")
    )
    assert frame.target == p.DeviceId(0x00, 0x00, 0x7D)
    assert frame.source == p.DeviceId(0x00, 0x00, 0x7F)
    assert frame.body[6] == 0xDC  # zone on/off event, sent as F1 23


@pytest.mark.parametrize(
    "packet",
    [
        # bad checksum
        "F0 00 00 7F 00 00 70 05 02 02 00 00 7F 00 00 00 00 00 01 7C F7",
        # truncated
        "F0 00 00 7F F7",
    ],
)
def test_decode_rejects_bad_packets(packet: str) -> None:
    """Decode rejects bad packets."""
    with pytest.raises(p.RNETProtocolError):
        p.decode(h(packet))


def test_frame_reader_resyncs_and_splits() -> None:
    """Frame reader resyncs and splits."""
    reader = p.FrameReader()
    a = h("F0 01 00 7F 01 00 01 02 02 7F F7")
    b = h("F0 00 00 60 00 7D 00 02 06 5E F7")
    stream = b"\x12\x34" + h("F0 00 01") + a + b
    out = reader.feed(stream[:7]) + reader.feed(stream[7:])
    assert out == [a, b]


def test_parse_data_message() -> None:
    """Parse data message."""
    message = p.parse_data_message(p.decode(h(ZONE_REPLY_C1)).body)
    assert message.target_path == ()
    assert message.source_path == (0x02, 0x00, 0x00, 0x07)
    assert message.data == h("00 01 0A 12 0F 01 0A 00 00 00 00 00")


def test_build_ack() -> None:
    """Build ack."""
    ack = p.build_ack(p.decode(h(ZONE_REPLY_C2)))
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


async def wait_for_writes(handler: FakeHandler, count: int) -> None:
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


def handler_of(client: RussoundRNETClient) -> FakeHandler:
    handler = client.connection_handler
    assert isinstance(handler, FakeHandler)
    return handler


@pytest.mark.asyncio
async def test_connect_announces_device() -> None:
    """Connect announces device."""
    handler = FakeHandler()
    rnet = RussoundRNETClient(handler, send_interval=0)
    await rnet.connect()
    # spec section 5 Device Restart event, keypad id 0x70
    frame = p.decode(handler.sent[0])
    assert frame.msg_type == p.MSG_EVENT
    assert frame.body == h("02 02 00 00 55 01 03 00 35 00 01")
    await rnet.disconnect()


@pytest.mark.asyncio
async def test_get_all_zone_info_acks_and_parses(client: RussoundRNETClient) -> None:
    """Get all zone info acks and parses."""
    handler = handler_of(client)
    task = asyncio.create_task(client.get_all_zone_info(1, 1))
    await wait_for_writes(handler, 1)
    # Same request the old Elve driver sent (captured).
    assert handler.sent[0] == h("F0 00 00 7F 00 00 70 01 04 02 00 00 07 00 00 7C F7")
    handler.feed(ZONE_REPLY_C1)
    info = await task

    assert (info.power, info.source, info.volume) == (False, 2, 10)
    assert (info.bass, info.treble, info.loudness, info.balance) == (8, 5, True, 0)
    await wait_for_writes(handler, 2)
    assert handler.sent[1] == p.build_ack(p.decode(h(ZONE_REPLY_C1)))


@pytest.mark.asyncio
async def test_reply_split_across_reads(client: RussoundRNETClient) -> None:
    """Reply split across reads."""
    handler = handler_of(client)
    task = asyncio.create_task(client.get_all_zone_info(1, 1))
    await wait_for_writes(handler, 1)
    handler.feed(ZONE_REPLY_C1[:20])
    await asyncio.sleep(0.01)
    handler.feed(ZONE_REPLY_C1[20:])
    assert (await task).volume == 10


@pytest.mark.asyncio
async def test_second_controller_is_addressed(client: RussoundRNETClient) -> None:
    """Second controller is addressed."""
    handler = handler_of(client)
    task = asyncio.create_task(client.get_all_zone_info(2, 1))
    await wait_for_writes(handler, 1)
    assert handler.sent[0] == h("F0 01 00 7F 00 00 70 01 04 02 00 00 07 00 00 7D F7")
    # A reply from controller 1 must not answer a request to controller 2.
    handler.feed(ZONE_REPLY_C1)
    await asyncio.sleep(0.02)
    assert not task.done()
    handler.feed(ZONE_REPLY_C2)
    assert (await task).volume == 16


@pytest.mark.asyncio
async def test_corrupt_reply_is_ignored(client: RussoundRNETClient) -> None:
    """Corrupt reply is ignored."""
    handler = handler_of(client)
    task = asyncio.create_task(client.get_all_zone_info(1, 1))
    await wait_for_writes(handler, 1)
    handler.feed(ZONE_REPLY_C1[:-5] + "51 F7")  # wrong checksum
    await asyncio.sleep(0.02)
    assert not task.done()
    assert len(handler.sent) == 1  # no ack for a corrupt packet
    handler.feed(ZONE_REPLY_C1)
    assert (await task).volume == 10


@pytest.mark.asyncio
async def test_broadcasts_are_not_acknowledged(client: RussoundRNETClient) -> None:
    """Broadcasts are not acknowledged."""
    handler = handler_of(client)
    handler.feed(
        "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 "
        "20 39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
    )
    handler.feed(
        "F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7"
    )
    await asyncio.sleep(0.02)
    assert handler.sent == []


@pytest.mark.asyncio
async def test_request_timeout_retries_once(client: RussoundRNETClient) -> None:
    """Request timeout retries once."""
    handler = handler_of(client)
    with pytest.raises(RNETTimeoutError):
        await client.get_all_zone_info(1, 3)
    assert len(handler.sent) == 2


@pytest.mark.asyncio
async def test_connection_loss_fails_pending(client: RussoundRNETClient) -> None:
    """Connection loss fails pending."""
    handler = handler_of(client)
    task = asyncio.create_task(client.get_all_zone_info(1, 1))
    await wait_for_writes(handler, 1)
    assert handler.reader is not None
    handler.reader.feed_eof()
    with pytest.raises(RussoundError):
        await task
    assert not client.is_connected


@pytest.mark.asyncio
async def test_commands_match_spec(client: RussoundRNETClient) -> None:
    """Commands match spec."""
    handler = handler_of(client)
    await client.toggle_mute(1, 2)
    await client.set_zone_power(1, 1, True)
    await client.set_volume(2, 3, 25)
    await client.select_source(1, 3, 2)
    # spec 6.2 example: zone 2 mute
    assert handler.sent[0] == h(
        "F0 00 00 7F 00 01 70 05 02 02 00 00 F1 40 00 00 00 0D 00 01 3C F7"
    )
    # spec 8.1.1 / 8.3.1 / 8.2.1 layouts
    assert handler.sent[1][:-2] == h(
        "F0 00 00 7F 00 00 70 05 02 02 00 00 F1 23 00 01 00 00 00 01"
    )
    assert handler.sent[2][:-2] == h(
        "F0 01 00 7F 00 00 70 05 02 02 00 00 F1 21 00 19 00 02 00 01"
    )
    assert handler.sent[3][:-2] == h(
        "F0 00 00 7F 00 02 70 05 02 00 00 00 F1 3E 00 00 00 01 00 01"
    )
    for packet in handler.sent:
        p.decode(packet)  # checksums are valid


@pytest.mark.parametrize(("controller", "zone"), [(0, 1), (7, 1), (1, 0), (1, 9)])
@pytest.mark.asyncio
async def test_rejects_bad_addresses(
    client: RussoundRNETClient, controller: int, zone: int
) -> None:
    """Rejects bad addresses."""
    with pytest.raises(ValueError):
        await client.set_zone_power(controller, zone, True)


# --- zone commands ------------------------------------------------------------


@pytest.mark.asyncio
async def test_keypad_events_match_spec(client: RussoundRNETClient) -> None:
    """Keypad events match spec."""
    handler = handler_of(client)
    await client.volume_up(1, 1)
    await client.volume_down(1, 1)
    await client.send_keypad_event(1, 2, KEYPAD_PLAY)
    # spec 6.1 examples: zone 1 volume up, zone 2 play
    assert handler.sent[0] == h(
        "F0 00 00 7F 00 00 70 05 02 02 00 00 7F 00 00 00 00 00 01 7B F7"
    )
    # Volume Down is 0x80, so it must be escaped as F1 7F
    assert handler.sent[1][:-2] == h(
        "F0 00 00 7F 00 00 70 05 02 02 00 00 F1 7F 00 00 00 00 00 01"
    )
    assert handler.sent[2] == h(
        "F0 00 00 7F 00 01 70 05 02 02 00 00 73 00 00 00 00 00 01 70 F7"
    )


@pytest.mark.asyncio
async def test_remote_key_matches_spec(client: RussoundRNETClient) -> None:
    """Remote key matches spec."""
    handler = handler_of(client)
    await client.send_remote_key(1, 1, 0x20)  # Menu
    # spec 6.2 example: zone 1 menu
    assert handler.sent[0] == h(
        "F0 00 00 7F 00 00 70 05 02 02 00 00 F1 40 00 00 00 20 00 01 4E F7"
    )


@pytest.mark.asyncio
async def test_all_zones_power(client: RussoundRNETClient) -> None:
    """All zones power."""
    handler = handler_of(client)
    await client.set_all_zones_power(True)
    # spec 8.1.3 layout: target all controllers, event 0xDD, byte 16 = on
    assert handler.sent[0][:-2] == h(
        "F0 7E 00 7F 00 00 70 05 02 02 00 00 F1 22 00 01 00 00 00 01"
    )


@pytest.mark.parametrize(
    ("method", "value", "param", "raw"),
    [
        ("set_bass", -10, 0x00, 0x00),
        ("set_bass", 0, 0x00, 0x0A),
        ("set_treble", 10, 0x01, 0x14),
        ("set_loudness", True, 0x02, 0x01),
        ("set_balance", -3, 0x03, 0x07),
        ("set_turn_on_volume", 25, 0x04, 0x19),
        ("set_do_not_disturb", True, 0x06, 0x01),
        ("set_party_mode", PartyMode.MASTER, 0x07, 0x02),
        ("set_party_mode", "on", 0x07, 0x01),
    ],
)
@pytest.mark.asyncio
async def test_set_data_commands_match_spec(
    client: RussoundRNETClient, method: str, value: object, param: int, raw: int
) -> None:
    """Set data commands match spec."""
    handler = handler_of(client)
    await getattr(client, method)(2, 3, value)
    # spec 8.4.2-8.11.2 layout: F0 cc 00 7F 00 00 70 00 05 02 00 zz 00 pp
    # 00 00 00 01 00 01 00 ## xx F7
    expected = h("F0 01 00 7F 00 00 70 00 05 02 00 02 00") + bytes(
        [param, 0, 0, 0, 1, 0, 1, 0, raw]
    )
    assert handler.sent[0][:-2] == expected
    p.decode(handler.sent[0])


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("set_bass", 11),
        ("set_treble", -11),
        ("set_balance", 20),
        ("set_turn_on_volume", 51),
        ("set_party_mode", "loud"),
    ],
)
@pytest.mark.asyncio
async def test_set_data_commands_validate(
    client: RussoundRNETClient, method: str, value: object
) -> None:
    """Set data commands validate."""
    with pytest.raises(ValueError):
        await getattr(client, method)(1, 1, value)
    assert handler_of(client).sent == []


# --- events and state -----------------------------------------------------------

ZONE_POWER_EVENT = (
    "F0 00 00 7D 00 00 7F 05 02 01 00 02 01 00 F1 23 00 01 00 00 00 01 23 F7"
)
KEYPAD_POWER_PRESS = (
    "F0 01 00 7F 01 01 00 05 03 02 00 00 02 04 03 6C 00 00 00 00 00 01 08 F7"
)
REQUEST_C1_Z1 = h("F0 00 00 7F 00 00 70 01 04 02 00 00 07 00 00 7C F7")


def collect(items: list[Any]) -> Callable[[RussoundRNETClient, Any], Awaitable[None]]:
    """Return a callback that stores each update or event it is given."""

    async def callback(_client: RussoundRNETClient, item: Any) -> None:
        items.append(item)

    return callback


@pytest.mark.asyncio
async def test_events_are_published(client: RussoundRNETClient) -> None:
    """Events are published."""
    handler = handler_of(client)
    events: list[RNETEvent] = []
    await client.register_event_callbacks(collect(events))
    handler.feed(ZONE_POWER_EVENT)  # captured
    handler.feed(KEYPAD_POWER_PRESS)  # captured: keypad in controller 2 zone 2
    handler.feed(  # spec 6.2: zone 2 mute from a keypad's IR receiver
        p.encode(
            p.DeviceId(0, 0, 0x7F),
            p.DeviceId(0, 1, 0x01),
            p.MSG_EVENT,
            p.event_body((0x02, 0x00), p.EVENT_REMOTE_KEY_RELEASE, data=0x0D),
        ).hex()
    )
    handler.feed(  # captured controller-to-controller broadcast
        "F0 7E 00 70 00 00 7F 05 02 01 00 02 01 00 F1 37 00 00 00 02 00 00 28 F7"
    )
    await asyncio.sleep(0.02)
    assert events == [
        RNETEvent(RNETEventKind.ZONE_POWER, 1, 1, 0xDC, value=1),
        RNETEvent(RNETEventKind.KEYPAD_KEY, 2, 2, 0x6C, key=0x6C),
        RNETEvent(RNETEventKind.REMOTE_KEY, 1, 2, 0xBF, key=0x0D, data=0x0D),
        RNETEvent(RNETEventKind.OTHER, 1, 0, 0xC8, data=2),
    ]


@pytest.mark.asyncio
async def test_bus_activity_refreshes_watched_zone(client: RussoundRNETClient) -> None:
    """Bus activity refreshes watched zone."""
    handler = handler_of(client)
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    client.watch_zones([(1, 1)])
    handler.feed(ZONE_POWER_EVENT)
    handler.feed(ZONE_POWER_EVENT)  # bursts collapse into one refresh
    await wait_for_writes(handler, 1)
    assert handler.sent == [REQUEST_C1_Z1]
    handler.feed(ZONE_REPLY_C1)
    await asyncio.sleep(0.02)
    assert client.zones[(1, 1)].volume == 10
    assert updates == [RNETUpdate(RNETUpdateKind.ZONE, 1, 1)]


@pytest.mark.asyncio
async def test_keypad_press_refreshes_its_zone(client: RussoundRNETClient) -> None:
    """Keypad press refreshes its zone."""
    handler = handler_of(client)
    client.watch_zones([(2, 2)])
    handler.feed(KEYPAD_POWER_PRESS)
    await wait_for_writes(handler, 1)
    assert handler.sent[0] == h("F0 01 00 7F 00 00 70 01 04 02 00 01 07 00 00 7E F7")


@pytest.mark.asyncio
async def test_unwatched_activity_is_ignored(client: RussoundRNETClient) -> None:
    """Unwatched activity is ignored."""
    handler = handler_of(client)
    handler.feed(ZONE_POWER_EVENT)
    await asyncio.sleep(0.05)
    assert handler.sent == []


@pytest.mark.asyncio
async def test_command_refreshes_watched_zone(client: RussoundRNETClient) -> None:
    """Command refreshes watched zone."""
    handler = handler_of(client)
    client.watch_zones([(1, 1)])
    await client.set_volume(1, 1, 20)
    await wait_for_writes(handler, 2)
    assert handler.sent[1] == REQUEST_C1_Z1


@pytest.mark.asyncio
async def test_unchanged_state_does_not_notify(client: RussoundRNETClient) -> None:
    """Unchanged state does not notify."""
    handler = handler_of(client)
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    for _ in range(2):
        task = asyncio.create_task(client.refresh_zone(1, 1))
        await asyncio.sleep(0.01)
        handler.feed(ZONE_REPLY_C1)
        await task
    assert updates == [RNETUpdate(RNETUpdateKind.ZONE, 1, 1)]


@pytest.mark.asyncio
async def test_polling_refreshes_watched_zones(client: RussoundRNETClient) -> None:
    """Polling refreshes watched zones."""
    handler = handler_of(client)
    client.watch_zones([(1, 1)])
    await client.start_polling(interval=60)
    await wait_for_writes(handler, 1)
    assert handler.sent[0] == REQUEST_C1_Z1
    await client.stop_polling()


@pytest.mark.asyncio
async def test_unregister_event_callbacks(client: RussoundRNETClient) -> None:
    """Unregister event callbacks."""
    handler = handler_of(client)
    seen: list[RNETEvent] = []

    async def on_event(_client: RussoundRNETClient, event: RNETEvent) -> None:
        seen.append(event)

    await client.register_event_callbacks(on_event)
    handler.feed(ZONE_POWER_EVENT)
    await asyncio.sleep(0.02)
    client.unregister_event_callbacks(on_event)
    handler.feed(ZONE_POWER_EVENT)
    await asyncio.sleep(0.02)
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_connection_loss_notifies(client: RussoundRNETClient) -> None:
    """Connection loss notifies."""
    handler = handler_of(client)
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    assert handler.reader is not None
    handler.reader.feed_eof()
    await asyncio.sleep(0.02)
    assert updates == [RNETUpdate(RNETUpdateKind.CONNECTION)]


# --- keypad text ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_display_text_all_keypads(client: RussoundRNETClient) -> None:
    """Display text all keypads."""
    handler = handler_of(client)
    await client.display_text("Hi There", flash_seconds=3, left_align=True)
    # spec 9.1 layout; payload as in the "Reading RNET" example (flash 300)
    assert handler.sent[0][:-2] == h(
        "F0 7F 00 00 00 00 70 00 02 01 01 00 00 00 01 00 10 00 01 2C 01 "
        "48 69 20 54 68 65 72 65 00 00 00 00 00"
    )


@pytest.mark.asyncio
async def test_display_text_zone_and_truncation(client: RussoundRNETClient) -> None:
    """Display text zone and truncation."""
    handler = handler_of(client)
    await client.display_text("Dinner is ready!", 2, 4)
    frame = p.decode(handler.sent[0])
    assert frame.target == p.DeviceId(1, 3, 0x7D)  # all keypads in zone
    data = p.parse_data_message(frame.body).data
    assert data == b"\x00\x00\x00Dinner is re\x00"


@pytest.mark.asyncio
async def test_display_source_text(client: RussoundRNETClient) -> None:
    """Display source text."""
    handler = handler_of(client)
    await client.display_source_text(3, "102.9MHz FM")
    # spec "Reading RNET" source descriptive text example, from our device ID
    assert handler.sent[0][:-2] == h(
        "F0 7F 00 79 00 00 70 00 02 01 01 00 00 00 01 00 10 00 12 00 00 "
        "31 30 32 2E 39 4D 48 7A 20 46 4D 00 00"
    )


@pytest.mark.asyncio
async def test_flash_time_needs_escaping(client: RussoundRNETClient) -> None:
    """Flash time needs escaping."""
    handler = handler_of(client)
    await client.display_text("x", flash_seconds=1.5)  # 150 = 0x96
    assert h("F1 69") in handler.sent[0]
    assert p.parse_data_message(p.decode(handler.sent[0]).body).data[1] == 0x96


@pytest.mark.parametrize(
    "kwargs",
    [{"controller": 1}, {"zone": 1}, {"flash_seconds": -1}, {"flash_seconds": 700}],
)
@pytest.mark.asyncio
async def test_display_text_validates(
    client: RussoundRNETClient, kwargs: dict[str, float]
) -> None:
    """Display text validates."""
    with pytest.raises(ValueError):
        await client.display_text("x", **kwargs)  # type: ignore[arg-type]


# --- tuner --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tuner_commands_match_spec(client: RussoundRNETClient) -> None:
    """Tuner commands match spec."""
    handler = handler_of(client)
    await client.tuner_tune_up(1)
    await client.tuner_seek(1)
    await client.tuner_select_preset(1, 3)
    # RNET Dual Tuner protocol examples for tuner 1 (source 1); the CAM6.6T
    # internal tuner uses the same messages at controller 1, zone 0x7D.
    assert handler.sent == [
        h("F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 2F 00 70 00 00 00 01 1D F7"),
        h("F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 1B 00 70 00 00 00 01 09 F7"),
        h("F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 16 00 70 00 00 00 01 04 F7"),
        h("F0 00 7D 00 00 00 70 05 02 01 00 02 01 00 03 00 70 00 00 00 01 71 F7"),
    ]


@pytest.mark.asyncio
async def test_tuner_on_other_controller_and_source(client: RussoundRNETClient) -> None:
    """Tuner on other controller and source."""
    handler = handler_of(client)
    await client.tuner_tune_down(2, source=2)
    frame = p.decode(handler.sent[0])
    assert frame.target == p.DeviceId(1, 0x7D, 1)
    assert frame.body[-3] == 1  # source index echoed in the event data


@pytest.mark.parametrize(
    ("call", "events"),
    [
        (("tuner_tune_frequency", "101.7"), [0x17, 0x01, 0x0A, 0x01, 0x07]),
        (("tuner_tune_frequency", "1230"), [0x17, 0x01, 0x02, 0x03, 0x0A]),
        (("tuner_set_band", TunerBand.AM), [0x4A]),
        (("tuner_set_band", "fm"), [0x49]),
        (("tuner_select_bank", 2), [0x15, 0x02]),
        (("tuner_save_preset", 6), [0x41]),
        (("tuner_preset_up",), [0x0E]),
        (("tuner_preset_down",), [0x0F]),
    ],
)
@pytest.mark.asyncio
async def test_tuner_event_ids(
    client: RussoundRNETClient, call: tuple[object, ...], events: list[int]
) -> None:
    """Tuner event ids."""
    handler = handler_of(client)
    name, *args = call
    await getattr(client, str(name))(1, *args)
    sent = [p.parse_event_message(p.decode(raw).body).event_id for raw in handler.sent]
    assert sent == events


@pytest.mark.parametrize(
    ("call"),
    [
        ("tuner_tune_frequency", "abc"),
        ("tuner_tune_frequency", "10170"),
        ("tuner_select_preset", 7),
        ("tuner_select_bank", 0),
        ("tuner_set_band", "sw"),
    ],
)
@pytest.mark.asyncio
async def test_tuner_validates(
    client: RussoundRNETClient, call: tuple[str, object]
) -> None:
    """Tuner validates."""
    with pytest.raises(ValueError):
        await getattr(client, call[0])(1, call[1])
    assert handler_of(client).sent == []


@pytest.mark.asyncio
async def test_tuner_text_is_tracked(client: RussoundRNETClient) -> None:
    """Tuner text is tracked."""
    handler = handler_of(client)
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    station = (
        "F0 7D 00 79 01 7D 00 00 02 01 01 02 01 01 00 00 01 00 11 00 10 00 00 "
        "20 39 39 2E 31 20 4D 48 7A 20 46 4D 00 00 06 F7"
    )
    handler.feed(station)  # captured: internal tuner on controller 2
    handler.feed(station)  # repeats don't notify again
    handler.feed(  # captured: satellite tuner multi-field channel name
        "F0 7D 00 79 00 7D 02 00 02 01 01 02 01 01 00 00 01 00 0E 00 22 07 1C "
        "33 34 3A 4C 69 74 68 69 75 6D 00 60 F7"
    )
    await asyncio.sleep(0.02)
    assert client.source_text == {(2, 1): "99.1 MHz FM"}
    assert client.source_fields == {(1, 3): {7: "34:Lithium"}}
    assert updates == [
        RNETUpdate(RNETUpdateKind.SOURCE_TEXT, 2, source=1),
        RNETUpdate(RNETUpdateKind.SOURCE_TEXT, 1, source=3),
    ]
    assert handler.sent == []  # broadcasts are not acknowledged


# --- controller configuration ---------------------------------------------------


def data_reply(
    controller: int, path: tuple[int, ...], data: bytes, n: int = 0, count: int = 1
) -> str:
    """A controller's Set Data reply to one of our requests."""
    body = [0x00, len(path), *path, n, 0, count, 0, len(data), 0, *data]
    return p.encode(
        p.DeviceId(0, 0, 0x70), p.DeviceId(controller, 0, 0x7F), p.MSG_SET_DATA, body
    ).hex()


CUSTOM_NAMES_C1 = [
    "Home Theater", "ChromeCast", "None", "Jackson BR", "Katie BR",
    "Master Bath", "AirTunes/BT", "Home Theater", "CustomName9", "CustomName10",
]  # fmt: skip


async def answer_requests(
    handler: FakeHandler, replies: dict[bytes, list[str]]
) -> None:
    """Answer each Request Data we send, keyed by its body."""
    answered = 0
    while True:
        await asyncio.sleep(0.002)
        for raw in handler.sent[answered:]:
            answered += 1
            frame = p.decode(raw)
            if frame.msg_type == p.MSG_REQUEST_DATA:
                for packet in replies.get(frame.body, []):
                    handler.feed(packet)


@pytest.mark.asyncio
async def test_get_custom_names(client: RussoundRNETClient) -> None:
    """Get custom names."""
    handler = handler_of(client)
    replies = {}
    for n, name in enumerate(CUSTOM_NAMES_C1):
        path = (4, 3, 0, n)
        # captured layout: 20 bytes, NUL-terminated, stale bytes, ends 84 66
        data = name.encode().ljust(18, b"\x00") + h("84 66")
        replies[bytes(p.request_body(path))] = [data_reply(0, path, data)]
    responder = asyncio.create_task(answer_requests(handler, replies))
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    try:
        assert await client.get_custom_names(1) == CUSTOM_NAMES_C1
    finally:
        responder.cancel()
    assert client.custom_names[1] == CUSTOM_NAMES_C1
    assert updates == [RNETUpdate(RNETUpdateKind.CUSTOM_NAMES, 1)]
    first = p.decode(handler.sent[0])
    assert first.body == h("04 04 03 00 00 00 00")


@pytest.mark.asyncio
async def test_custom_name_ignores_stale_bytes() -> None:
    """Custom name ignores stale bytes."""
    assert p.parse_custom_name(h("4E 6F 6E 65 00 74 75 6E 65 73 00 84 66")) == "None"


@pytest.mark.asyncio
async def test_multi_packet_reply_is_joined(client: RussoundRNETClient) -> None:
    """Multi packet reply is joined."""
    handler = handler_of(client)
    path = (4, 6)
    task = asyncio.create_task(client._request(0, path))
    await wait_for_writes(handler, 1)
    for n in (0, 2, 1, 3):  # out of order on purpose
        handler.feed(data_reply(0, path, bytes([n] * 3), n=n, count=4))
    message = await task
    assert message.data == h("00 00 00 01 01 01 02 02 02 03 03 03")
    await wait_for_writes(handler, 5)  # every packet is acknowledged
    assert all(raw[7] == p.MSG_HANDSHAKE for raw in handler.sent[1:])


@pytest.mark.asyncio
async def test_source_names_learned_from_keypad_displays(
    client: RussoundRNETClient,
) -> None:
    """Source names learned from keypad displays."""
    handler = handler_of(client)
    updates: list[RNETUpdate] = []
    await client.register_state_update_callbacks(collect(updates))
    # captured: controller 2 shows custom name 6 for source 3 and custom name 5
    # for source 2 on zone keypads
    handler.feed("F0 01 01 7D 01 00 7F 06 4E 02 00 00 05 57 F7")
    handler.feed("F0 01 00 7D 01 00 7F 06 4D 01 00 00 05 54 F7")
    # controller 1, source 1 named "Tuner 1" (index 57)
    handler.feed(
        p.encode(
            p.DeviceId(0, 0, 0x7D),
            p.DeviceId(0, 0, 0x7F),
            p.MSG_RENDERED_DISPLAY,
            [57, 0, 0, 0, p.RENDER_SOURCE_NAME],
        ).hex()
    )
    await asyncio.sleep(0.02)
    assert client.source_names == {
        (2, 3): "Custom Name 6",
        (2, 2): "Custom Name 5",
        (1, 1): "Tuner 1",
    }
    client.custom_names[2] = [f"Name {n}" for n in range(1, 11)]
    assert client.source_name(2, 3) == "Name 6"
    assert client.source_name(2, 4) is None
    assert updates == [
        RNETUpdate(RNETUpdateKind.SOURCE_NAME, 2, source=3),
        RNETUpdate(RNETUpdateKind.SOURCE_NAME, 2, source=2),
        RNETUpdate(RNETUpdateKind.SOURCE_NAME, 1, source=1),
    ]


def test_source_name_table() -> None:
    """Source name table."""
    assert len(p.SOURCE_NAMES) == p.CUSTOM_NAME_BASE
    assert p.SOURCE_NAMES[0] == "Aux 1"
    assert p.SOURCE_NAMES[47] == "Rock"
    assert p.SOURCE_NAMES[72] == "Source 8"


@pytest.mark.asyncio
async def test_source_names_from_live_capture(client: RussoundRNETClient) -> None:
    """Source names from live capture."""
    handler = handler_of(client)
    client.custom_names[1] = CUSTOM_NAMES_C1
    # captured from controller 1 (CAM6.6T) as zone 2 changed source
    handler.feed("F0 00 01 7D 00 00 7F 06 3C 00 00 00 05 41 F7")  # 60 = Tuner
    handler.feed("F0 00 01 7D 00 00 7F 06 4F 01 00 00 05 55 F7")  # custom 7
    handler.feed("F0 00 01 7D 00 00 7F 06 49 02 00 00 05 50 F7")  # custom 1
    # volume and key-name renders are not source names
    handler.feed("F0 00 01 7D 00 00 7F 06 0E 00 F1 6F 01 10 00 F7")
    handler.feed("F0 00 01 00 00 00 7F 06 27 00 46 00 09 79 F7")
    await asyncio.sleep(0.02)
    assert client.source_names == {
        (1, 1): "Tuner",
        (1, 2): "AirTunes/BT",
        (1, 3): "Home Theater",
    }


# --- configuration writes -------------------------------------------------------


def test_custom_name_keypad_message_matches_spec() -> None:
    """Custom name keypad message matches spec."""
    packet = p.encode(
        p.DeviceId(0x7F, 0, 0),
        p.THIRD_PARTY_ID,
        p.MSG_SET_DATA,
        p.custom_name_keypad_body(0, b"My Favorite"),
    )
    # "Reading RNET" tech tip, section 6 field breakdown. (The hex line above
    # that table is a copy of the display-text example and disagrees with it.)
    assert packet[:-2] == h(
        "F0 7F 00 00 00 00 70 00 03 04 01 00 04 04 03 00 00 00 00 01 00 0D 00 "
        "4D 79 20 46 61 76 6F 72 69 74 65 00 00"
    )
    p.decode(packet)


class FakeController:
    """Answers custom name reads and applies custom name writes."""

    def __init__(self, handler: FakeHandler, keep_old: bool = False) -> None:
        self.handler = handler
        self.keep_old = keep_old
        self.records = {
            n: name.encode().ljust(18, b"\x00") + h("84 66")
            for n, name in enumerate(CUSTOM_NAMES_C1)
        }

    async def run(self) -> None:
        seen = 0
        while True:
            await asyncio.sleep(0.002)
            for raw in self.handler.sent[seen:]:
                seen += 1
                frame = p.decode(raw)
                if frame.target != p.DeviceId(0, 0, 0x7F):
                    continue
                if frame.msg_type == p.MSG_REQUEST_DATA:
                    path = tuple(frame.body[1 : 1 + frame.body[0]])
                    self.handler.feed(data_reply(0, path, self.records[path[3]]))
                elif frame.msg_type == p.MSG_SET_DATA and not self.keep_old:
                    message = p.parse_data_message(frame.body)
                    self.records[message.target_path[3]] = message.data


@pytest.mark.asyncio
async def test_set_custom_name(client: RussoundRNETClient) -> None:
    """Set custom name."""
    handler = handler_of(client)
    controller = FakeController(handler)
    task = asyncio.create_task(controller.run())
    client.custom_names[1] = list(CUSTOM_NAMES_C1)
    try:
        await client.set_custom_name(1, 9, "Patio", update_keypads=True)
    finally:
        task.cancel()
    # trailing bytes preserved, name NUL padded
    assert controller.records[8] == b"Patio".ljust(18, b"\x00") + h("84 66")
    assert client.custom_names[1][8] == "Patio"
    write = next(
        p.decode(raw)
        for raw in handler.sent
        if p.decode(raw).msg_type == 0x00
        and p.decode(raw).target == p.DeviceId(0, 0, 0x7F)
    )
    assert write.body[:6] == h("04 04 03 00 08 00")
    keypads = p.decode(handler.sent[-1])
    assert keypads.target == p.DeviceId(0x7F, 0, 0)
    assert p.parse_data_message(keypads.body).data == b"Patio".ljust(13, b"\x00")


@pytest.mark.asyncio
async def test_set_custom_name_detects_rejected_write(
    client: RussoundRNETClient,
) -> None:
    """Set custom name detects rejected write."""
    controller = FakeController(handler_of(client), keep_old=True)
    task = asyncio.create_task(controller.run())
    try:
        with pytest.raises(RussoundError):
            await client.set_custom_name(1, 9, "Patio")
    finally:
        task.cancel()


@pytest.mark.parametrize(
    ("number", "name"),
    [(0, "x"), (11, "x"), (1, ""), (1, "Thirteen char"), (1, "Café")],
)
@pytest.mark.asyncio
async def test_set_custom_name_validates(
    client: RussoundRNETClient, number: int, name: str
) -> None:
    """Set custom name validates."""
    with pytest.raises((ValueError, UnicodeEncodeError)):
        await client.set_custom_name(1, number, name)
    assert handler_of(client).sent == []
