"""One binary sensor per warning phenomenon: on while any of its warnings or advisories is in force for the area.

Driven through the real feed: an r8 file served by the mock, parsed and checked by the warnings coordinator."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.jma.const import PHENOMENA

from .conftest import AREA, mock_jma, setup
from .helpers import clone, load_json

RAIN = "binary_sensor.jma_chiyoda_heavy_rain_alert"
WIND = "binary_sensor.jma_chiyoda_wind_alert"
THUNDER = "binary_sensor.jma_chiyoda_thunderstorm_advisory"


def _r8(kinds: list[dict], *, area: str = AREA) -> list:
    """The sample r8 file with `kinds` in force for the area (in the VPWW55 record); `area` renames the area."""
    records = clone(load_json("warning_r8_130000.json"))
    for record in records:
        for item in record["warning"]["class20Items"]:
            if item["areaCode"] == AREA:
                item["areaCode"] = area  # another code: the file no longer holds the area
                if record["dataTypeCode"] == "VPWW55":
                    item["kinds"] = kinds
    return records


async def _serve(hass: HomeAssistant, aioclient_mock, freezer, warnings, polls: int = 1) -> None:
    """Serve `warnings` from now on and let the warnings coordinator poll `polls` times."""
    aioclient_mock.clear_requests()
    mock_jma(aioclient_mock, warnings=warnings)
    for _ in range(polls):
        freezer.tick(timedelta(seconds=61))
        async_fire_time_changed(hass)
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
    assert "device_class" not in rain.attributes  # no "Safe": a warnings feed cannot promise that
    assert rain.attributes["level"] == 0 and rain.attributes["codes"] == []
    assert "気象庁" in rain.attributes["attribution"]
    assert tokyo.states.get(THUNDER).state == "off"  # 雷 is advisory-only but starts enabled


async def test_an_advisory_turns_its_sensor_on_and_the_highest_level_is_shown(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _serve(tokyo, aioclient_mock, freezer, _r8([
        {"code": "10", "status": "発表"}, {"code": "03", "status": "発表"}, {"code": "15", "status": "継続"}]))
    rain = tokyo.states.get(RAIN)
    assert rain.state == "on"
    assert rain.attributes["level"] == 3
    assert rain.attributes["name_ja"] == "レベル３大雨警報"
    assert rain.attributes["name_en"] == "Level 3 heavy rain warning"
    assert rain.attributes["status"] == "発表"
    assert sorted(rain.attributes["codes"]) == ["03", "10"]
    wind = tokyo.states.get(WIND)
    assert (wind.state, wind.attributes["level"], wind.attributes["name_en"]) == ("on", 2, "Strong wind advisory")
    assert tokyo.states.get(THUNDER).state == "off"
    # cleared
    await _serve(tokyo, aioclient_mock, freezer, _r8([{"code": "03", "status": "解除"}]))
    assert tokyo.states.get(RAIN).state == "off"
    assert tokyo.states.get(RAIN).attributes["name_ja"] is None


async def test_a_step_down_status_is_still_in_force(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _serve(tokyo, aioclient_mock, freezer, _r8([{"code": "10", "status": "警報から注意報"}]))
    rain = tokyo.states.get(RAIN)
    assert (rain.state, rain.attributes["status"], rain.attributes["level"]) == ("on", "警報から注意報", 2)


async def test_an_unknown_code_turns_nothing_on(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _serve(tokyo, aioclient_mock, freezer, _r8([{"code": "99", "status": "発表"}]))
    assert all(s.state == "off" for s in tokyo.states.async_all("binary_sensor")
               if s.entity_id != "binary_sensor.jma_chiyoda_feed_problem")


async def test_a_file_without_the_area_is_unknown_not_off(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _serve(tokyo, aioclient_mock, freezer, _r8([{"code": "10", "status": "発表"}]))
    assert tokyo.states.get(RAIN).state == "on"
    # The area vanishes from the file: held as suspect for two polls, then unknown, never "off"
    await _serve(tokyo, aioclient_mock, freezer, _r8([], area="9999999"), polls=1)
    assert tokyo.states.get(RAIN).state == "on"
    await _serve(tokyo, aioclient_mock, freezer, _r8([], area="9999999"), polls=3)
    rain = tokyo.states.get(RAIN)
    assert rain.state == "unknown"
    assert rain.attributes["level"] is None and rain.attributes["area_missing"] is True


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_advisory_only_phenomena_work_once_enabled(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    await _serve(tokyo, aioclient_mock, freezer, _r8([{"code": "21", "status": "発表"}]))
    dry = tokyo.states.get("binary_sensor.jma_chiyoda_dry_air_advisory")
    assert (dry.state, dry.attributes["name_ja"]) == ("on", "乾燥注意報")


@pytest.mark.parametrize(("before", "change"), [([], "warning_issued"), ([{"code": "15", "status": "発表"}], "warning_raised")])
async def test_a_missing_landslide_row_does_not_hide_a_wind_warning(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer, before, change
) -> None:
    landslide = "binary_sensor.jma_chiyoda_landslide_alert"
    records = _r8(before)
    bulletin = next(r for r in records if r["dataTypeCode"] == "VPWW56")
    row = next(i for i in bulletin["warning"]["class20Items"] if i["areaCode"] == AREA)
    row["kinds"] = [{"code": "49", "status": "発表"}]
    mock_jma(aioclient_mock, warnings=records)
    await setup(tokyo, entry)
    assert tokyo.states.get(landslide).state == "on"
    assert tokyo.states.get(WIND).state == ("on" if before else "off")

    incomplete = _r8([{"code": "05", "status": "発表"}])
    bulletin = next(r for r in incomplete if r["dataTypeCode"] == "VPWW56")
    items = bulletin["warning"]["class20Items"]
    bulletin["warning"]["class20Items"] = [i for i in items if i["areaCode"] != AREA]
    await _serve(tokyo, aioclient_mock, freezer, incomplete)
    assert tokyo.states.get(landslide).state == "unknown"
    assert tokyo.states.get(WIND).state == "on"
    assert tokyo.states.get(WIND).attributes["level"] == 3
    assert tokyo.states.get(THUNDER).state == "off"
    assert [(c.phenomenon, c.event_type) for c in entry.runtime_data.warnings.data.changes] == [("wind", change)]
