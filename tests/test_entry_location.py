"""Per-entry coordinates: a second place can be somewhere else than Home Assistant's home.

The first entry follows the home (and reloads when the home moves). Any further entry is asked for its place: the
home, or a point of its own (LocationSelector). Reconfigure and Configure (the options) can change it. Every
coordinate-based feed reads the entry's place: the AMeDAS stations, the rain-nowcast, キキクル and rain-outlook tiles,
the Open-Meteo hourly forecast, the WBGT point, the typhoon distance and the volcano radius. Entries made before
(config entry 1.1) are migrated to follow the home, with their unique id and entity ids unchanged.
"""

from __future__ import annotations

from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.jma.config_flow import location_data, read_location
from custom_components.jma.const import DOMAIN, LAYERS_ZOOM, NOWCAST_ZOOM, URL_AMEDAS_TABLE, URL_OPEN_METEO
from custom_components.jma.location import entry_location, follows_home, in_japan, own_location
from custom_components.jma.parse_nowcast import tile_for
from custom_components.jma.parse_wbgt import nearest_points

from .conftest import AREA, ENTRY_DATA, LAT, LON, TITLE, mock_jma, setup

HACHIOJI = (35.6664, 139.3160)  # nearest station with temperature 八王子 44112, nearest type A 東京 44132
OSAKA = (34.6937, 135.5023)  # 大阪 62078 for both
SHINJUKU = (35.6938, 139.7034)  # in the same zoom-10 tile as the tests' home, at another pixel (the mocks serve it)


def _own(lat: float, lon: float) -> dict:
    return {"follow_home": False, "latitude": lat, "longitude": lon}


# ---------------------------------------------------------------- location.py

def test_the_place_follows_the_home_unless_the_entry_has_usable_coordinates_of_its_own(hass: HomeAssistant) -> None:
    hass.config.latitude, hass.config.longitude = LAT, LON
    assert entry_location(hass, {}) == (LAT, LON) and follows_home({})
    assert entry_location(hass, {"follow_home": True, "latitude": 1.0, "longitude": 2.0}) == (LAT, LON)
    assert entry_location(hass, _own(*HACHIOJI)) == HACHIOJI and not follows_home(_own(*HACHIOJI))
    for broken in ({"follow_home": False}, _own(float("nan"), 139.0), _own(True, 139.0), _own("35", "139")):
        assert own_location(broken) is None and entry_location(hass, broken) == (LAT, LON), broken
    assert in_japan(*HACHIOJI) and in_japan(24.06, 123.78) and in_japan(24.28, 153.98)
    assert not in_japan(51.5, -0.12) and not in_japan(39.9, 116.4)  # London, Beijing (a box, not the coastline)


def test_the_location_fields_read_as_the_flow_stores_them() -> None:
    assert read_location({"follow_home": True, "location": {"latitude": 0, "longitude": 0}}) == (None, {})
    assert read_location({"follow_home": False, "location": {"latitude": 35.6664, "longitude": "139.316"}}) == (
        HACHIOJI, {})
    assert read_location({"follow_home": False, "location": {"latitude": 51.5, "longitude": -0.12}}) == (
        None, {"location": "outside_japan"})
    assert read_location({"follow_home": False}) == (None, {"location": "outside_japan"})
    assert location_data(None) == {"follow_home": True}
    assert location_data(HACHIOJI) == _own(*HACHIOJI)


# ---------------------------------------------------------------- the config flow

async def _to_area(hass: HomeAssistant, office: str, area: str) -> dict:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"office": office})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"area": area})


async def test_the_first_entry_follows_the_home_without_being_asked(tokyo: HomeAssistant, aioclient_mock) -> None:
    mock_jma(aioclient_mock)
    result = await _to_area(tokyo, "130000", AREA)
    assert result["step_id"] == "confirm"
    result = await tokyo.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"]["follow_home"] is True and "latitude" not in result["data"]
    assert result["result"].minor_version == 2


