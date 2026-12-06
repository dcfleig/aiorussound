"""Asynchronous Python client for Russound RNET.

Covers the RNET controllers (CAM 6.6, CAV 6.6, CAA66, CAS44), including linked
multi-controller systems. Controller, zone and source numbers in this API are
1-based.

A background reader decodes every packet on the bus (undoing ``0xF1``
escapes and checking checksums), acknowledges each Set Data reply addressed
to us, and hands replies to the request waiting for them. Without the
acknowledgement the controller re-sends its reply and stalls the bus for
about 2.5 seconds (spec section 11).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable, Sequence

from aiorussound.connection import RussoundConnectionHandler
from aiorussound.const import (
    MAX_RNET_CONTROLLERS,
    MAX_RNET_SOURCES,
    MAX_RNET_ZONES,
    RNET_SEND_INTERVAL,
    RNET_TIMEOUT,
)
from aiorussound.exceptions import RNETTimeoutError, RussoundError
from aiorussound.rnet import protocol as p
from aiorussound.rnet.models import PartyMode, RNETZoneInfo
from aiorussound.util import hex_dump

_LOGGER = logging.getLogger(__package__)

DEFAULT_SOURCES = (1, 2, 3, 4, 5, 6)  # a CAM 6.6 has six sources

# Keypad events (section 6.1).
KEYPAD_SETUP = 0x64
KEYPAD_PREVIOUS = 0x67
KEYPAD_NEXT = 0x68
KEYPAD_PLUS = 0x69
KEYPAD_MINUS = 0x6A
KEYPAD_SOURCE = 0x6B
KEYPAD_POWER = 0x6C
KEYPAD_STOP = 0x6D
KEYPAD_PAUSE = 0x6E
KEYPAD_FAVORITE_1 = 0x6F
KEYPAD_FAVORITE_2 = 0x70
KEYPAD_PLAY = 0x73
KEYPAD_VOLUME_UP = 0x7F
KEYPAD_VOLUME_DOWN = 0x80

# Remote control key codes (section 6.2).
REMOTE_MUTE = 0x0D

# Zone parameter numbers used in Set Data paths (section 8).
PARAM_BASS = 0x00
PARAM_TREBLE = 0x01
PARAM_LOUDNESS = 0x02
PARAM_BALANCE = 0x03
PARAM_TURN_ON_VOLUME = 0x04
PARAM_DO_NOT_DISTURB = 0x06
PARAM_PARTY_MODE = 0x07

# Step events for zone parameters (spec 8.4.1-8.11.1).
STEP_PLUS = KEYPAD_PLUS
STEP_MINUS = KEYPAD_MINUS


class RussoundRNETClient:
    """Manages the RNET connection to one or more linked Russound controllers."""

    def __init__(
        self,
        connection_handler: RussoundConnectionHandler,
        mca_compatibility: bool = False,
        *,
        request_timeout: float = RNET_TIMEOUT,
        send_interval: float = RNET_SEND_INTERVAL,
    ) -> None:
        """Initialize the client with a TCP or serial connection handler."""
        self.connection_handler = connection_handler
        self.mca_compatibility = mca_compatibility
        self.request_timeout = request_timeout
        self.send_interval = send_interval

        self._pending: dict[
            tuple[int, tuple[int, ...]], asyncio.Future[p.DataMessage]
        ] = {}
        self._send_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._last_send = 0.0
        self._reader_task: asyncio.Task[None] | None = None
        # RNET never reports mute, so this is our best guess per
        # (controller, zone). Correct it here if a zone was muted elsewhere.
        self.muted: dict[tuple[int, int], bool] = {}

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    async def connect(self, announce: bool = True) -> None:
        """Connect and start the background reader.

        When ``announce`` is set, a Device Restart event is sent first: the
        spec requires at least one event before zone data can be read or set
        (sections 2 and 5).
        """
        if self.is_connected:
            return
        await self.disconnect()
        await self.connection_handler.connect()
        self._reader_task = asyncio.create_task(self._reader_loop(), name="rnet_reader")
        if announce:
            await self._send_event(
                p.DeviceId(0x00, 0x00, p.KEYPAD_CONTROLLER),
                0x00,
                path=(0x02, 0x00),
                event_id=p.EVENT_DEVICE_RESTART,
                timestamp=0x0003,
                data=0x0035,
            )

    async def disconnect(self) -> None:
        """Disconnect from the RNET device."""
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        self._fail_pending(RussoundError("RNET connection closed"))

        if self.connection_handler.writer is not None:
            self.connection_handler.writer.close()
            with contextlib.suppress(Exception):
                await self.connection_handler.writer.wait_closed()
            self.connection_handler.writer = None
        self.connection_handler.reader = None

    @property
    def is_connected(self) -> bool:
        """Check if the RNET connection is connected."""
        return bool(
            self.connection_handler.reader is not None
            and self.connection_handler.writer is not None
            and not self.connection_handler.writer.is_closing()
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def _reader_loop(self) -> None:
        reader = self.connection_handler.reader
        if reader is None:
            raise RussoundError("RNET reader is not connected")
        frames = p.FrameReader()
        try:
            while True:
                chunk = await reader.read(256)
                if not chunk:
                    raise ConnectionError("RNET connection closed by peer")
                for raw in frames.feed(chunk):
                    try:
                        frame = p.decode(raw)
                    except p.RNETProtocolError as err:
                        _LOGGER.debug("Dropping RNET packet: %s", err)
                        continue
                    await self._handle_frame(frame)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("RNET connection lost: %s", err)
            self._fail_pending(RussoundError(f"RNET connection lost: {err}"))

    async def _handle_frame(self, frame: p.RNETFrame) -> None:
        _LOGGER.debug(
            "RNET recv %s -> %s type %02X: %s",
            frame.source,
            frame.target,
            frame.msg_type,
            hex_dump(frame.raw),
        )
        if (
            self._is_for_us(frame)
            and frame.msg_type == p.MSG_SET_DATA
            and frame.source.keypad == p.KEYPAD_CONTROLLER
        ):
            # Acknowledge first so the controller does not re-send.
            await self._write(p.build_ack(frame, p.HANDSHAKE_DATA))
            self._resolve_pending(frame)

    @staticmethod
    def _is_for_us(frame: p.RNETFrame) -> bool:
        return (
            frame.target.keypad == p.KEYPAD_THIRD_PARTY
            and frame.target.controller == 0x00
        )

    def _resolve_pending(self, frame: p.RNETFrame) -> None:
        try:
            message = p.parse_data_message(frame.body)
        except p.RNETProtocolError as err:
            _LOGGER.debug("Ignoring reply: %s", err)
            return
        # Replies carry the requested path as their *source* path.
        key = (frame.source.controller, message.source_path)
        future = self._pending.get(key)
        if future is not None and not future.done():
            future.set_result(message)

    def _fail_pending(self, err: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(err)
        self._pending.clear()

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def _write(self, packet: bytes) -> None:
        """Write a packet, keeping the recommended gap between messages."""
        async with self._send_lock:
            loop = asyncio.get_running_loop()
            wait = self._last_send + self.send_interval - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            _LOGGER.debug("RNET send: %s", hex_dump(packet))
            await self.connection_handler.write(packet)
            self._last_send = loop.time()

    @staticmethod
    def _sender(zone_index: int = 0) -> p.DeviceId:
        return p.DeviceId(0x00, zone_index, p.KEYPAD_THIRD_PARTY)

    async def _send_event(
        self,
        target: p.DeviceId,
        source_zone: int,
        *,
        path: Iterable[int],
        event_id: int,
        timestamp: int = 0,
        data: int = 0,
        priority: int = 1,
    ) -> None:
        body = p.event_body(path, event_id, timestamp, data, priority)
        await self._write(
            p.encode(target, self._sender(source_zone), p.MSG_EVENT, body)
        )

    async def _request(
        self, controller_index: int, path: tuple[int, ...]
    ) -> p.DataMessage:
        """Send a Request Data message and wait for the controller's reply."""
        target = p.DeviceId(controller_index, 0x00, p.KEYPAD_CONTROLLER)
        packet = p.encode(
            target, self._sender(), p.MSG_REQUEST_DATA, p.request_body(path)
        )
        key = (controller_index, path)
        loop = asyncio.get_running_loop()
        async with self._request_lock:
            for attempt in range(2):
                future: asyncio.Future[p.DataMessage] = loop.create_future()
                self._pending[key] = future
                try:
                    await self._write(packet)
                    return await asyncio.wait_for(future, self.request_timeout)
                except TimeoutError:
                    _LOGGER.debug("RNET request %s timed out (try %s)", path, attempt)
                finally:
                    if self._pending.get(key) is future:
                        del self._pending[key]
        raise RNETTimeoutError(
            f"No reply from controller {controller_index + 1} for path {path}"
        )

    # ------------------------------------------------------------------
    # Zone commands
    # ------------------------------------------------------------------

    async def get_all_zone_info(self, controller: int, zone: int) -> RNETZoneInfo:
        """Request all available states for a zone."""
        c, z = self._validate_controller_zone(controller, zone)
        message = await self._request(c, (0x02, 0x00, z, 0x07))
        return RNETZoneInfo.from_data(message.data)

    async def set_zone_power(self, controller: int, zone: int, power: bool) -> None:
        """Turn a zone on or off."""
        c, z = self._validate_controller_zone(controller, zone)
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z if self.mca_compatibility else 0x00,
            path=(0x02, 0x00),
            event_id=p.EVENT_ZONE_ON_OFF,
            timestamp=0x01 if power else 0x00,
            data=z,
        )

    async def set_volume(self, controller: int, zone: int, volume: int) -> None:
        """Set volume (0–50; keypads display twice this value)."""
        c, z = self._validate_controller_zone(controller, zone)
        if not 0 <= volume <= 50:
            raise ValueError("Volume must be 0–50")
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z if self.mca_compatibility else 0x00,
            path=(0x02, 0x00),
            event_id=p.EVENT_SET_VOLUME,
            timestamp=volume,
            data=z,
        )

    async def select_source(self, controller: int, zone: int, source: int) -> None:
        """Select source (1-based)."""
        c, z = self._validate_controller_zone(controller, zone)
        if not 1 <= source <= MAX_RNET_SOURCES:
            raise ValueError(f"Source must be 1–{MAX_RNET_SOURCES}")
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z,
            path=(0x00, 0x00),
            event_id=p.EVENT_SELECT_SOURCE,
            data=source - 1,
        )

    async def set_all_zones_power(self, power: bool) -> None:
        """Turn all zones (that allow it) on or off on every controller."""
        await self._send_event(
            p.DeviceId(p.CONTROLLER_ALL_CONTROLLERS, 0x00, p.KEYPAD_CONTROLLER),
            0x00,
            path=(0x02, 0x00),
            event_id=p.EVENT_ALL_ON_OFF,
            timestamp=0x01 if power else 0x00,
        )

    async def send_keypad_event(self, controller: int, zone: int, key: int) -> None:
        """Send a keypad button event (section 6.1) as if pressed in the zone."""
        c, z = self._validate_controller_zone(controller, zone)
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z,
            path=(0x02, 0x00),
            event_id=key,
        )

    async def send_remote_key(self, controller: int, zone: int, key: int) -> None:
        """Send a remote-control key code (section 6.2) for a zone."""
        c, z = self._validate_controller_zone(controller, zone)
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z,
            path=(0x02, 0x00),
            event_id=p.EVENT_REMOTE_KEY_RELEASE,
            data=key,
        )

    async def toggle_mute(self, controller: int, zone: int) -> None:
        """Toggle mute for a zone. RNET does not report mute state."""
        await self.send_remote_key(controller, zone, REMOTE_MUTE)
        key = (controller, zone)
        self.muted[key] = not self.muted.get(key, False)

    async def volume_up(self, controller: int, zone: int) -> None:
        """Step the zone volume up."""
        await self.send_keypad_event(controller, zone, KEYPAD_VOLUME_UP)

    async def volume_down(self, controller: int, zone: int) -> None:
        """Step the zone volume down."""
        await self.send_keypad_event(controller, zone, KEYPAD_VOLUME_DOWN)

    async def set_bass(self, controller: int, zone: int, bass: int) -> None:
        """Set bass, -10..+10."""
        await self._set_zone_data(controller, zone, PARAM_BASS, _tone(bass))

    async def set_treble(self, controller: int, zone: int, treble: int) -> None:
        """Set treble, -10..+10."""
        await self._set_zone_data(controller, zone, PARAM_TREBLE, _tone(treble))

    async def set_balance(self, controller: int, zone: int, balance: int) -> None:
        """Set balance, -10 (left) .. 0 (center) .. +10 (right)."""
        await self._set_zone_data(controller, zone, PARAM_BALANCE, _tone(balance))

    async def set_loudness(self, controller: int, zone: int, loudness: bool) -> None:
        """Turn loudness on or off."""
        await self._set_zone_data(controller, zone, PARAM_LOUDNESS, int(loudness))

    async def set_turn_on_volume(self, controller: int, zone: int, volume: int) -> None:
        """Set the zone's turn-on volume (0–50)."""
        if not 0 <= volume <= 50:
            raise ValueError("Volume must be 0–50")
        await self._set_zone_data(controller, zone, PARAM_TURN_ON_VOLUME, volume)

    async def set_do_not_disturb(self, controller: int, zone: int, dnd: bool) -> None:
        """Turn Do Not Disturb on or off."""
        await self._set_zone_data(controller, zone, PARAM_DO_NOT_DISTURB, int(dnd))

    async def set_party_mode(
        self, controller: int, zone: int, mode: PartyMode | str
    ) -> None:
        """Set party mode to off, on or master."""
        value = {PartyMode.OFF: 0, PartyMode.ON: 1, PartyMode.MASTER: 2}[
            PartyMode(mode)
        ]
        await self._set_zone_data(controller, zone, PARAM_PARTY_MODE, value)

    # Steps and toggles ---------------------------------------------------

    async def bass_up(self, controller: int, zone: int) -> None:
        """Raise bass one step."""
        await self._step_zone_param(controller, zone, PARAM_BASS, STEP_PLUS)

    async def bass_down(self, controller: int, zone: int) -> None:
        """Lower bass one step."""
        await self._step_zone_param(controller, zone, PARAM_BASS, STEP_MINUS)

    async def treble_up(self, controller: int, zone: int) -> None:
        """Raise treble one step."""
        await self._step_zone_param(controller, zone, PARAM_TREBLE, STEP_PLUS)

    async def treble_down(self, controller: int, zone: int) -> None:
        """Lower treble one step."""
        await self._step_zone_param(controller, zone, PARAM_TREBLE, STEP_MINUS)

    async def balance_left(self, controller: int, zone: int) -> None:
        """Move balance one step left."""
        # spec 8.7.1: Plus = more left
        await self._step_zone_param(controller, zone, PARAM_BALANCE, STEP_PLUS)

    async def balance_right(self, controller: int, zone: int) -> None:
        """Move balance one step right."""
        await self._step_zone_param(controller, zone, PARAM_BALANCE, STEP_MINUS)

    async def turn_on_volume_up(self, controller: int, zone: int) -> None:
        """Raise the turn-on volume one step."""
        await self._step_zone_param(controller, zone, PARAM_TURN_ON_VOLUME, STEP_PLUS)

    async def turn_on_volume_down(self, controller: int, zone: int) -> None:
        """Lower the turn-on volume one step."""
        await self._step_zone_param(controller, zone, PARAM_TURN_ON_VOLUME, STEP_MINUS)

    async def toggle_loudness(self, controller: int, zone: int) -> None:
        """Turn loudness on if off, off if on."""
        await self._step_zone_param(controller, zone, PARAM_LOUDNESS, STEP_PLUS)

    async def toggle_do_not_disturb(self, controller: int, zone: int) -> None:
        """Turn Do Not Disturb on if off, off if on."""
        await self._step_zone_param(controller, zone, PARAM_DO_NOT_DISTURB, STEP_PLUS)

    async def toggle_power(self, controller: int, zone: int) -> None:
        """Press the zone's keypad Power button (turns it on if off, off if on)."""
        await self.send_keypad_event(controller, zone, KEYPAD_POWER)

    async def next_source(
        self, controller: int, zone: int, sources: Sequence[int] = DEFAULT_SOURCES
    ) -> int:
        """Select the source after the current one, wrapping around.

        ``sources`` lists the sources to step through, in order. Returns the
        source selected.
        """
        return await self._step_source(controller, zone, sources, 1)

    async def previous_source(
        self, controller: int, zone: int, sources: Sequence[int] = DEFAULT_SOURCES
    ) -> int:
        """Select the source before the current one, wrapping around."""
        return await self._step_source(controller, zone, sources, -1)

    async def _step_source(
        self, controller: int, zone: int, sources: Sequence[int], step: int
    ) -> int:
        if not sources:
            raise ValueError("sources must not be empty")
        info = await self.get_all_zone_info(controller, zone)
        if info.source in sources:
            index = (list(sources).index(info.source) + step) % len(sources)
        else:
            index = 0
        await self.select_source(controller, zone, sources[index])
        return sources[index]

    async def _step_zone_param(
        self, controller: int, zone: int, param: int, button: int
    ) -> None:
        """Send a Plus/Minus event for one zone parameter (spec 8.4.1-8.11.1)."""
        c, z = self._validate_controller_zone(controller, zone)
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z if self.mca_compatibility else 0x00,
            path=(0x02, 0x00, z, 0x00, param),
            event_id=button,
            data=param + 1,
        )

    # Mute (assumed state) -------------------------------------------------

    def is_muted(self, controller: int, zone: int) -> bool:
        """Whether we believe the zone is muted.

        RNET has no mute state to read, so this only knows about mutes sent
        through this client. It starts as False.
        """
        return self.muted.get((controller, zone), False)

    async def set_mute(self, controller: int, zone: int, mute: bool) -> None:
        """Mute or unmute a zone.

        Sends the mute toggle only when the assumed state differs.
        """
        self._validate_controller_zone(controller, zone)
        if self.is_muted(controller, zone) != mute:
            await self.toggle_mute(controller, zone)

    async def set_mute_all(self, mute: bool, zones: Iterable[tuple[int, int]]) -> None:
        """Mute or unmute each (controller, zone) pair."""
        for controller, zone in zones:
            await self.set_mute(controller, zone, mute)

    async def _set_zone_data(
        self, controller: int, zone: int, param: int, value: int
    ) -> None:
        """Send a Set Data message for one zone parameter (sections 8.4-8.11)."""
        c, z = self._validate_controller_zone(controller, zone)
        body = p.set_data_body((0x02, 0x00, z, 0x00, param), [value])
        await self._write(
            p.encode(
                p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
                self._sender(z if self.mca_compatibility else 0x00),
                p.MSG_SET_DATA,
                body,
            )
        )

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_controller(controller: int) -> int:
        if not 1 <= controller <= MAX_RNET_CONTROLLERS:
            raise ValueError(
                f"controller must be in [1, {MAX_RNET_CONTROLLERS}], got {controller}"
            )
        return controller - 1

    @classmethod
    def _validate_controller_zone(cls, controller: int, zone: int) -> tuple[int, int]:
        """Validate the controller and zone and return zero-based indexes."""
        c = cls._validate_controller(controller)
        if not 1 <= zone <= MAX_RNET_ZONES:
            raise ValueError(f"zone must be in [1, {MAX_RNET_ZONES}], got {zone}")
        return c, zone - 1


def _tone(value: int) -> int:
    if not -10 <= value <= 10:
        raise ValueError("Value must be -10..+10")
    return value + 10
