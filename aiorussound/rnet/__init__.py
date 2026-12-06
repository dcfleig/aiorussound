"""Russound RNET protocol support (CAM 6.6, CAV 6.6, CAA66, CAS44)."""

__all__ = [
    "BackgroundColor",
    "PartyMode",
    "RNETDiscovery",
    "RNETEvent",
    "RNETEventKind",
    "RNETProtocolError",
    "RNETTimeoutError",
    "RNETUpdate",
    "RNETUpdateKind",
    "RNETZoneInfo",
    "RussoundRNETClient",
    "SatelliteInfo",
    "TunerBand",
]

from aiorussound.exceptions import RNETProtocolError, RNETTimeoutError

from .client import RussoundRNETClient
from .models import (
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
