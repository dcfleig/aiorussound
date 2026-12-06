"""Asynchronous Python client for Russound RNET.

Covers the RNET controllers (CAM 6.6, CAV 6.6, CAA66, CAS44), including linked
multi-controller systems. Controller, zone and source numbers in this API are
1-based.

A background reader decodes every packet on the bus (undoing ``0xF1``
escapes and checking checksums), acknowledges each Set Data reply addressed
to us, and hands replies to the request waiting for them. Without the
acknowledgement the controller re-sends its reply and stalls the bus for
about 2.5 seconds (spec section 11).

The serial port of a controller sees all traffic on the RNET bus. The client
publishes it in three ways:

* :meth:`RussoundRNETClient.register_event_callbacks` - decoded events such as
  keypad button presses and zone power changes;
* :meth:`RussoundRNETClient.register_state_update_callbacks` - zone state
  changes. Zones passed to :meth:`RussoundRNETClient.watch_zones` are
  re-read whenever bus traffic shows they changed (and optionally polled),
  and the latest state is kept in ``RussoundRNETClient.zones``;
* :meth:`RussoundRNETClient.add_frame_listener` - every raw decoded packet.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

from aiorussound.connection import RussoundConnectionHandler
from aiorussound.const import (
    MAX_RNET_CONTROLLERS,
    MAX_RNET_SOURCES,
    MAX_RNET_ZONES,
    RNET_DISCOVERY_TIMEOUT,
    RNET_REFRESH_DELAY,
    RNET_SEND_INTERVAL,
    RNET_TIMEOUT,
)
from aiorussound.exceptions import RNETTimeoutError, RussoundError
from aiorussound.rnet import protocol as p
from aiorussound.rnet.models import (
    BackgroundColor,
    PartyMode,
    RNETDiscovery,
    RNETEvent,
    RNETEventKind,
    RNETUpdate,
    RNETUpdateKind,
    RNETZoneInfo,
    SatelliteInfo,
    TunerBand,
)
from aiorussound.util import hex_dump

_LOGGER = logging.getLogger(__package__)

# Indexes into SOURCE_NAMES that mean a tuner ("Satellite*", "Tuner*").
TUNER_SOURCE_NAMES = frozenset((48, 49, 50, 51, 57, 58, 59, 60))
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

# Tuner event IDs (RNET Dual Tuner protocol; shared by the CAM6.6T tuner).
TUNER_DIGITS = {
    "0": 0x0A,
    "1": 0x01,
    "2": 0x02,
    "3": 0x03,
    "4": 0x04,
    "5": 0x05,
    "6": 0x06,
    "7": 0x07,
    "8": 0x08,
    "9": 0x09,
}
TUNER_PRESET_UP = 0x0E
TUNER_PRESET_DOWN = 0x0F
TUNER_STEREO_MONO_TOGGLE = 0x13
TUNER_LOCAL_DISTANT_TOGGLE = 0x14
TUNER_DIRECT_BANK = 0x15
TUNER_DIRECT_PRESET = 0x16
TUNER_DIRECT_TUNE = 0x17
TUNER_AM_FM_TOGGLE = 0x1A
TUNER_SEEK = 0x1B
TUNER_BANK_UP = 0x29
TUNER_BANK_DOWN = 0x2A
TUNER_TUNE_UP = 0x2F
TUNER_TUNE_DOWN = 0x30
TUNER_STEREO = 0x33
TUNER_MONO = 0x34
TUNER_POWER_ON = 0x3A
TUNER_POWER_OFF = 0x3B
TUNER_SAVE_PRESET_1 = 0x3C
TUNER_LOCAL = 0x42
TUNER_DISTANT = 0x43
TUNER_SCAN = 0x46
TUNER_FM = 0x49
TUNER_AM = 0x4A
# Satellite (XM/Sirius) tuners.
TUNER_CATEGORY_SELECT = 0x4D
TUNER_CATEGORY_UP = 0x54
TUNER_CATEGORY_DOWN = 0x55
TUNER_CATEGORY_CHANNEL_UP = 0x58
TUNER_CATEGORY_CHANNEL_DOWN = 0x59

# Zone parameter numbers used in Set Data paths (section 8).
PARAM_BASS = 0x00
PARAM_TREBLE = 0x01
PARAM_LOUDNESS = 0x02
PARAM_BALANCE = 0x03
PARAM_TURN_ON_VOLUME = 0x04
PARAM_BACKGROUND_COLOR = 0x05
PARAM_DO_NOT_DISTURB = 0x06
PARAM_PARTY_MODE = 0x07

# Step events for zone parameters (spec 8.4.1-8.11.1).
STEP_PLUS = KEYPAD_PLUS
STEP_MINUS = KEYPAD_MINUS


StateCallback = Callable[["RussoundRNETClient", RNETUpdate], Awaitable[None]]
EventCallback = Callable[["RussoundRNETClient", RNETEvent], Awaitable[None]]
FrameCallback = Callable[[p.RNETFrame], None]


# Controller events about one zone, sent to that zone's keypads.
_ZONE_EVENTS = {
    p.EVENT_DO_NOT_DISTURB: RNETEventKind.DO_NOT_DISTURB,
    p.EVENT_KEYPAD_SETUP: RNETEventKind.KEYPAD_SETUP,
}


class RussoundRNETClient:
    """Manages the RNET connection to one or more linked Russound controllers."""

    def __init__(
        self,
        connection_handler: RussoundConnectionHandler,
        mca_compatibility: bool = False,
        *,
        request_timeout: float = RNET_TIMEOUT,
        send_interval: float = RNET_SEND_INTERVAL,
        refresh_delay: float = RNET_REFRESH_DELAY,
    ) -> None:
        """Initialize the client with a TCP or serial connection handler."""
        self.connection_handler = connection_handler
        self.mca_compatibility = mca_compatibility
        self.request_timeout = request_timeout
        self.send_interval = send_interval
        self.refresh_delay = refresh_delay

        # Latest zone state, keyed by 1-based (controller, zone).
        self.zones: dict[tuple[int, int], RNETZoneInfo] = {}
        # Last text shown on each zone's keypads, keyed like ``zones``.
        self.zone_text: dict[tuple[int, int], str] = {}
        # Latest text broadcast by tuners, keyed by 1-based (controller, source).
        self.source_text: dict[tuple[int, int], str] = {}
        self.source_fields: dict[tuple[int, int], dict[int, str]] = {}
        # Satellite tuner now-playing info, keyed like ``source_fields``.
        self.satellite: dict[tuple[int, int], SatelliteInfo] = {}
        # Controller configuration, keyed by 1-based controller.
        self.custom_names: dict[int, list[str]] = {}
        # Source name indexes learned from keypad display traffic,
        # keyed by 1-based (controller, source).
        self._source_name_index: dict[tuple[int, int], int] = {}
        self._partial: dict[tuple[int, tuple[int, ...]], dict[int, bytes]] = {}

        self._watched: set[tuple[int, int]] = set()
        self._state_update_callbacks: list[StateCallback] = []
        self._event_callbacks: list[EventCallback] = []
        self._frame_listeners: list[FrameCallback] = []
        self._poll_task: asyncio.Task[None] | None = None
        self._refresh_timers: dict[tuple[int, int], asyncio.TimerHandle] = {}
        self._background: set[asyncio.Task[None]] = set()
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
        await self.stop_polling()
        for timer in self._refresh_timers.values():
            timer.cancel()
        self._refresh_timers.clear()
        for task in list(self._background):
            task.cancel()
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
            await self._notify_state(RNETUpdate(RNETUpdateKind.CONNECTION))

    async def _handle_frame(self, frame: p.RNETFrame) -> None:
        _LOGGER.debug(
            "RNET recv %s -> %s type %02X: %s",
            frame.source,
            frame.target,
            frame.msg_type,
            hex_dump(frame.raw),
        )
        for listener in list(self._frame_listeners):
            try:
                listener(frame)
            except Exception:
                _LOGGER.exception("RNET frame listener failed")

        if self._is_for_us(frame):
            if (
                frame.msg_type == p.MSG_SET_DATA
                and frame.source.keypad == p.KEYPAD_CONTROLLER
            ):
                # Acknowledge first so the controller does not re-send.
                await self._write(p.build_ack(frame, p.HANDSHAKE_DATA))
                self._resolve_pending(frame)
            return

        if (
            frame.target.keypad == p.KEYPAD_SOURCE_BROADCAST
            and frame.msg_type == p.MSG_SET_DATA
        ):
            await self._handle_source_text(frame)
            return

        if (
            frame.msg_type == p.MSG_RENDERED_DISPLAY
            and frame.source.keypad == p.KEYPAD_CONTROLLER
        ):
            await self._handle_rendered_display(frame)

        if frame.msg_type == p.MSG_SET_DATA:
            await self._handle_display_text(frame)
        if frame.msg_type == p.MSG_EVENT:
            event = self._decode_event(frame)
            if event is not None:
                self._apply_event(event)
                await self._notify_event(event)
        self._track_zone_activity(frame)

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
        if future is None or future.done():
            return
        if message.packet_count > 1:
            # Long values arrive as several packets; each one is acknowledged
            # and the data is joined once all have arrived.
            parts = self._partial.setdefault(key, {})
            parts[message.packet_number] = message.data
            if len(parts) < message.packet_count:
                return
            del self._partial[key]
            message = p.DataMessage(
                message.target_path,
                message.source_path,
                0,
                message.packet_count,
                b"".join(parts[n] for n in sorted(parts)),
            )
        future.set_result(message)

    def _fail_pending(self, err: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(err)
        self._pending.clear()

    async def _handle_source_text(self, frame: p.RNETFrame) -> None:
        try:
            message = p.parse_data_message(frame.body)
        except p.RNETProtocolError:
            return
        parsed = p.parse_source_text(message.data)
        if parsed is None:
            return
        _, source_index, field_id, text = parsed
        key = (frame.source.controller + 1, source_index + 1)
        if field_id is None:
            if self.source_text.get(key) == text:
                return
            self.source_text[key] = text
        else:
            fields = self.source_fields.setdefault(key, {})
            if fields.get(field_id) == text:
                return
            fields[field_id] = text
            _update_satellite(
                self.satellite.setdefault(key, SatelliteInfo()), field_id, text
            )
        await self._notify_state(
            RNETUpdate(RNETUpdateKind.SOURCE_TEXT, key[0], source=key[1])
        )
        # Zones on this source show the same text on their keypads.
        for (controller, zone), info in list(self.zones.items()):
            if controller == key[0] and info.power and info.source == key[1]:
                await self._set_zone_text(controller, zone, text)

    async def _handle_rendered_display(self, frame: p.RNETFrame) -> None:
        """Learn source names from the controller's keypad display updates."""
        try:
            display = p.parse_rendered_display(frame.body)
        except p.RNETProtocolError:
            return
        if display.render_type != p.RENDER_SOURCE_NAME:
            return
        key = (frame.source.controller + 1, (display.value >> 8) + 1)
        index = display.value & 0xFF
        if self._source_name_index.get(key) == index:
            return
        self._source_name_index[key] = index
        await self._notify_state(
            RNETUpdate(RNETUpdateKind.SOURCE_NAME, key[0], source=key[1])
        )

    @staticmethod
    def _decode_event(frame: p.RNETFrame) -> RNETEvent | None:
        try:
            message = p.parse_event_message(frame.body)
        except p.RNETProtocolError:
            return None
        src, dst = frame.source, frame.target
        if (
            src.keypad < p.KEYPAD_THIRD_PARTY
            and src.controller < MAX_RNET_CONTROLLERS
            and src.zone < MAX_RNET_ZONES
        ):
            # Sent by a keypad: the zone is the keypad's own zone.
            controller, zone = src.controller + 1, src.zone + 1
            if message.event_id == p.EVENT_KEYPAD_SETUP:
                kind, key = RNETEventKind.KEYPAD_SETUP, None
            elif message.event_id == p.EVENT_REMOTE_KEY_RELEASE:
                kind, key = RNETEventKind.REMOTE_KEY, message.data
            elif message.event_id <= 0xFF:
                kind, key = RNETEventKind.KEYPAD_KEY, message.event_id
            else:
                kind, key = RNETEventKind.OTHER, None
        elif src.keypad == p.KEYPAD_CONTROLLER:
            key = None
            if message.event_id == p.EVENT_ALL_ON_OFF:
                kind, controller, zone = RNETEventKind.ALL_ZONES_POWER, 0, 0
            elif (
                message.event_id == p.EVENT_ZONE_ON_OFF
                and dst.controller < MAX_RNET_CONTROLLERS
                and dst.zone < MAX_RNET_ZONES
            ):
                kind = RNETEventKind.ZONE_POWER
                controller, zone = dst.controller + 1, dst.zone + 1
            elif message.event_id == p.EVENT_CONTROLLER_RESTART:
                kind = RNETEventKind.CONTROLLER_RESTART
                controller, zone = src.controller + 1, 0
            elif message.event_id in _ZONE_EVENTS and (
                dst.controller < MAX_RNET_CONTROLLERS and dst.zone < MAX_RNET_ZONES
            ):
                kind = _ZONE_EVENTS[message.event_id]
                controller, zone = dst.controller + 1, dst.zone + 1
            else:
                kind, controller, zone = RNETEventKind.OTHER, src.controller + 1, 0
        else:
            return None
        value = message.timestamp
        if kind is RNETEventKind.DO_NOT_DISTURB:
            value &= 0x01
        return RNETEvent(
            kind=kind,
            controller=controller,
            zone=zone,
            event_id=message.event_id,
            key=key,
            value=value,
            data=message.data,
        )

    def _apply_event(self, event: RNETEvent) -> None:
        """Keep assumed state in step with what the bus shows."""
        key = (event.controller, event.zone)
        if event.kind is RNETEventKind.ZONE_POWER:
            # Turning a zone on or off clears its mute.
            self.muted.pop(key, None)
        elif event.kind is RNETEventKind.ALL_ZONES_POWER:
            self.muted.clear()
        elif event.kind is RNETEventKind.REMOTE_KEY and event.key == REMOTE_MUTE:
            self.muted[key] = not self.muted.get(key, False)
        elif event.kind is RNETEventKind.CONTROLLER_RESTART:
            for muted_key in [k for k in self.muted if k[0] == event.controller]:
                del self.muted[muted_key]
            for controller, zone in self.watched_zones:
                if controller == event.controller:
                    self._schedule_refresh(controller, zone)

    def _track_zone_activity(self, frame: p.RNETFrame) -> None:
        """Refresh watched zones that bus traffic shows may have changed."""
        src, dst = frame.source, frame.target
        if (
            src.keypad == p.KEYPAD_CONTROLLER
            and dst.controller < MAX_RNET_CONTROLLERS
            and dst.zone < MAX_RNET_ZONES
            and dst.keypad != p.KEYPAD_THIRD_PARTY
        ):
            # A controller updating a zone's keypads (display, power, ...).
            self._schedule_refresh(dst.controller + 1, dst.zone + 1)
        elif (
            src.keypad < p.KEYPAD_THIRD_PARTY
            and src.controller < MAX_RNET_CONTROLLERS
            and src.zone < MAX_RNET_ZONES
            and dst.keypad == p.KEYPAD_CONTROLLER
            and frame.msg_type == p.MSG_EVENT
        ):
            # A keypad sending a button press to its controller.
            self._schedule_refresh(src.controller + 1, src.zone + 1)
        elif (
            dst.controller == p.CONTROLLER_ALL_CONTROLLERS
            and frame.msg_type == p.MSG_EVENT
        ):
            with contextlib.suppress(p.RNETProtocolError):
                event = p.parse_event_message(frame.body)
                if event.event_id == p.EVENT_ALL_ON_OFF:
                    for controller, zone in self.watched_zones:
                        self._schedule_refresh(controller, zone)

    # ------------------------------------------------------------------
    # Publishing: callbacks, watched zones and polling
    # ------------------------------------------------------------------

    async def register_state_update_callbacks(self, callback: StateCallback) -> None:
        """Register state update callback.

        The callback is awaited as ``callback(client, update)`` when a zone's
        state or the connection changes.
        """
        self._state_update_callbacks.append(callback)

    def unregister_state_update_callbacks(self, callback: StateCallback) -> None:
        """Unregister state update callback."""
        if callback in self._state_update_callbacks:
            self._state_update_callbacks.remove(callback)

    def clear_state_update_callbacks(self) -> None:
        """Clear state update callbacks."""
        self._state_update_callbacks.clear()

    async def register_event_callbacks(self, callback: EventCallback) -> None:
        """Register event callback.

        The callback is awaited as ``callback(client, event)`` for each event
        seen on the bus.
        """
        self._event_callbacks.append(callback)

    def unregister_event_callbacks(self, callback: EventCallback) -> None:
        """Unregister event callback."""
        if callback in self._event_callbacks:
            self._event_callbacks.remove(callback)

    def clear_event_callbacks(self) -> None:
        """Clear event callbacks."""
        self._event_callbacks.clear()

    def add_frame_listener(self, listener: FrameCallback) -> None:
        """Receive every decoded packet on the bus (for tracing/debugging)."""
        self._frame_listeners.append(listener)

    def remove_frame_listener(self, listener: FrameCallback) -> None:
        """Stop receiving decoded packets."""
        if listener in self._frame_listeners:
            self._frame_listeners.remove(listener)

    def watch_zones(self, zones: Iterable[tuple[int, int]]) -> None:
        """Keep these 1-based (controller, zone) pairs up to date."""
        for controller, zone in zones:
            self._validate_controller_zone(controller, zone)
            self._watched.add((controller, zone))

    @property
    def watched_zones(self) -> list[tuple[int, int]]:
        """Watched zones in sorted order."""
        return sorted(self._watched)

    async def refresh_zone(self, controller: int, zone: int) -> RNETZoneInfo:
        """Read a zone's state, store it in ``zones`` and notify on change."""
        info = await self.get_all_zone_info(controller, zone)
        key = (controller, zone)
        if self.zones.get(key) != info:
            self.zones[key] = info
            await self._notify_state(RNETUpdate(RNETUpdateKind.ZONE, *key))
        return info

    async def refresh_all(self) -> None:
        """Refresh every watched zone."""
        for controller, zone in self.watched_zones:
            await self.refresh_zone(controller, zone)

    async def start_polling(self, interval: float = 30.0) -> None:
        """Also refresh all watched zones every ``interval`` seconds."""
        await self.stop_polling()
        self._poll_task = asyncio.create_task(
            self._poll_loop(interval), name="rnet_poll"
        )

    async def stop_polling(self) -> None:
        """Stop periodic polling."""
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

    async def _poll_loop(self, interval: float) -> None:
        while True:
            for controller, zone in self.watched_zones:
                try:
                    await self.refresh_zone(controller, zone)
                except RussoundError as err:
                    _LOGGER.debug(
                        "Polling controller %s zone %s failed: %s",
                        controller,
                        zone,
                        err,
                    )
            await asyncio.sleep(interval)

    def _schedule_refresh(self, controller: int, zone: int) -> None:
        """Refresh a watched zone soon, collapsing bursts into one request."""
        key = (controller, zone)
        if key not in self._watched:
            return
        if (timer := self._refresh_timers.pop(key, None)) is not None:
            timer.cancel()
        loop = asyncio.get_running_loop()
        self._refresh_timers[key] = loop.call_later(
            self.refresh_delay, self._start_refresh, key
        )

    def _start_refresh(self, key: tuple[int, int]) -> None:
        self._refresh_timers.pop(key, None)
        task = asyncio.create_task(self._safe_refresh(*key))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _safe_refresh(self, controller: int, zone: int) -> None:
        try:
            await self.refresh_zone(controller, zone)
        except RussoundError as err:
            _LOGGER.debug(
                "Refreshing controller %s zone %s failed: %s", controller, zone, err
            )

    async def _notify_state(self, update: RNETUpdate) -> None:
        """Call state update callbacks."""
        await self._do_callbacks(self._state_update_callbacks, update)

    async def _notify_event(self, event: RNETEvent) -> None:
        """Call event callbacks."""
        await self._do_callbacks(self._event_callbacks, event)

    async def _do_callbacks(
        self,
        callbacks: Sequence[Callable[[RussoundRNETClient, Any], Awaitable[None]]],
        arg: RNETUpdate | RNETEvent,
    ) -> None:
        if not callbacks:
            return
        results = await asyncio.gather(
            *(callback(self, arg) for callback in list(callbacks)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.error("RNET callback failed", exc_info=result)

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
        self,
        controller_index: int,
        path: tuple[int, ...],
        *,
        timeout: float | None = None,
        tries: int = 2,
    ) -> p.DataMessage:
        """Send a Request Data message and wait for the controller's reply."""
        target = p.DeviceId(controller_index, 0x00, p.KEYPAD_CONTROLLER)
        packet = p.encode(
            target, self._sender(), p.MSG_REQUEST_DATA, p.request_body(path)
        )
        key = (controller_index, path)
        loop = asyncio.get_running_loop()
        async with self._request_lock:
            for attempt in range(tries):
                future: asyncio.Future[p.DataMessage] = loop.create_future()
                self._pending[key] = future
                try:
                    await self._write(packet)
                    return await asyncio.wait_for(
                        future, timeout or self.request_timeout
                    )
                except TimeoutError:
                    _LOGGER.debug("RNET request %s timed out (try %s)", path, attempt)
                finally:
                    if self._pending.get(key) is future:
                        del self._pending[key]
                    self._partial.pop(key, None)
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
        self._schedule_refresh(controller, zone)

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
        self._schedule_refresh(controller, zone)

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
        self._schedule_refresh(controller, zone)

    async def set_all_zones_power(self, power: bool) -> None:
        """Turn all zones (that allow it) on or off on every controller."""
        await self._send_event(
            p.DeviceId(p.CONTROLLER_ALL_CONTROLLERS, 0x00, p.KEYPAD_CONTROLLER),
            0x00,
            path=(0x02, 0x00),
            event_id=p.EVENT_ALL_ON_OFF,
            timestamp=0x01 if power else 0x00,
        )
        for controller, zone in self.watched_zones:
            self._schedule_refresh(controller, zone)

    async def send_keypad_event(self, controller: int, zone: int, key: int) -> None:
        """Send a keypad button event (section 6.1) as if pressed in the zone."""
        c, z = self._validate_controller_zone(controller, zone)
        await self._send_event(
            p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
            z,
            path=(0x02, 0x00),
            event_id=key,
        )
        self._schedule_refresh(controller, zone)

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
        self._schedule_refresh(controller, zone)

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
        self._schedule_refresh(controller, zone)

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
        self._schedule_refresh(controller, zone)

    # ------------------------------------------------------------------
    # Keypad text display (section 9)
    # ------------------------------------------------------------------

    async def display_text(
        self,
        text: str,
        controller: int | None = None,
        zone: int | None = None,
        *,
        flash_seconds: float = 0,
        left_align: bool = False,
    ) -> None:
        """Show text on keypads.

        With ``controller`` and ``zone`` the text goes to that zone's keypads,
        otherwise to every keypad in the system. ``flash_seconds`` limits how
        long it shows (0 keeps it until the display changes). Keypads show 12
        ASCII characters; longer text is cut.
        """
        if (controller is None) != (zone is None):
            raise ValueError("Pass both controller and zone, or neither")
        if controller is not None and zone is not None:
            c, z = self._validate_controller_zone(controller, zone)
            target = p.DeviceId(c, z, p.KEYPAD_ALL_ON_ZONE)
            zones = [(controller, zone)]
        else:
            target = p.DeviceId(p.CONTROLLER_ALL_KEYPADS, 0x00, 0x00)
            zones = sorted({*self._watched, *self.zones, *self.zone_text})
        body = p.display_text_body(
            text, 0x01 if left_align else 0x00, _flash_time(flash_seconds)
        )
        await self._write(p.encode(target, self._sender(), p.MSG_SET_DATA, body))
        shown = text.encode("ascii", errors="replace")[: p.DISPLAY_TEXT_LENGTH]
        for key in zones:
            await self._set_zone_text(*key, shown.decode("ascii").strip())

    async def display_source_text(
        self, source: int, text: str, *, flash_seconds: float = 0
    ) -> None:
        """Show text on the keypads of every zone listening to ``source``.

        This is the "source descriptive text" message tuners use for the
        station name; use it for e.g. the current track on a source.
        """
        if not 1 <= source <= MAX_RNET_SOURCES:
            raise ValueError(f"Source must be 1–{MAX_RNET_SOURCES}")
        body = p.display_text_body(
            text,
            p.DISPLAY_SOURCE_BROADCAST | (source - 1),
            _flash_time(flash_seconds),
        )
        await self._write(
            p.encode(
                p.DeviceId(p.CONTROLLER_ALL_KEYPADS, 0x00, p.KEYPAD_SOURCE_BROADCAST),
                self._sender(),
                p.MSG_SET_DATA,
                body,
            )
        )
        shown = text.encode("ascii", errors="replace")[: p.DISPLAY_TEXT_LENGTH]
        for key, info in list(self.zones.items()):
            if info.power and info.source == source:
                await self._set_zone_text(*key, shown.decode("ascii").strip())

    async def set_background_color(
        self, controller: int, zone: int, color: BackgroundColor | str
    ) -> None:
        """Set the zone's keypad backlight to off, amber or green (spec 8.9)."""
        value = {
            BackgroundColor.OFF: 0,
            BackgroundColor.AMBER: 1,
            BackgroundColor.GREEN: 2,
        }[BackgroundColor(color)]
        await self._set_zone_data(controller, zone, PARAM_BACKGROUND_COLOR, value)

    async def toggle_background_color(self, controller: int, zone: int) -> None:
        """Step the zone's keypad backlight through off, amber and green."""
        await self._step_zone_param(controller, zone, PARAM_BACKGROUND_COLOR, STEP_PLUS)

    async def _handle_display_text(self, frame: p.RNETFrame) -> None:
        """Remember text a controller or device sends to a zone's keypads."""
        dst = frame.target
        if not (dst.controller < MAX_RNET_CONTROLLERS and dst.zone < MAX_RNET_ZONES):
            return
        try:
            message = p.parse_data_message(frame.body)
            if message.target_path != (0x01, 0x01):
                return
            first, text = p.parse_display_text(message.data)
        except p.RNETProtocolError:
            return
        if first & 0xF0 == 0:  # direct text, not a source broadcast
            await self._set_zone_text(dst.controller + 1, dst.zone + 1, text)

    async def _set_zone_text(self, controller: int, zone: int, text: str) -> None:
        key = (controller, zone)
        if self.zone_text.get(key) != text:
            self.zone_text[key] = text
            await self._notify_state(RNETUpdate(RNETUpdateKind.ZONE_TEXT, *key))

    # ------------------------------------------------------------------
    # Internal tuner (CAM6.6T) and other RNET peripheral tuners
    # ------------------------------------------------------------------

    async def tuner_command(
        self, controller: int, event_id: int, source: int = 1
    ) -> None:
        """Send a tuner event to the peripheral tuner at ``controller``/``source``.

        A CAM6.6T's internal tuner is always source 1 on that controller.
        """
        c = self._validate_controller(controller)
        if not 1 <= source <= MAX_RNET_SOURCES:
            raise ValueError(f"Source must be 1–{MAX_RNET_SOURCES}")
        s = source - 1
        await self._write(
            p.encode(
                p.DeviceId(c, p.ZONE_PERIPHERAL, s),
                self._sender(),
                p.MSG_EVENT,
                [
                    0x02,
                    0x01,
                    0x00,
                    0x02,
                    0x01,
                    0x00,
                    event_id,
                    0x00,
                    p.KEYPAD_THIRD_PARTY,  # where the tuner sends display replies
                    0x00,
                    s,
                    0x00,
                    0x01,
                ],
            )
        )

    async def tuner_tune_up(self, controller: int, source: int = 1) -> None:
        """Tune up one step."""
        await self.tuner_command(controller, TUNER_TUNE_UP, source)

    async def tuner_tune_down(self, controller: int, source: int = 1) -> None:
        """Tune down one step."""
        await self.tuner_command(controller, TUNER_TUNE_DOWN, source)

    async def tuner_seek(self, controller: int, source: int = 1) -> None:
        """Seek to the next station."""
        await self.tuner_command(controller, TUNER_SEEK, source)

    async def tuner_preset_up(self, controller: int, source: int = 1) -> None:
        """Next preset in the current bank."""
        await self.tuner_command(controller, TUNER_PRESET_UP, source)

    async def tuner_preset_down(self, controller: int, source: int = 1) -> None:
        """Previous preset in the current bank."""
        await self.tuner_command(controller, TUNER_PRESET_DOWN, source)

    async def tuner_select_preset(
        self, controller: int, preset: int, source: int = 1
    ) -> None:
        """Recall preset 1–6 in the current bank."""
        if not 1 <= preset <= 6:
            raise ValueError("Preset must be 1–6")
        await self.tuner_command(controller, TUNER_DIRECT_PRESET, source)
        await self.tuner_command(controller, TUNER_DIGITS[str(preset)], source)

    async def tuner_select_bank(
        self, controller: int, bank: int, source: int = 1
    ) -> None:
        """Select preset bank 1–6."""
        if not 1 <= bank <= 6:
            raise ValueError("Bank must be 1–6")
        await self.tuner_command(controller, TUNER_DIRECT_BANK, source)
        await self.tuner_command(controller, TUNER_DIGITS[str(bank)], source)

    async def tuner_save_preset(
        self, controller: int, preset: int, source: int = 1
    ) -> None:
        """Save the current station as preset 1–6 in the current bank."""
        if not 1 <= preset <= 6:
            raise ValueError("Preset must be 1–6")
        await self.tuner_command(controller, TUNER_SAVE_PRESET_1 + preset - 1, source)

    async def tuner_set_band(
        self, controller: int, band: TunerBand | str, source: int = 1
    ) -> None:
        """Switch to AM or FM."""
        event = TUNER_AM if TunerBand(band) is TunerBand.AM else TUNER_FM
        await self.tuner_command(controller, event, source)

    async def tuner_tune_frequency(
        self, controller: int, frequency: str, source: int = 1
    ) -> None:
        """Tune directly, e.g. ``"101.7"`` (FM) or ``"1230"`` (AM).

        The tuner picks AM or FM from the digits entered (up to four).
        """
        digits = frequency.replace(".", "").strip()
        if not digits.isdigit() or not 1 <= len(digits) <= 4:
            raise ValueError(f"Invalid frequency: {frequency!r}")
        await self.tuner_command(controller, TUNER_DIRECT_TUNE, source)
        for digit in digits:
            await self.tuner_command(controller, TUNER_DIGITS[digit], source)

    async def tuner_toggle_band(self, controller: int, source: int = 1) -> None:
        """Switch between AM and FM."""
        await self.tuner_command(controller, TUNER_AM_FM_TOGGLE, source)

    async def tuner_scan(self, controller: int, source: int = 1) -> None:
        """Scan: stop briefly on each station found, then move on."""
        await self.tuner_command(controller, TUNER_SCAN, source)

    async def tuner_set_power(
        self, controller: int, power: bool, source: int = 1
    ) -> None:
        """Turn the tuner on or off."""
        event = TUNER_POWER_ON if power else TUNER_POWER_OFF
        await self.tuner_command(controller, event, source)

    async def tuner_set_stereo(
        self, controller: int, stereo: bool, source: int = 1
    ) -> None:
        """Receive FM in stereo (True) or mono (False)."""
        await self.tuner_command(
            controller, TUNER_STEREO if stereo else TUNER_MONO, source
        )

    async def tuner_toggle_stereo(self, controller: int, source: int = 1) -> None:
        """Switch between stereo and mono."""
        await self.tuner_command(controller, TUNER_STEREO_MONO_TOGGLE, source)

    async def tuner_set_local(
        self, controller: int, local: bool, source: int = 1
    ) -> None:
        """Seek only strong local stations (True) or distant ones too (False)."""
        await self.tuner_command(
            controller, TUNER_LOCAL if local else TUNER_DISTANT, source
        )

    async def tuner_toggle_local(self, controller: int, source: int = 1) -> None:
        """Switch between local and distant seek sensitivity."""
        await self.tuner_command(controller, TUNER_LOCAL_DISTANT_TOGGLE, source)

    # ------------------------------------------------------------------
    # Controller configuration
    # ------------------------------------------------------------------

    async def get_custom_names(self, controller: int) -> list[str]:
        """Read the controller's ten custom names (System Configuration 4.3.0.n).

        Custom names are what installers use to name sources (e.g.
        "ChromeCast"). They are cached in ``custom_names``.
        """
        c = self._validate_controller(controller)
        names = []
        for n in range(p.CUSTOM_NAME_COUNT):
            message = await self._request(c, (0x04, 0x03, 0x00, n))
            names.append(p.parse_custom_name(message.data))
        if self.custom_names.get(controller) != names:
            self.custom_names[controller] = names
            await self._notify_state(
                RNETUpdate(RNETUpdateKind.CUSTOM_NAMES, controller)
            )
        return names

    async def set_custom_name(
        self,
        controller: int,
        number: int,
        name: str,
        *,
        update_keypads: bool = False,
    ) -> None:
        """Change custom name ``number`` (1-10) on a controller.

        The 20-byte record is read first so the bytes after the name are
        written back unchanged, and it is read again afterwards to confirm the
        change. Keypads load custom names from the root controller at power-up;
        with ``update_keypads`` the new name is also sent to every keypad now,
        using the message layout from the "Reading RNET" tech tip (untested).

        This changes the controller's configuration. RNET does not document
        it; it mirrors the record layout a read-only probe found on CAM 6.6.
        """
        c = self._validate_controller(controller)
        if not 1 <= number <= p.CUSTOM_NAME_COUNT:
            raise ValueError(f"Custom name number must be 1–{p.CUSTOM_NAME_COUNT}")
        encoded = name.encode("ascii")
        if not 1 <= len(encoded) <= p.CUSTOM_NAME_LENGTH:
            raise ValueError(
                f"Custom name must be 1–{p.CUSTOM_NAME_LENGTH} ASCII characters"
            )
        path = (0x04, 0x03, 0x00, number - 1)
        current = (await self._request(c, path)).data
        record = p.custom_name_record(encoded, current)
        await self._write(
            p.encode(
                p.DeviceId(c, 0x00, p.KEYPAD_CONTROLLER),
                self._sender(),
                p.MSG_SET_DATA,
                p.set_data_body(path, record),
            )
        )
        written = p.parse_custom_name((await self._request(c, path)).data)
        if written != name.strip():
            raise RussoundError(
                f"Controller {controller} kept custom name {number} as {written!r}"
            )
        if update_keypads:
            await self._write(
                p.encode(
                    p.DeviceId(p.CONTROLLER_ALL_KEYPADS, 0x00, 0x00),
                    self._sender(),
                    p.MSG_SET_DATA,
                    p.custom_name_keypad_body(number - 1, encoded),
                )
            )
        names = self.custom_names.get(controller)
        if names is not None:
            names[number - 1] = written
            await self._notify_state(
                RNETUpdate(RNETUpdateKind.CUSTOM_NAMES, controller)
            )

    def source_name(self, controller: int, source: int) -> str | None:
        """Name of a source, once the controller has shown it on a keypad.

        RNET has no documented request for source names, so they are learned
        from the display updates a controller sends when a zone turns on or
        changes source. Custom names resolve once :meth:`get_custom_names`
        has been read for that controller.
        """
        index = self._source_name_index.get((controller, source))
        if index is None:
            return None
        if index < len(p.SOURCE_NAMES):
            return p.SOURCE_NAMES[index]
        custom = index - p.CUSTOM_NAME_BASE
        if 0 <= custom < p.CUSTOM_NAME_COUNT:
            names = self.custom_names.get(controller)
            if names is not None:
                return names[custom]
            return f"Custom Name {custom + 1}"
        return None

    @property
    def source_names(self) -> dict[tuple[int, int], str]:
        """All learned source names, keyed by 1-based (controller, source)."""
        names = {key: self.source_name(*key) for key in self._source_name_index}
        return {key: name for key, name in names.items() if name is not None}

    @property
    def tuners(self) -> list[tuple[int, int]]:
        """Sources known to be tuners, as 1-based (controller, source).

        A source counts as a tuner once it has broadcast station text, or a
        keypad has shown it with a "Tuner" or "Satellite" name.
        """
        found = {*self.source_text, *self.source_fields}
        found.update(
            key
            for key, index in self._source_name_index.items()
            if index in TUNER_SOURCE_NAMES
        )
        return sorted(found)

    async def discover(
        self,
        *,
        timeout: float = RNET_DISCOVERY_TIMEOUT,
        max_zones: int = MAX_RNET_ZONES,
        watch: bool = True,
    ) -> RNETDiscovery:
        """Find the controllers and zones that answer, and the known tuners.

        Each controller is probed by reading its zone 1; zones are found by
        reading each zone of the controllers that answered. Zone states are
        stored in ``zones``, and with ``watch`` the zones are watched.
        Tuners are those listed by :attr:`tuners` (seen on the bus so far).
        A CAM 6.6 has six zones; pass ``max_zones=6`` to skip zones 7 and 8.
        """
        if not 1 <= max_zones <= MAX_RNET_ZONES:
            raise ValueError(f"max_zones must be 1–{MAX_RNET_ZONES}")
        result = RNETDiscovery()
        for controller in range(1, MAX_RNET_CONTROLLERS + 1):
            for zone in range(1, max_zones + 1):
                try:
                    message = await self._request(
                        controller - 1,
                        (0x02, 0x00, zone - 1, 0x07),
                        timeout=timeout,
                        tries=1,
                    )
                except RNETTimeoutError:
                    if zone == 1:
                        break  # no controller here
                    continue
                if zone == 1:
                    result.controllers.append(controller)
                key = (controller, zone)
                result.zones.append(key)
                info = RNETZoneInfo.from_data(message.data)
                if self.zones.get(key) != info:
                    self.zones[key] = info
                    await self._notify_state(RNETUpdate(RNETUpdateKind.ZONE, *key))
        if watch:
            self.watch_zones(result.zones)
        result.tuners = self.tuners
        return result

    # ------------------------------------------------------------------
    # Satellite (XM/Sirius) tuners
    # ------------------------------------------------------------------

    async def satellite_category_up(self, controller: int, source: int) -> None:
        """Next category."""
        await self.tuner_command(controller, TUNER_CATEGORY_UP, source)

    async def satellite_category_down(self, controller: int, source: int) -> None:
        """Previous category."""
        await self.tuner_command(controller, TUNER_CATEGORY_DOWN, source)

    async def satellite_select_category(
        self, controller: int, category: int, source: int
    ) -> None:
        """Select a category by number."""
        if not 0 < category < 1000:
            raise ValueError("Category must be 1–999")
        await self.tuner_command(controller, TUNER_CATEGORY_SELECT, source)
        for digit in str(category):
            await self.tuner_command(controller, TUNER_DIGITS[digit], source)

    async def satellite_category_channel_up(self, controller: int, source: int) -> None:
        """Next channel in the current category."""
        await self.tuner_command(controller, TUNER_CATEGORY_CHANNEL_UP, source)

    async def satellite_category_channel_down(
        self, controller: int, source: int
    ) -> None:
        """Previous channel in the current category."""
        await self.tuner_command(controller, TUNER_CATEGORY_CHANNEL_DOWN, source)

    async def satellite_select_channel(
        self, controller: int, channel: int, source: int
    ) -> None:
        """Tune a channel number directly."""
        if not 0 <= channel < 1000:
            raise ValueError("Channel must be 0–999")
        await self.tuner_command(controller, TUNER_DIRECT_TUNE, source)
        for digit in str(channel):
            await self.tuner_command(controller, TUNER_DIGITS[digit], source)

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


def _flash_time(seconds: float) -> int:
    if not 0 <= seconds <= 655.35:
        raise ValueError("flash_seconds must be 0..655.35")
    return round(seconds * 100)


def _channel_number(text: str) -> str:
    """'XM034' -> '34'."""
    return re.sub(r"^XM0*", "", text.strip()).strip()


def _update_satellite(info: SatelliteInfo, field_id: int, text: str) -> None:
    """Apply one multi-field display message to a tuner's now-playing info."""
    if field_id in (p.FIELD_TITLE, p.FIELD_TITLE_ALT):
        info.title = text
    elif field_id in (p.FIELD_ARTIST, p.FIELD_ARTIST_ALT):
        info.artist = text
    elif field_id == p.FIELD_GENRE:
        info.genre = text
    elif field_id == p.FIELD_CHANNEL_NUMBER:
        # A dash means digits are still being entered; keep the old number.
        if "-" not in text:
            info.channel_number = _channel_number(text.split(":", 1)[0])
    elif field_id == p.FIELD_CHANNEL:
        if ":" in text:
            number, name = text.split(":", 1)
            info.channel_number = _channel_number(number)
            info.channel_name = name.strip()
        else:
            info.channel_name = text
