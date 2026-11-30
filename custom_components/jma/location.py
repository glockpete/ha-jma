"""Where an entry is: Home Assistant's home, or coordinates of its own.

Every coordinate-based feed reads the place from here (through JmaConfig): the AMeDAS stations the config flow picks,
the rain-nowcast, キキクル and rain-outlook tiles, the Open-Meteo hourly forecast, the WBGT point, the typhoon distance
and the volcano radius. An entry made before per-entry coordinates follows the home (migration: __init__.py).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant

from .const import CONF_FOLLOW_HOME, CONF_LATITUDE, CONF_LONGITUDE, JAPAN_LAT, JAPAN_LON


def _coordinate(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def own_location(data: Mapping[str, Any]) -> tuple[float, float] | None:
    """The entry's own coordinates, or None when it follows the home or has none that are usable."""
    if data.get(CONF_FOLLOW_HOME, True) is not False:
        return None
    lat, lon = _coordinate(data.get(CONF_LATITUDE)), _coordinate(data.get(CONF_LONGITUDE))
    if lat is None or lon is None:
        return None
    return lat, lon


def follows_home(data: Mapping[str, Any]) -> bool:
    """True when the entry reads Home Assistant's home (also when its own coordinates are missing or broken)."""
    return own_location(data) is None


def entry_location(hass: HomeAssistant, data: Mapping[str, Any]) -> tuple[float, float]:
    """The coordinates the entry's feeds use."""
    return own_location(data) or (hass.config.latitude, hass.config.longitude)


def in_japan(lat: float, lon: float) -> bool:
    """A point the agency's data covers (a box round Japan, see JAPAN_LAT / JAPAN_LON)."""
    return JAPAN_LAT[0] <= lat <= JAPAN_LAT[1] and JAPAN_LON[0] <= lon <= JAPAN_LON[1]
