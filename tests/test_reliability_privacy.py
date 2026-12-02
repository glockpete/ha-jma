"""Reliability, lifecycle and privacy fixes after the 0.8.0 review.

- diagnostics: the Open-Meteo request rounds the home to 4 decimals and its URL in an error must not keep them;
- the last earthquake is the MERGED picture of the quake (a later bulletin with fewer points does not wipe the
  prefecture, area or local figures), and parse_551 reads only finite numbers;
- the alert entity: its flush task and queue go with it, and the unload stops it taking alerts before the drain;
- partial failures: an odd optional or fallback payload fails alone, never the healthy feed around it;
- the WebSocket loop: RecursionError from json.loads, monotonic duration, the retry task awaited, injectable back-off;
- weather attributes from a failed forecast; the volcano list retried after a failure (test_volcano.py); bools are
  not readings; the unknown-colour sets and the heat-alert warned set are bounded.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.jma import async_unload_entry, parse_layers, parse_nowcast
from custom_components.jma.coordinator import PAYLOAD_ERRORS, signal_alert
from custom_components.jma.diagnostics import _scrub, _secrets, async_get_config_entry_diagnostics
from custom_components.jma.errors import JmaParseError
from custom_components.jma.parse_amedas import _reading, parse_point
from custom_components.jma.parse_forecast import _num, parse_overview
from custom_components.jma.parse_quake import QuakePlace, QuakeTracker, parse_551
from custom_components.jma.parse_warnings import _utc, stale_bulletins
from custom_components.jma.quake_ws import QuakeClient

from .conftest import AREA, ENTRY_DATA, TITLE, mock_jma, setup
from .test_tsunami import _HUB_RUN, HOME, NS, REAL_RUN, _FrameSocket, _yield_loop, hub_for

JST = timezone(timedelta(hours=9))
EVENT = "event.jma_chiyoda_alerts"


# ---------------------------------------------------------------- diagnostics

def _entry(lat: float, lon: float) -> SimpleNamespace:
    cfg = SimpleNamespace(area=AREA, area_name=ENTRY_DATA["area_name"], class10=ENTRY_DATA["class10"],
                          station_primary=ENTRY_DATA["station_primary"],
                          station_secondary=ENTRY_DATA["station_secondary"], latitude=lat, longitude=lon)
    return SimpleNamespace(runtime_data=SimpleNamespace(cfg=cfg), title=TITLE, data={}, options={})


def test_the_rounded_coordinates_of_an_open_meteo_url_are_scrubbed() -> None:
    """The home is stored with 6 decimals; the request sends 4 (parse_hourly.open_meteo_params)."""
    entry = _entry(35.681236, 139.767125)
    secrets = _secrets(entry)
    assert "35.6812" in secrets and "139.7671" in secrets
    url = "https://api.open-meteo.com/v1/jma?latitude=35.6812&longitude=139.7671&hourly=temperature_2m"
    out = _scrub(f"{url}: HTTP 500", secrets)
    assert "35.6812" not in out and "139.7671" not in out
    assert "hourly=temperature_2m" in out and "HTTP 500" in out


def test_coordinate_query_parameters_are_scrubbed_whatever_their_rounding() -> None:
    out = _scrub("GET /x?lat=35.68&lon=139.77&zoom=10 and ?latitude=35.7&longitude=139.8 failed", [])
    assert "35.68" not in out and "139.77" not in out and "35.7" not in out and "139.8" not in out
    assert "lat=**REDACTED**" in out and "longitude=**REDACTED**" in out and "zoom=10" in out


async def test_an_hourly_error_in_the_download_holds_no_coordinates(
        tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    hass.config.latitude, hass.config.longitude = 35.681236, 139.767125
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    entry.runtime_data.hourly.last_error = (
        "https://api.open-meteo.com/v1/jma?latitude=35.6812&longitude=139.7671&timezone=Asia%2FTokyo: HTTP 429")
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry), ensure_ascii=False, default=str)
    assert "35.6812" not in text and "139.7671" not in text and "HTTP 429" in text


# ---------------------------------------------------------------- the merged last earthquake

PLACE = QuakePlace.for_entry("東京都", "千代田区", "1310100")  # the 23 wards: it has an area


def _551(qid: str, issue: str, points: list[dict], *, scale: int = 40) -> dict:
    return {"code": 551, "id": qid, "issue": {"type": issue, "time": "2026/09/17 00:11:50"},
            "earthquake": {"time": "2026/09/17 00:10:00", "maxScale": scale, "domesticTsunami": "None",
                           "hypocenter": {"name": "東京湾", "magnitude": 4.8, "depth": 30}},
            "points": points}


POINTS = [{"pref": "東京都", "addr": "東京千代田区大手町", "isArea": False, "scale": 30},
          {"pref": "東京都", "addr": "東京都２３区", "isArea": True, "scale": 30}]


def test_a_destination_without_points_keeps_the_figures_of_the_bulletin_before() -> None:
    quakes: list[int] = []
    qc = QuakeClient(None, None, lambda t, d: None, lambda: quakes.append(1), PLACE)  # type: ignore[arg-type]
    now = datetime(2026, 9, 17, 0, 12, tzinfo=JST)
    qc.handle(_551("a", "DetailScale", POINTS), now)
    first = qc.last_quake
    assert first is not None and (first.pref_max_scale, first.area_max_scale, first.local_scale) == (30, 30, 30)
    qc.handle(_551("b", "Destination", []), now)  # the epicentre bulletin: no points at all
    last = qc.last_quake
    assert last is not None and last.time == first.time
    assert (last.pref_max_scale, last.area_max_scale, last.local_scale) == (30, 30, 30)
    assert len(quakes) == 2  # the sensor is told about the update all the same


def test_the_tracker_keeps_the_merged_picture_also_when_it_announces_nothing() -> None:
    tracker = QuakeTracker(PLACE)
    assert tracker.feed(_551("a", "DetailScale", POINTS)) is not None
    assert tracker.feed(_551("b", "Destination", [])) is None  # nothing new: no event ...
    assert tracker.merged is not None and tracker.merged.local_scale == 30  # ... but the picture is whole
    tracker.feed(_551("b", "Destination", []))  # a repeat of an id: no picture
    assert tracker.merged is None


def test_the_tracker_takes_the_quake_the_caller_already_parsed() -> None:
    msg = _551("a", "DetailScale", POINTS)
    parsed = parse_551(msg, PLACE)
    with patch("custom_components.jma.parse_quake.parse_551") as again:
        assert QuakeTracker(PLACE).feed(msg, parsed) is not None
    again.assert_not_called()


@pytest.mark.parametrize("bad", ["5.0", True, [5], {"x": 1}, math.nan, math.inf, -math.inf, 10 ** 400, -1, None])
def test_parse_551_reads_only_finite_numbers(bad) -> None:
    msg = _551("a", "DetailScale", POINTS)
    msg["earthquake"]["hypocenter"].update(magnitude=bad, depth=bad)
    msg["earthquake"]["maxScale"] = bad
    quake = parse_551(msg, PLACE)
    assert quake is not None
    assert (quake.magnitude, quake.depth, quake.max_scale) == (None, None, None)
    hash(quake)  # frozen and made of hashable values: the merge and the event payload can use it


def test_parse_551_keeps_good_numbers_and_survives_odd_objects() -> None:
    msg = _551("a", "DetailScale", POINTS)
    msg["earthquake"]["hypocenter"].update(magnitude=5, depth=10.0)
    quake = parse_551(msg, PLACE)
    assert quake is not None and (quake.magnitude, quake.depth, quake.max_scale) == (5, 10, 40)
    odd = {"code": 551, "id": "x", "issue": "DetailScale", "earthquake": "x", "points": POINTS}
    quake = parse_551(odd, PLACE)
    assert quake is not None and quake.time is None and quake.issue_type is None and quake.hypocenter is None
    msg["earthquake"]["hypocenter"]["name"] = ["東京湾"]
    msg["earthquake"]["time"] = 20260917
    quake = parse_551(msg, PLACE)
    assert quake is not None and quake.hypocenter is None and quake.time is None


# ---------------------------------------------------------------- the alert entity

def _alerts(hass: HomeAssistant):
    return hass.data["entity_components"]["event"].get_entity(EVENT)


async def test_a_removed_alert_entity_cancels_its_flush_and_drops_its_queue(
        tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    entity = _alerts(hass)
    gate = asyncio.Event()
    entity._flushing = hass.async_create_task(gate.wait())  # a flush that is still writing
    entity._queue.append(("eew", {}))
    extra = entry.runtime_data.extra
    assert "alerts_drain" in extra and "alerts_reopen" in extra
    flushing = entity._flushing
    await entity.async_remove()
    await asyncio.sleep(0)
    assert flushing.cancelled() and entity._queue == [] and entity._flushing is None
    assert "alerts_drain" not in extra and "alerts_reopen" not in extra
    async_dispatcher_send(hass, signal_alert(entry.entry_id), "eew", {})
    assert entity._queue == []  # no longer listening


async def test_the_drain_stops_taking_alerts_first(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    hass.set_state(CoreState.starting)  # the entity holds what it receives: the queue shows what it took
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    entity = _alerts(hass)
    await entity.async_drain()
    async_dispatcher_send(hass, signal_alert(entry.entry_id), "eew", {})
    assert entity._queue == []
    entry.runtime_data.extra["alerts_reopen"]()
    entry.runtime_data.extra["alerts_reopen"]()  # twice: still one listener
    async_dispatcher_send(hass, signal_alert(entry.entry_id), "eew", {})
    assert entity._queue == [("eew", {})]


async def test_an_unload_that_fails_leaves_the_entity_taking_alerts(
        tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    hass.set_state(CoreState.starting)
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    entity = _alerts(hass)
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        assert await async_unload_entry(hass, entry) is False
    async_dispatcher_send(hass, signal_alert(entry.entry_id), "eew", {})
    assert entity._queue == [("eew", {})]


# ---------------------------------------------------------------- warnings times

FEED = """<feed xmlns="http://www.w3.org/2005/Atom">
<entry><updated>{updated}</updated><link href="https://x/20261130010000_0_VPWW55_130000.xml"/></entry>
</feed>"""


def test_a_time_without_an_offset_is_read_as_jst() -> None:
    assert _utc("2026-11-30T09:00:00") == datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    assert _utc("2026-11-30T00:00:00Z").tzinfo is not None
    with pytest.raises(JmaParseError):
        _utc(None)  # type: ignore[arg-type]


def test_stale_bulletins_compare_a_naive_control_time_without_raising() -> None:
    xml = FEED.format(updated="2026-11-30T01:00:00Z")
    assert stale_bulletins(xml, "130000", {"VPWW55": "2026-11-30T09:00:00"}) == ["VPWW55"]  # 00:00Z + grace < 01:00Z
    assert stale_bulletins(xml, "130000", {"VPWW55": "2026-11-30T10:00:00"}) == []
    assert stale_bulletins(xml, "130000", {"VPWW55": "not a time"}) == ["VPWW55"]  # r8 has no readable time for it
    assert stale_bulletins(FEED.format(updated="soon"), "130000", {}) == []  # an entry without a readable time


# ---------------------------------------------------------------- partial failures

def test_bools_are_not_readings() -> None:
    assert _reading(True) is False and _reading(False) is False and _reading(0) is True
    assert _num(True) is None and _num(False) is None and _num("1.5") == 1.5
    row = {"temp": [True, 0], "humidity": [55, 0]}
    obs = parse_point({"20260926125000": row}, "44132")
    assert obs.temperature is None and obs.humidity == 55


def test_odd_station_and_overview_files_are_parse_errors() -> None:
    class Row(dict):  # a row whose `get` is missing: AttributeError inside the parser
        get = None  # type: ignore[assignment]

    with pytest.raises(JmaParseError):
        parse_point({"20260926125000": Row(gust=[10.0, 0])}, "44132")
    with pytest.raises(JmaParseError):
        parse_overview({"text": "a", "reportDatetime": object()})


def test_recursion_error_is_a_payload_error() -> None:
    assert RecursionError in PAYLOAD_ERRORS and AttributeError in PAYLOAD_ERRORS


async def test_one_odd_optional_read_fails_alone(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    rt = entry.runtime_data
    module = "custom_components.jma.coordinator"
    with patch(f"{module}.parse_overview", side_effect=AttributeError("odd")):
        await rt.forecast.async_refresh()
    assert rt.forecast.last_update_success and rt.forecast.data.overview is None
    def odd_primary(data, station):
        if station == "44132":
            raise AttributeError("x")
        return parse_point(data, station)

    with patch(f"{module}.parse_point", side_effect=odd_primary):
        await rt.amedas.async_refresh()
    assert rt.amedas.last_update_success and rt.amedas.station_error["44132"] == "x"
    rt.warnings._xml_at = None
    with patch(f"{module}.stale_bulletins", side_effect=RecursionError()):
        await rt.warnings.async_refresh()
    assert rt.warnings.last_update_success and rt.warnings.xml_error == "RecursionError"
    with patch.object(rt.layers, "SOURCES", {**rt.layers.SOURCES,
                                             "himawari": (rt.layers.SOURCES["himawari"][0], lambda d: d.nope)}):
        await rt.layers.async_refresh()
    assert rt.layers.last_update_success and rt.layers.sources["himawari"].last_error
    with patch.object(rt.layers, "_risk_level", side_effect=KeyError("member")), \
         patch.object(rt.layers, "_rasrf_band", side_effect=AttributeError("x")):
        rt.layers._kikikuru.value = None
        await rt.layers.async_refresh()
    assert rt.layers.last_update_success


# ---------------------------------------------------------------- weather attributes

async def test_a_failed_forecast_shows_no_forecast_attributes(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    state = hass.states.get("weather.jma_chiyoda")
    assert "pops_6h" in state.attributes and "forecast_report_time" in state.attributes
    rt = entry.runtime_data
    rt.forecast.last_update_success = False
    entity = hass.data["entity_components"]["weather"].get_entity("weather.jma_chiyoda")
    attrs = entity.extra_state_attributes
    for key in ("pops_6h", "forecast_report_time", "normal_temp_max", "normal_temp_min", "jma_code"):
        assert key not in attrs, key


# ---------------------------------------------------------------- the WebSocket loop

async def test_a_frame_nested_too_deep_is_dropped_and_the_socket_goes_on(hass: HomeAssistant, caplog) -> None:
    closed = asyncio.Event()
    deep = "[" * 100_000 + "]" * 100_000
    socket = _FrameSocket([deep, json.dumps({"code": 551, "id": "q", "points": []})], closed)
    qc = QuakeClient(hass, NS(session=NS(ws_connect=lambda *a, **k: socket), get_json=_empty), lambda t, d: None,
                     lambda: None, place=PLACE, tsunami_area=HOME)
    task = asyncio.ensure_future(REAL_RUN(qc))
    await _yield_loop(50)
    assert qc.connected is True and qc.last_message is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _empty(url: str, params=None) -> list:
    return []


async def test_the_back_off_uses_the_injectable_wait_and_a_monotonic_clock(hass: HomeAssistant) -> None:
    """Every connection drops at once: the back-off doubles (1, 2, 4 ...) through `_retry_sleep`. A wall-clock jump
    of an hour inside a connection does not make it "lasting": the reset follows the monotonic clock."""
    waits: list[float] = []
    qc = QuakeClient(hass, NS(session=NS(ws_connect=lambda *a, **k: _FrameSocket([])), get_json=_empty),
                     lambda t, d: None, lambda: None, place=PLACE, tsunami_area=HOME)
    clock = {"t": 0.0}
    qc._monotonic = lambda: clock["t"]
    done = asyncio.Event()

    async def wait(seconds: float) -> None:
        if 0 < seconds < 20:
            waits.append(seconds)
        if len(waits) >= 4:
            done.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    qc._retry_sleep = wait
    calls = {"n": 0}

    def wall_clock() -> datetime:  # an hour further at every reading
        calls["n"] += 1
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=calls["n"])

    with patch("custom_components.jma.quake_ws.dt_util.utcnow", side_effect=wall_clock):
        task = asyncio.ensure_future(REAL_RUN(qc))
        await asyncio.wait_for(done.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(waits) == 4
    assert all(base <= w <= base * 1.25 for w, base in zip(waits, (1, 2, 4, 8), strict=True))


async def test_the_tsunami_retry_is_awaited_when_its_connection_ends(hass: HomeAssistant) -> None:
    closed = asyncio.Event()
    ended: list[bool] = []
    started = asyncio.Event()

    async def tsunami_retry() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)  # the clean-up takes a turn of the loop
            ended.append(True)

    qc = QuakeClient(hass, NS(session=NS(ws_connect=lambda *a, **k: _FrameSocket([], closed)), get_json=_empty),
                     lambda t, d: None, lambda: None, place=PLACE, tsunami_area=HOME)
    hub = hub_for(qc)
    hub._tsunami_retry = tsunami_retry  # type: ignore[method-assign]
    gate = asyncio.Event()

    async def hold(seconds: float) -> None:
        await gate.wait()

    hub._retry_sleep = hold
    task = asyncio.ensure_future(_HUB_RUN(hub))
    await asyncio.wait_for(started.wait(), 5)
    closed.set()
    await _yield_loop(20)
    assert ended == [True]  # finished before the loop went on to its back-off
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------- bounded sets

def test_the_unknown_colour_sets_are_bounded(caplog) -> None:
    for module, palette_key in ((parse_nowcast, None), (parse_layers, "risk")):
        seen = module._UNKNOWN_SEEN
        saved = set(seen)
        seen.clear()
        try:
            for i in range(parse_nowcast.UNKNOWN_SEEN_MAX + 50):
                key = (i, 1, 2) if palette_key is None else (palette_key, (i, 1, 2))
                parse_nowcast.first_sighting(seen, key)
            assert len(seen) == parse_nowcast.UNKNOWN_SEEN_MAX
            assert parse_nowcast.first_sighting(seen, next(iter(seen))) is False
        finally:
            seen.clear()
            seen.update(saved)


async def test_the_heat_alert_forgets_warned_files_older_than_a_day(
        tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    await setup(hass, entry)
    heat = entry.runtime_data.heat_alert
    today = date(2026, 9, 26)
    heat._warned |= {(today - timedelta(days=5), 5), (today - timedelta(days=1), 17), (today, 10)}
    await heat.async_refresh()
    assert (today - timedelta(days=5), 5) not in heat._warned
    assert {(today - timedelta(days=1), 17), (today, 10)} <= heat._warned
