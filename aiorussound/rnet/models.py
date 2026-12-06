"""Models for Russound RNET devices."""

from __future__ import annotations

from dataclasses import dataclass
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


class RNETUpdateKind(StrEnum):
    """What changed in an :class:`RNETUpdate`."""

    ZONE = "zone"
    SOURCE_TEXT = "source_text"
    CONNECTION = "connection"


@dataclass(frozen=True, slots=True)
class RNETUpdate:
    """A state change notification.

    ``controller`` and ``index`` are 1-based. ``index`` is the zone for
    ``ZONE`` updates and the source for ``SOURCE_TEXT`` updates.
    """

    kind: RNETUpdateKind
    controller: int = 0
    index: int = 0


class PartyMode(StrEnum):
    """Party mode settings."""

    OFF = "off"
    ON = "on"
    MASTER = "master"


class TunerBand(StrEnum):
    """AM/FM band."""

    AM = "am"
    FM = "fm"
