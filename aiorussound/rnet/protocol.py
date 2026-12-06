"""Low-level RNET framing: escaping, checksums, encoding and decoding.

Reference: Russound "RNET Protocol & Specifications" v1.00.04 (ACA, CAV, CAM,
CAA, CAS controllers), sections 4 and 11.

Wire format::

    F0 | target(3) | source(3) | type | body... | checksum | F7

Any body byte above 0x7F is sent as ``F1`` followed by the bitwise inverse of
the byte. The checksum is computed over the bytes as they appear on the wire
(escape characters included) and is ``(sum + count) & 0x7F``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from aiorussound.exceptions import RNETProtocolError
from aiorussound.util import calculate_checksum

START = 0xF0
END = 0xF7
INVERT = 0xF1

MSG_SET_DATA = 0x00
MSG_REQUEST_DATA = 0x01
MSG_HANDSHAKE = 0x02
MSG_EVENT = 0x05
MSG_RENDERED_DISPLAY = 0x06

HANDSHAKE_DATA = 0x02
HANDSHAKE_EVENT = 0x06

# Special device ID values (section 4.1.2).
CONTROLLER_ALL_KEYPADS = 0x7F
CONTROLLER_ALL_CONTROLLERS = 0x7E
CONTROLLER_ALL_DEVICES = 0x7D
ZONE_PERIPHERAL = 0x7D
KEYPAD_CONTROLLER = 0x7F
KEYPAD_ALL_ON_ZONE = 0x7D
KEYPAD_SOURCE_BROADCAST = 0x79
KEYPAD_THIRD_PARTY = 0x70

# Event IDs used by the client (sections 5, 6.2 and 8).
EVENT_ALL_ON_OFF = 0xDD
EVENT_ZONE_ON_OFF = 0xDC
EVENT_SET_VOLUME = 0xDE
EVENT_SELECT_SOURCE = 0xC1
EVENT_REMOTE_KEY_RELEASE = 0xBF
EVENT_DEVICE_RESTART = 0x0155
# Seen by the old Elve driver; not in the published spec.
EVENT_KEYPAD_SETUP = 0x05  # a keypad entered setup mode (timestamp = option)
EVENT_CONTROLLER_RESTART = 0xD4  # a controller restarted
EVENT_DO_NOT_DISTURB = 0xD5  # a zone's DND changed (timestamp bit 0 = on)

# Rendered display messages ("Reading RNET" tech tip, section 2).
RENDER_SOURCE_NAME = 0x05

# DISPLAYSTRINGS_sourceNames: the names a controller can give a source.
# Indexes 73-82 refer to the controller's ten custom names.
SOURCE_NAMES = (
    "Aux 1",
    "Aux 2",
    "Aux",
    "Blues",
    "Cable 1",
    "Cable 2",
    "Cable 3",
    "Cable",
    "CD Changer",
    "CD Changer 1",
    "CD Changer 2",
    "CD Changer 3",
    "CD Player",
    "CD Player 1",
    "CD Player 2",
    "CD Player 3",
    "Classical",
    "Computer",
    "Country",
    "Dance Music",
    "Digtl Cable",
    "DSS Receiver",
    "DSS 1",
    "DSS 2",
    "DSS 3",
    "DVD Changer",
    "DVD Changr 1",
    "DVD Changr 2",
    "DVD Changr 3",
    "DVD Player",
    "DVD Player 1",
    "DVD Player 2",
    "DVD Player 3",
    "Front Door",
    "IntrnetRadio",
    "Jazz",
    "Laser Disk",
    "Media Server",
    "Mini Disk",
    "Mood Music",
    "MorningMusic",
    "MP3",
    "Oldies",
    "Pop",
    "Rear Door",
    "Religious",
    "ReplayTV",
    "Rock",
    "Satellite",
    "Satellite 1",
    "Satellite 2",
    "Satellite 3",
    "Special",
    "Tape",
    "Tape 1",
    "Tape 2",
    "TIVO",
    "Tuner 1",
    "Tuner 2",
    "Tuner 3",
    "Tuner",
    "TV",
    "VCR",
    "VCR 1",
    "VCR 2",
    "Source 1",
    "Source 2",
    "Source 3",
    "Source 4",
    "Source 5",
    "Source 6",
    "Source 7",
    "Source 8",
)
CUSTOM_NAME_BASE = 73
CUSTOM_NAME_COUNT = 10
CUSTOM_NAME_LENGTH = 12
CUSTOM_NAME_RECORD_LENGTH = 20
CUSTOM_NAME_TEXT_LENGTH = 18


class DeviceId(NamedTuple):
    """An RNET device ID (all fields zero-based)."""

    controller: int
    zone: int
    keypad: int

    def __str__(self) -> str:
        return f"{self.controller:02X}.{self.zone:02X}.{self.keypad:02X}"


THIRD_PARTY_ID = DeviceId(0x00, 0x00, KEYPAD_THIRD_PARTY)


def escape(data: Iterable[int]) -> list[int]:
    """Escape body bytes above 0x7F using the invert character."""
    out: list[int] = []
    for value in data:
        if not 0 <= value <= 0xFF:
            raise ValueError(f"RNET byte out of range: {value}")
        if value > 0x7F:
            out.extend((INVERT, (~value) & 0xFF))
        else:
            out.append(value)
    return out


def unescape(data: Iterable[int]) -> list[int]:
    """Undo invert-character escaping."""
    out: list[int] = []
    invert_next = False
    for value in data:
        if invert_next:
            out.append((~value) & 0xFF)
            invert_next = False
        elif value == INVERT:
            invert_next = True
        else:
            out.append(value)
    if invert_next:
        raise RNETProtocolError("Packet ends with a dangling invert character")
    return out


def encode(
    target: DeviceId,
    source: DeviceId,
    msg_type: int,
    body: Iterable[int],
) -> bytes:
    """Build a complete, escaped RNET packet."""
    wire = [START, *escape([*target, *source, msg_type, *body])]
    return bytes([*wire, calculate_checksum(list(wire)), END])


@dataclass(frozen=True, slots=True)
class RNETFrame:
    """A decoded RNET packet."""

    target: DeviceId
    source: DeviceId
    msg_type: int
    body: bytes
    raw: bytes = field(repr=False, compare=False)


def decode(raw: bytes) -> RNETFrame:
    """Decode and validate one complete packet (``F0 ... F7``)."""
    if len(raw) < 10 or raw[0] != START or raw[-1] != END:
        raise RNETProtocolError(f"Not a complete RNET packet: {raw.hex(' ')}")
    wire = raw[:-2]
    checksum = raw[-2]
    expected = calculate_checksum(list(wire))
    if checksum != expected:
        raise RNETProtocolError(
            f"Bad checksum {checksum:02X} (expected {expected:02X}): {raw.hex(' ')}"
        )
    data = unescape(wire[1:])
    if len(data) < 7:
        raise RNETProtocolError(f"RNET packet too short: {raw.hex(' ')}")
    return RNETFrame(
        target=DeviceId(*data[0:3]),
        source=DeviceId(*data[3:6]),
        msg_type=data[6],
        body=bytes(data[7:]),
        raw=bytes(raw),
    )


def build_ack(frame: RNETFrame, handshake_type: int = HANDSHAKE_DATA) -> bytes:
    """Build the handshake a receiver sends back for ``frame``.

    Russound keypads answer a controller's Set Data message with
    ``02 02`` (data handshake) and high-priority events with ``02 06``.
    """
    return encode(frame.source, frame.target, MSG_HANDSHAKE, [handshake_type])


class FrameReader:
    """Incrementally split a byte stream into raw packets."""

    def __init__(self, max_length: int = 512) -> None:
        self._buffer = bytearray()
        self._in_packet = False
        self._max_length = max_length

    def feed(self, data: bytes) -> list[bytes]:
        """Feed bytes and return any complete packets found."""
        packets: list[bytes] = []
        for value in data:
            if value == START:
                # A new start always resynchronises, dropping a partial packet.
                self._buffer = bytearray([value])
                self._in_packet = True
                continue
            if not self._in_packet:
                continue
            self._buffer.append(value)
            if value == END:
                packets.append(bytes(self._buffer))
                self._buffer = bytearray()
                self._in_packet = False
            elif len(self._buffer) > self._max_length:
                self._buffer = bytearray()
                self._in_packet = False
        return packets


@dataclass(frozen=True, slots=True)
class DataMessage:
    """The body of a Set Data message (type 0x00)."""

    target_path: tuple[int, ...]
    source_path: tuple[int, ...]
    packet_number: int
    packet_count: int
    data: bytes


def parse_data_message(body: bytes) -> DataMessage:
    """Parse the body of a Set Data message."""
    try:
        pos = 0
        target_len = body[pos]
        target_path = tuple(body[pos + 1 : pos + 1 + target_len])
        pos += 1 + target_len
        source_len = body[pos]
        source_path = tuple(body[pos + 1 : pos + 1 + source_len])
        pos += 1 + source_len
        packet_number = body[pos] | (body[pos + 1] << 8)
        packet_count = body[pos + 2] | (body[pos + 3] << 8)
        length = body[pos + 4] | (body[pos + 5] << 8)
        pos += 6
    except IndexError as err:
        raise RNETProtocolError(f"Truncated data message: {body.hex(' ')}") from err
    data = body[pos : pos + length]
    if len(data) != length:
        raise RNETProtocolError(f"Truncated data payload: {body.hex(' ')}")
    return DataMessage(target_path, source_path, packet_number, packet_count, data)


@dataclass(frozen=True, slots=True)
class EventMessage:
    """The body of an Event message (type 0x05)."""

    target_path: tuple[int, ...]
    source_path: tuple[int, ...]
    event_id: int
    timestamp: int
    data: int
    priority: int


def parse_event_message(body: bytes) -> EventMessage:
    """Parse the body of an Event message."""
    try:
        pos = 0
        target_len = body[pos]
        target_path = tuple(body[pos + 1 : pos + 1 + target_len])
        pos += 1 + target_len
        source_len = body[pos]
        source_path = tuple(body[pos + 1 : pos + 1 + source_len])
        pos += 1 + source_len
        event_id = body[pos] | (body[pos + 1] << 8)
        timestamp = body[pos + 2] | (body[pos + 3] << 8)
        data = body[pos + 4] | (body[pos + 5] << 8)
        priority = body[pos + 6]
    except IndexError as err:
        raise RNETProtocolError(f"Truncated event message: {body.hex(' ')}") from err
    return EventMessage(target_path, source_path, event_id, timestamp, data, priority)


def event_body(
    path: Iterable[int],
    event_id: int,
    timestamp: int = 0,
    data: int = 0,
    priority: int = 1,
    source_path: Iterable[int] = (),
) -> list[int]:
    """Build an Event message body (before escaping)."""
    target = list(path)
    src = list(source_path)
    return [
        len(target),
        *target,
        len(src),
        *src,
        event_id & 0xFF,
        (event_id >> 8) & 0xFF,
        timestamp & 0xFF,
        (timestamp >> 8) & 0xFF,
        data & 0xFF,
        (data >> 8) & 0xFF,
        priority,
    ]


def request_body(path: Iterable[int]) -> list[int]:
    """Build a Request Data message body."""
    target = list(path)
    return [len(target), *target, 0x00, 0x00]


def set_data_body(path: Iterable[int], data: Iterable[int]) -> list[int]:
    """Build a single-packet Set Data message body."""
    target = list(path)
    payload = list(data)
    return [
        len(target),
        *target,
        0x00,  # no source path
        0x00,
        0x00,  # packet number
        0x01,
        0x00,  # packet count
        len(payload) & 0xFF,
        len(payload) >> 8,
        *payload,
    ]


DISPLAY_TEXT_LENGTH = 12
DISPLAY_SOURCE_BROADCAST = 0x10
DISPLAY_MULTI_FIELD = 0x20


def display_text_body(text: str, first_byte: int, flash_time: int) -> list[int]:
    """Build the Set Data body for a keypad text message (spec section 9).

    ``first_byte`` is the alignment (0 = centered, 1 = left) or, for source
    broadcasts, ``0x10 | source_index``. ``flash_time`` is in 10 ms units
    (0 = show until replaced). Text is ASCII, cut to 12 characters and
    NUL-terminated.
    """
    if not 0 <= flash_time <= 0xFFFF:
        raise ValueError("flash_time must be 0..65535 (10 ms units)")
    encoded = text.encode("ascii", errors="replace")[:DISPLAY_TEXT_LENGTH]
    payload = [
        first_byte,
        flash_time & 0xFF,
        flash_time >> 8,
        *encoded.ljust(DISPLAY_TEXT_LENGTH + 1, b"\x00"),
    ]
    return set_data_body((0x01, 0x01), payload)


def parse_display_text(data: bytes) -> tuple[int, str]:
    """Split keypad text message data into (first byte, text)."""
    if len(data) < 4:
        raise RNETProtocolError("Display text message too short")
    text = data[3:].split(b"\x00", 1)[0]
    return data[0], text.decode("ascii", errors="replace").strip()


def parse_source_text(data: bytes) -> tuple[int, int, int | None, str] | None:
    """Parse a source broadcast display payload sent by tuners.

    Returns ``(display_type, source_index, field_id, text)`` or ``None`` when
    the payload is not source text. ``field_id`` is only set for multi-field
    messages (satellite tuners: channel name, artist, ...).
    """
    if len(data) < 3:
        return None
    display_type = data[0] & 0xF0
    source_index = data[0] & 0x0F
    if display_type == DISPLAY_SOURCE_BROADCAST:
        field_id = None
    elif display_type == DISPLAY_MULTI_FIELD:
        field_id = data[1] & 0x7F
    else:
        return None
    text = data[3:].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    return display_type, source_index, field_id, text


@dataclass(frozen=True, slots=True)
class RenderedDisplay:
    """A rendered display message (type 0x06) sent to keypads."""

    value: int  # 16-bit value; for source names: low = name index, high = source
    flash_time: int
    render_type: int


def parse_rendered_display(body: bytes) -> RenderedDisplay:
    """Parse the body of a rendered display message."""
    if len(body) < 5:
        raise RNETProtocolError(f"Truncated rendered display: {body.hex(' ')}")
    return RenderedDisplay(
        value=body[0] | (body[1] << 8),
        flash_time=body[2] | (body[3] << 8),
        render_type=body[4],
    )


def parse_custom_name(data: bytes) -> str:
    """Decode a custom name: ASCII up to the first NUL (later bytes are stale)."""
    return data.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def custom_name_record(name: bytes, current: bytes) -> list[int]:
    """Build a 20-byte custom name record, keeping the current trailing bytes.

    Records read from a CAM 6.6 hold up to 18 bytes of NUL-padded text followed
    by two bytes of unknown meaning; those are written back as they were.
    """
    if len(current) != CUSTOM_NAME_RECORD_LENGTH:
        raise RNETProtocolError(
            f"Unexpected custom name record length {len(current)}: {current.hex(' ')}"
        )
    text = name[:CUSTOM_NAME_LENGTH].ljust(CUSTOM_NAME_TEXT_LENGTH, b"\x00")
    return [*text, *current[CUSTOM_NAME_TEXT_LENGTH:]]


def custom_name_keypad_body(index: int, name: bytes) -> list[int]:
    """Body of the custom name message a root controller sends to all keypads.

    From the "Reading RNET" tech tip, section 6: target path 4.1.n, source
    path 4.3.0.n, 13 bytes of NUL-padded text.
    """
    text = list(name[:CUSTOM_NAME_LENGTH].ljust(CUSTOM_NAME_LENGTH + 1, b"\x00"))
    return [
        0x03,
        0x04,
        0x01,
        index,
        0x04,
        0x04,
        0x03,
        0x00,
        index,
        0x00,
        0x00,
        0x01,
        0x00,
        len(text),
        0x00,
        *text,
    ]


# Multi-field display IDs sent by satellite tuners (from the Elve driver).
FIELD_TITLE = 0x01
FIELD_ARTIST = 0x02
FIELD_GENRE = 0x03
FIELD_CHANNEL_NUMBER = 0x06
FIELD_CHANNEL = 0x07  # "number:name", or just the name
FIELD_ARTIST_ALT = 0x0D
FIELD_TITLE_ALT = 0x0E
