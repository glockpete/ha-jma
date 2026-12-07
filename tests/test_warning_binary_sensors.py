"""One binary sensor per warning phenomenon: on while any of its warnings or advisories is in force for the area."""

from __future__ import annotations

import dataclasses

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.jma.const import PHENOMENA
from custom_components.jma.parse_warnings import Warning as AreaWarning
from custom_components.jma.parse_warnings import warning_names

from .conftest import AREA, mock_jma, setup

RAIN = "binary_sensor.jma_chiyoda_heavy_rain_warnings"
WIND = "binary_sensor.jma_chiyoda_wind_warnings"
THUNDER = "binary_sensor.jma_chiyoda_thunderstorm_warnings"


def _warning(code: str, phenomenon: str, level: int, status: str = "発表") -> AreaWarning:
    ja, en = warning_names(phenomenon, level)
    return AreaWarning(code, phenomenon, level, status, ja, en, "VPWW54", "2026-09-26T12:00:00+09:00")


async def _in_force(hass: HomeAssistant, entry, *warnings: AreaWarning, area_missing: bool = False) -> None:
    coordinator = entry.runtime_data.warnings
    ranked = sorted(warnings, key=lambda w: (-w.level, w.phenomenon, w.code))  # as parse_area_warnings ranks them
    area = dataclasses.replace(coordinator.data.area, warnings=ranked, area_missing=area_missing,
                               level=max((w.level for w in warnings), default=0))
    coordinator.async_set_updated_data(dataclasses.replace(coordinator.data, area=area))
    await hass.async_block_till_done()


async def test_one_sensor_per_phenomenon_all_off_when_nothing_is_in_force(
    tokyo: HomeAssistant, aioclient_mock, entry
) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    registry = er.async_get(tokyo)
    ids = {f"{AREA}_warning_{p}" for p in PHENOMENA}
    entries = [e for e in er.async_entries_for_config_entry(registry, entry.entry_id) if e.unique_id in ids]
    assert len(entries) == len(PHENOMENA) == 16
    rain = tokyo.states.get(RAIN)
    assert rain.state == "off"
    assert rain.attributes["device_class"] == "safety"
    assert rain.attributes["level"] == 0 and rain.attributes["codes"] == []
    assert "気象庁" in rain.attributes["attribution"]
    assert tokyo.states.get(THUNDER).state == "off"  # 雷 is advisory-only but starts enabled


async def test_an_advisory_turns_its_sensor_on_and_the_highest_level_is_shown(
    tokyo: HomeAssistant, aioclient_mock, entry
) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _in_force(tokyo, entry, _warning("10", "rain", 2), _warning("03", "rain", 3), _warning("15", "wind", 2))
    rain = tokyo.states.get(RAIN)
    assert rain.state == "on"
    assert rain.attributes["level"] == 3
    assert rain.attributes["name_ja"] == "レベル３大雨警報"
    assert rain.attributes["name_en"] == "Level 3 heavy rain warning"
    assert rain.attributes["status"] == "発表"
    assert rain.attributes["codes"] == ["03", "10"]
    wind = tokyo.states.get(WIND)
    assert (wind.state, wind.attributes["level"], wind.attributes["name_en"]) == ("on", 2, "Strong wind advisory")
    assert tokyo.states.get(THUNDER).state == "off"
    # cleared
    await _in_force(tokyo, entry)
    assert tokyo.states.get(RAIN).state == "off"
    assert tokyo.states.get(RAIN).attributes["name_ja"] is None


async def test_a_step_down_status_is_still_in_force(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _in_force(tokyo, entry, _warning("10", "rain", 2, status="警報から注意報"))
    rain = tokyo.states.get(RAIN)
    assert (rain.state, rain.attributes["status"]) == ("on", "警報から注意報")


async def test_a_file_without_the_area_is_unknown_not_off(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _in_force(tokyo, entry, area_missing=True)
    assert tokyo.states.get(RAIN).state == "unknown"


async def test_a_failed_warnings_feed_makes_them_unavailable(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    coordinator = entry.runtime_data.warnings
    coordinator.async_set_update_error(RuntimeError("down"))
    await tokyo.async_block_till_done()
    assert tokyo.states.get(RAIN).state == "unavailable"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_advisory_only_phenomena_work_once_enabled(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _in_force(tokyo, entry, _warning("21", "dry", 2))
    dry = tokyo.states.get("binary_sensor.jma_chiyoda_dry_air_warnings")
    assert (dry.state, dry.attributes["name_ja"]) == ("on", "乾燥注意報")