async def test_a_second_entry_is_asked_for_its_place_and_gets_the_stations_nearest_to_it(
        tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA).add_to_hass(hass)
    result = await _to_area(hass, "270000", "2710000")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "location"
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema["follow_home"].default() is False  # a second place is most often somewhere else
    assert schema["location"].default() == {"latitude": LAT, "longitude": LON}  # the map opens at the home

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": False, "location": {"latitude": 51.5, "longitude": -0.12}})
    assert result["step_id"] == "location" and result["errors"] == {"location": "outside_japan"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": False, "location": {"latitude": OSAKA[0], "longitude": OSAKA[1]}})
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["primary"] == "大阪 62078 (2.0 km)"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert (data["station_primary"], data["station_secondary"]) == ("62078", "62078")
    assert {k: data[k] for k in ("follow_home", "latitude", "longitude")} == _own(*OSAKA)


async def test_a_second_entry_may_follow_the_home_too(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA).add_to_hass(hass)
    result = await _to_area(hass, "270000", "2710000")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": True, "location": {"latitude": OSAKA[0], "longitude": OSAKA[1]}})
    assert result["description_placeholders"]["primary"].startswith("東京 44132")  # the home's stations
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"]["follow_home"] is True and "latitude" not in result["data"]


# ---------------------------------------------------------------- the entry uses its place

async def test_every_coordinate_feed_reads_the_entry_place(
        tokyo: HomeAssistant, aioclient_mock, entity_registry_enabled_by_default) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data={**ENTRY_DATA, **_own(*SHINJUKU)},
                            minor_version=2)
    await setup(hass, entry)
    rt = entry.runtime_data
    assert (rt.cfg.latitude, rt.cfg.longitude) == SHINJUKU
    assert rt.nowcast._tile == tile_for(*SHINJUKU, NOWCAST_ZOOM) != tile_for(LAT, LON, NOWCAST_ZOOM)
    assert rt.layers._tile == tile_for(*SHINJUKU, LAYERS_ZOOM)
    asked = [str(url) for _method, url, *_ in aioclient_mock.mock_calls if str(url).startswith(URL_OPEN_METEO)]
    assert asked and all("latitude=35.6938" in url and "longitude=139.7034" in url for url in asked)
    assert rt.wbgt.points == nearest_points(rt.wbgt.pref, *SHINJUKU)
    assert hass.states.get("sensor.jma_chiyoda_radar_frames").attributes["home"] == list(SHINJUKU)


async def test_an_entry_with_its_own_place_does_not_move_with_the_home(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data={**ENTRY_DATA, **_own(*HACHIOJI)},
                            minor_version=2)
    await setup(hass, entry)
    before = entry.runtime_data
    await hass.config.async_update(latitude=34.0, longitude=135.0)
    hass.bus.async_fire(EVENT_CORE_CONFIG_UPDATE, {"latitude": 34.0, "longitude": 135.0})
    await hass.async_block_till_done()
    assert entry.runtime_data is before  # not reloaded
    assert (entry.runtime_data.cfg.latitude, entry.runtime_data.cfg.longitude) == HACHIOJI


# ---------------------------------------------------------------- migration

async def test_an_older_entry_is_migrated_to_follow_the_home(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    old = {key: value for key, value in ENTRY_DATA.items() if key != "follow_home"}
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=old, version=1, minor_version=1)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.data == {**old, "follow_home": True} and entry.unique_id == AREA
    assert hass.states.get("weather.jma_chiyoda") is not None  # the entity id is unchanged
    assert {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)} >= {
        "weather.jma_chiyoda", "sensor.jma_chiyoda_last_earthquake"}


