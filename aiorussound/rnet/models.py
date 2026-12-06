"""Models for Russound RNET devices."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


@dataclass
class RNETZoneInfo:
    """Zone state as returned by the "Get All Zone Info" request (section 8.12)."""

    power_raw: int
    source_raw: int  # source - 1
    volume_raw: int  # 0x00..0x32 => 0..100 displayed in steps of 2
    bass_raw: int  # 0x00..0x14 => -10..+10
    treble_raw: int  # 0x00..0x14 => -10..+10
    loudness_raw: int
    balance_raw: int  # 0x00..0x14 => left..center..right
    system_on_raw: int
    shared_source_raw: int
    party_mode_raw: int
    do_not_disturb_raw: int

    @classmethod
    def from_data(cls, data: bytes) -> RNETZoneInfo:
        """Build from the 11+ data bytes of a Get All Zone Info reply."""
        if len(data) < 11:
            raise ValueError(f"Zone info payload too short: {data.hex(' ')}")
        return cls(*data[:11])

    @property
    def power(self) -> bool:
        """Get the power status of the zone."""
        return self.power_raw == 0x01

    @property
    def source(self) -> int:
        """Return 1-based source number."""
        return self.source_raw + 1

    @property
    def volume(self) -> int:
        """Volume as sent over RNET: 0..50 (keypads display twice this)."""
        return self.volume_raw

    @property
    def bass(self) -> int:
        """Displayed bass: -10..+10."""
        return self.bass_raw - 10

    @property
    def treble(self) -> int:
        """Displayed treble: -10..+10."""
        return self.treble_raw - 10

    @property
    def loudness(self) -> bool:
        """Loudness on/off."""
        return self.loudness_raw == 0x01

    @property
    def balance(self) -> int:
        """Displayed balance: -10..+10 where 0 is center."""
        return self.balance_raw - 10

    @property
    def system_on(self) -> bool:
        """True when any zone in the system is on."""
        return self.system_on_raw == 0x01

    @property
    def shared_source(self) -> bool:
        """True when this zone's source is shared with another zone."""
        return self.shared_source_raw == 0x01

    @property
    def party_mode(self) -> str:
        """Party mode state: off, on or master."""
        return {
            0x00: "off",
            0x01: "on",
            0x02: "master",
        }.get(self.party_mode_raw, f"unknown:{self.party_mode_raw}")

    @property
    def do_not_disturb(self) -> bool:
        """Get status of DnD for the zone."""
        return self.do_not_disturb_raw == 0x01


class PartyMode(StrEnum):
    """Party mode settings."""

    OFF = "off"
    ON = "on"
    MASTER = "master"


class BackgroundColor(StrEnum):
    """Keypad backlight color (spec 8.9)."""

    OFF = "off"
    AMBER = "amber"
    GREEN = "green"


class RNETUpdateKind(StrEnum):
    """What changed in an :class:`RNETUpdate`."""

    ZONE = "zone"
    SOURCE_TEXT = "source_text"
    SOURCE_NAME = "source_name"
    CUSTOM_NAMES = "custom_names"
    CONNECTION = "connection"
    ZONE_TEXT = "zone_text"  # text shown on a zone's keypads changed


@dataclass(frozen=True, slots=True)
class RNETUpdate:
    """A state change notification.

    For ``ZONE`` updates ``controller`` and ``zone`` are 1-based and the new
    state is in ``RussoundRNETClient.zones[(controller, zone)]``. For
    ``SOURCE_TEXT`` updates ``controller`` and ``source`` are set and the text
    is in ``RussoundRNETClient.source_text`` / ``source_fields``.
    ``SOURCE_NAME`` updates set ``controller`` and ``source``
    (``RussoundRNETClient.source_name()``); ``CUSTOM_NAMES`` updates set
    ``controller`` (``RussoundRNETClient.custom_names``).
    """

    kind: RNETUpdateKind
    controller: int = 0
    zone: int = 0
    source: int = 0


class RNETEventKind(StrEnum):
    """Kinds of events seen on the RNET bus."""

    KEYPAD_KEY = "keypad_key"  # a keypad button was pressed
    REMOTE_KEY = "remote_key"  # an IR remote key was used through a keypad
    ZONE_POWER = "zone_power"  # a controller reported a zone turning on/off
    ALL_ZONES_POWER = "all_zones_power"  # All On / All Off
    CONTROLLER_RESTART = "controller_restart"  # a controller restarted
    DO_NOT_DISTURB = "do_not_disturb"  # a zone's DND changed (value 1 = on)
    KEYPAD_SETUP = "keypad_setup"  # a keypad entered setup mode (value = option)
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class RNETEvent:
    """An event message seen on the bus, decoded.

    ``controller`` and ``zone`` are 1-based (0 when not tied to a zone).
    ``key`` is the keypad event or remote key code for key events.
    ``value`` is the first event value word (e.g. 1 = on for power events).
    """

    kind: RNETEventKind
    controller: int
    zone: int
    event_id: int
    key: int | None = None
    value: int = 0
    data: int = 0


class TunerBand(StrEnum):
    """AM/FM band."""

    AM = "am"
    FM = "fm"


@dataclass(slots=True)
class RNETDiscovery:
    """What :meth:`RussoundRNETClient.discover` found (all 1-based)."""

    controllers: list[int] = field(default_factory=list)
    zones: list[tuple[int, int]] = field(default_factory=list)  # (controller, zone)
    tuners: list[tuple[int, int]] = field(default_factory=list)  # (controller, source)


@dataclass(slots=True)
class SatelliteInfo:
    """What a satellite (XM/Sirius) tuner is playing, from its display fields."""

    channel_number: str = ""
    channel_name: str = ""
    title: str = ""
    artist: str = ""
    genre: str = ""
