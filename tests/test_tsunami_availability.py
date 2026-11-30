"""The tsunami sensor reads the earthquake WebSocket's state. Every entry shares the one connection (quake_ws.QuakeHub),
so a third entry's sensor behaves like the first's: unknown until a replay or a frame, not unavailable.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.jma.const import DOMAIN

from .conftest import ENTRY_DATA, mock_jma, setup


async def test_a_third_entry_has_a_tsunami_sensor_like_the_others(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entries = [entry]
    for area, title in (("2710000", "JMA Osaka"), ("2714000", "JMA Sakai")):
        entries.append(MockConfigEntry(domain=DOMAIN, title=title, unique_id=area, data={**ENTRY_DATA, "area": area}))
    for each in entries:
        await setup(hass, each)
    for place in ("chiyoda", "osaka", "sakai"):  # no replay has run yet
        assert hass.states.get(f"sensor.jma_{place}_tsunami").state == "unknown", place
        assert hass.states.get(f"sensor.jma_{place}_last_earthquake").state != "unavailable", place