async def test_an_entry_from_a_newer_release_is_not_set_up(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA, version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


# ---------------------------------------------------------------- Reconfigure and Configure

async def test_reconfigure_moves_the_place_and_picks_its_stations(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA, minor_version=2,
                            options={"latitude": 1.0, "follow_home": True, "debug_simulate": True})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": False, "location": {"latitude": 0.0, "longitude": 0.0}})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"location": "outside_japan"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": False, "location": {"latitude": HACHIOJI[0], "longitude": HACHIOJI[1]}})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert {k: entry.data[k] for k in ("follow_home", "latitude", "longitude")} == _own(*HACHIOJI)
    assert (entry.data["station_primary"], entry.data["station_secondary"]) == ("44112", "44132")
    assert dict(entry.options) == {"debug_simulate": True}  # a place typed into Configure is replaced

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema["follow_home"].default() is False and schema["location"].default() == {
        "latitude": HACHIOJI[0], "longitude": HACHIOJI[1]}
    assert result["description_placeholders"]["primary"].startswith("八王子 44112")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"follow_home": True})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["follow_home"] is True and "latitude" not in entry.data
    assert entry.data["station_primary"] == "44132"


async def _options(hass: HomeAssistant, entry: MockConfigEntry, **changes) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    data = {**entry.data, **entry.options}
    return await hass.config_entries.options.async_configure(result["flow_id"], {
        "station_primary": data["station_primary"], "station_secondary": data["station_secondary"],
        "debug_simulate": False, **changes})


async def test_configure_moves_the_place_and_the_stations_with_it(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA, minor_version=2)
    await setup(hass, entry)
    result = await _options(hass, entry, follow_home=False,
                            location={"latitude": HACHIOJI[0], "longitude": HACHIOJI[1]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert {k: entry.options[k] for k in ("follow_home", "latitude", "longitude")} == _own(*HACHIOJI)
    assert (entry.options["station_primary"], entry.options["station_secondary"]) == ("44112", "44132")
    assert (entry.runtime_data.cfg.latitude, entry.runtime_data.cfg.longitude) == HACHIOJI  # reloaded

    result = await _options(hass, entry, follow_home=True)  # back to the home: the place is the entry's again
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "latitude" not in entry.options and "follow_home" not in entry.options
    assert entry.options["station_primary"] == "44132"


async def test_configure_keeps_station_ids_typed_with_a_new_place(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA, minor_version=2)
    await setup(hass, entry)
    result = await _options(hass, entry, station_primary="44132", station_secondary="62078", follow_home=False,
                            location={"latitude": HACHIOJI[0], "longitude": HACHIOJI[1]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (entry.options["station_primary"], entry.options["station_secondary"]) == ("44132", "62078")


async def test_configure_refuses_a_place_outside_japan_and_shows_what_was_typed(
        tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA, minor_version=2)
    await setup(hass, entry)
    result = await _options(hass, entry, follow_home=False, location={"latitude": 51.5, "longitude": -0.12})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"location": "outside_japan"}
    result = await _options(hass, entry, station_primary="1234", follow_home=False,
                            location={"latitude": HACHIOJI[0], "longitude": HACHIOJI[1]})
    assert result["errors"] == {"station_primary": "invalid_station"}
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema["follow_home"].default() is False  # the place typed is shown again with the error


async def test_configure_without_the_station_table_keeps_the_stations(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=AREA, data=ENTRY_DATA, minor_version=2)
    await setup(hass, entry)
    aioclient_mock.clear_requests()
    aioclient_mock.get(URL_AMEDAS_TABLE, status=503)  # the only request the options form makes
    result = await _options(hass, entry, follow_home=False,
                            location={"latitude": HACHIOJI[0], "longitude": HACHIOJI[1]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["station_primary"] == "44132"  # accepted as they were, JMA being down


# ---------------------------------------------------------------- review of 0.9.0: a home outside Japan

async def test_a_first_entry_with_a_home_abroad_is_asked_for_its_place(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    hass.config.latitude, hass.config.longitude = 51.5, -0.12  # Home Assistant runs in London
    mock_jma(aioclient_mock)
    result = await _to_area(hass, "130000", AREA)
    assert result["step_id"] == "location"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": True, "location": {"latitude": 0, "longitude": 0}})
    assert result["step_id"] == "location" and result["errors"] == {"base": "home_outside_japan"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"follow_home": False, "location": {"latitude": HACHIOJI[0], "longitude": HACHIOJI[1]}})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"]["follow_home"] is False and result["data"]["latitude"] == HACHIOJI[0]
