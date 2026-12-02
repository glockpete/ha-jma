"""Regression tests for fixes landed in release 0.9.1."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import Platform
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events, mock_restore_cache

from custom_components.jma.api import JmaApi, SharedHttp
from custom_components.jma.const import DOMAIN, URL_P2P_HISTORY, URL_P2P_TSUNAMI
from custom_components.jma.errors import JmaFetchError, JmaParseError
from custom_components.jma.memory import AlertMemory, empty_memory
from custom_components.jma.parse_hourly import parse_hourly
from custom_components.jma.parse_nowcast import RainArming, rain_series
from custom_components.jma.parse_quake import EewTracker
from custom_components.jma.quake_ws import HISTORY_RETRY_S, QuakeClient, QuakeHub

from .conftest import ENTRY_DATA, LAT, LON, QUAKE_PLACE, TITLE, mock_jma, setup
from .helpers import load_json
from .test_blueprints import _automation, _fire
from .test_tsunami import _HUB_RUN, _FrameSocket

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 9, 26, 13, 12, tzinfo=JST)


# ---------------------------------------------------------------- F22: event entity keeps alert coordinators polling


async def test_f22_event_entity_keeps_alert_coordinators_polling_without_sensors(
    tokyo: HomeAssistant, aioclient_mock, entry: MockConfigEntry
) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    registry = er.async_get(hass)
    # Pre-register sensors and binary_sensors as disabled by user so only event.jma_*_alerts stays enabled.
    entry.add_to_hass(hass)
    for platform, uid in (
        (Platform.SENSOR, f"{entry.unique_id}_warning_level"),
        (Platform.SENSOR, f"{entry.unique_id}_rain_next_hour"),
        (Platform.SENSOR, f"{entry.unique_id}_typhoons"),
        (Platform.SENSOR, f"{entry.unique_id}_heat_alert"),
        (Platform.SENSOR, f"{entry.unique_id}_volcano"),
        (Platform.BINARY_SENSOR, f"{entry.unique_id}_feed_problem"),
    ):
        registry.async_get_or_create(
            platform, DOMAIN, uid, config_entry=entry, disabled_by=er.RegistryEntryDisabler.USER
        )
    with patch("homeassistant.helpers.entity.Entity.entity_registry_enabled_default", return_value=False):
        # Ensure event.jma_*_alerts itself is enabled explicitly while other entities are disabled.
        registry.async_get_or_create(Platform.EVENT, DOMAIN, f"{entry.unique_id}_alerts", config_entry=entry)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    rt = entry.runtime_data
    for coord in (rt.warnings, rt.nowcast, rt.typhoon, rt.heat_alert, rt.volcano):
        assert coord._listeners, f"{coord.name} has no listeners when only event entity is enabled"

    assert await hass.config_entries.async_unload(entry.entry_id)
    for coord in (rt.warnings, rt.nowcast, rt.typhoon, rt.heat_alert, rt.volcano):
        assert not coord._listeners


# ---------------------------------------------------------------- H1: Options & Reconfigure reject follow_home outside Japan


async def test_h1_options_and_reconfigure_reject_follow_home_outside_japan(
    hass: HomeAssistant, aioclient_mock, freezer
) -> None:
    freezer.move_to("2026-09-26T04:12:00+00:00")
    hass.config.latitude = LAT
    hass.config.longitude = LON
    mock_jma(aioclient_mock)
    aioclient_mock.get("https://www.jma.go.jp/bosai/common/const/area.json", json=load_json("area.json"))
    aioclient_mock.get("https://www.jma.go.jp/bosai/amedas/const/amedastable.json", json=load_json("amedastable.json"))
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=ENTRY_DATA["area"], data=ENTRY_DATA)
    await setup(hass, entry)

    # Move Home Assistant's home outside Japan (San Francisco).
    hass.config.latitude = 37.7749
    hass.config.longitude = -122.4194

    opt = await hass.config_entries.options.async_init(entry.entry_id)
    assert opt["type"] == "form"
    bad_opt = await hass.config_entries.options.async_configure(
        opt["flow_id"],
        {
            "station_primary": ENTRY_DATA["station_primary"],
            "station_secondary": ENTRY_DATA["station_secondary"],
            "debug_simulate": False,
            "follow_home": True,
            "location": {"latitude": LAT, "longitude": LON},
        },
    )
    assert bad_opt["type"] == "form"
    assert bad_opt["errors"] == {"base": "home_outside_japan"}

    # Switching follow_home off with a Japan coordinate succeeds.
    aioclient_mock.clear_requests()
    mock_jma(aioclient_mock)
    good_opt = await hass.config_entries.options.async_configure(
        bad_opt["flow_id"],
        {
            "station_primary": ENTRY_DATA["station_primary"],
            "station_secondary": ENTRY_DATA["station_secondary"],
            "debug_simulate": False,
            "follow_home": False,
            "location": {"latitude": LAT, "longitude": LON},
        },
    )
    assert good_opt["type"] == "create_entry"

    # Reconfigure flow also rejects follow_home=True when HA home is outside Japan.
    aioclient_mock.clear_requests()
    mock_jma(aioclient_mock)
    reconf = await entry.start_reconfigure_flow(hass)
    assert reconf["type"] == "form"
    bad_reconf = await hass.config_entries.flow.async_configure(
        reconf["flow_id"],
        {"follow_home": True, "location": {"latitude": LAT, "longitude": LON}},
    )
    assert bad_reconf["type"] == "form"
    assert bad_reconf["errors"] == {"base": "home_outside_japan"}


# ---------------------------------------------------------------- F2 & H5: history retry, jitter, catch-up stop


async def test_f2_history_retries_every_minute_and_non_list_is_ignored(hass: HomeAssistant) -> None:
    answers: list[Any] = [JmaFetchError("503"), {"not": "a list"}, [{"code": 551, "id": "q_ok"}]]
    calls: list[str] = []

    async def get_json(url: str, params: Any = None) -> Any:
        calls.append(url)
        if url == URL_P2P_HISTORY:
            nxt = answers.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return []

    hub = QuakeHub(hass, NS(session=NS(), get_json=get_json))  # type: ignore[arg-type]
    hub.connected = True
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    hub._retry_sleep = wait
    await hub._history_retry()
    assert calls.count(URL_P2P_HISTORY) == 3
    assert waits == [HISTORY_RETRY_S, HISTORY_RETRY_S]

    # Disconnecting during wait exits cleanly without retrying further.
    calls.clear()
    answers[:] = [JmaFetchError("503"), JmaFetchError("503")]

    async def drop_during_wait(_seconds: float) -> None:
        hub.connected = False

    hub._retry_sleep = drop_during_wait
    await hub._history_retry()
    assert calls.count(URL_P2P_HISTORY) == 1

    # Unexpected error in _backfill_quakes is caught cleanly inside _history_retry without crashing.
    hub._backfill_quakes = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    await hub._history_retry()


async def test_h5_catch_up_tsunami_stops_when_hub_disconnects(hass: HomeAssistant) -> None:
    calls: list[str] = []

    async def get_json(url: str, params: Any = None) -> Any:
        calls.append(url)
        return {"not": "list"}

    client = QuakeClient(hass, NS(session=None, get_json=get_json), lambda *_: None, lambda: None, QUAKE_PLACE)  # type: ignore[arg-type]
    client.connected = True

    async def disconnect_during_wait(_seconds: float) -> None:
        client.connection_changed(False, datetime.now(JST))

    client._retry_sleep = disconnect_during_wait
    await client._catch_up_tsunami()
    assert calls.count(URL_P2P_TSUNAMI) == 1
    assert not client.tsunami.replayed


async def test_f2_history_retry_cancelled_when_hub_stops(hass: HomeAssistant) -> None:
    started = asyncio.Event()
    ended: list[bool] = []
    hold = asyncio.Event()

    async def slow_history() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    hub = QuakeHub(
        hass,
        NS(session=NS(ws_connect=lambda *a, **k: _FrameSocket([], hold)), get_json=lambda *_a, **_k: []),  # type: ignore[arg-type]
    )
    hub._history_retry = slow_history  # type: ignore[method-assign]

    task = asyncio.ensure_future(_HUB_RUN(hub))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert ended == [True]


# ---------------------------------------------------------------- F21 & H8: EEW cancellation > 120s & malformed inputs


def test_f21_eew_cancelled_delivered_after_120s_when_already_alerted() -> None:
    tracker = EewTracker("東京都", "東京都２３区")
    t0 = datetime(2026, 9, 26, 13, 0, 0, tzinfo=JST)
    base_msg = {
        "code": 556,
        "issue": {"eventId": "eew1", "serial": "1", "time": "2026/09/26 13:00:00"},
        "earthquake": {"originTime": "2026/09/26 12:59:50", "hypocenter": {"name": "東京湾", "magnitude": 5.2}},
        "areas": [{"pref": "東京", "name": "東京都２３区", "scaleFrom": 40, "scaleTo": 45, "arrivalTime": "13:00:20"}],
    }
    assert len(tracker.feed(base_msg, t0)) == 1

    # Reconnect backfill arrives 5 minutes later (300 s > EEW_BACKFILL_MAX_AGE_S=120) with cancelled=True.
    cancel_msg = {
        "code": 556,
        "cancelled": True,
        "issue": {"eventId": "eew1", "serial": "2", "time": "2026/09/26 13:00:10"},
        "earthquake": {"originTime": "2026/09/26 12:59:50", "hypocenter": {"name": "東京湾", "magnitude": 5.2}},
        "areas": [],
    }
    out = tracker.feed(cancel_msg, t0 + timedelta(seconds=300), backfill=True)
    assert len(out) == 1 and out[0]["type"] == "eew_cancelled" and out[0]["event_id"] == "eew1"

    # Future-dated cancel for an alerted event is still rejected.
    assert tracker.feed(
        {
            "code": 556,
            "issue": {"eventId": "eew2", "serial": "1", "time": "2026/09/26 13:00:00"},
            "areas": [{"pref": "東京", "name": "東京都２３区", "scaleFrom": 40, "scaleTo": 45}],
        },
        t0,
    )
    future_cancel = {
        "code": 556,
        "cancelled": True,
        "issue": {"eventId": "eew2", "serial": "2", "time": "2026/09/26 14:00:00"},
    }
    assert tracker.feed(future_cancel, t0) == []


def test_h8_malformed_eew_and_open_meteo_payloads() -> None:
    tracker = EewTracker("東京都", "東京都２３区")
    now = datetime(2026, 9, 26, 13, 0, tzinfo=JST)
    # Malformed issue/earthquake/hypocenter/areas shapes must never raise.
    assert tracker.feed({"code": 556, "issue": ["not-dict"]}, now) == []
    assert tracker.feed(
        {"code": 556, "issue": {"eventId": "bad", "time": 123}, "earthquake": "bad", "areas": "bad"},
        now,
    ) == []
    assert tracker.feed(
        {"code": 556, "issue": {"eventId": "ok"}, "earthquake": {"hypocenter": 123}, "areas": [123, "bad"]},
        now,
    ) == []

    # Open-Meteo non-list time / non-list var / invalid ISO time raise JmaParseError, not unhandled TypeError/ValueError.
    with pytest.raises(JmaParseError):
        parse_hourly({"hourly": "bad"})
    with pytest.raises(JmaParseError):
        parse_hourly({"hourly": {"time": "2026-09-26"}})
    with pytest.raises(JmaParseError):
        parse_hourly({"hourly": {"time": ["2026-09-26T12:00"], "temperature_2m": "bad"}})
    with pytest.raises(JmaParseError):
        parse_hourly({"hourly": {"time": ["not-an-iso-time"], "temperature_2m": [20.0]}})


# ---------------------------------------------------------------- H3: RainArming persisted in AlertMemory


async def test_h3_rain_arming_persists_across_reload(hass: HomeAssistant, hass_storage, freezer) -> None:
    freezer.move_to(NOW)
    assert empty_memory()["rain"] == {}

    key = "jma.rain_entry.alert_memory"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"rain": {"armed": False, "dry_since": NOW.isoformat()}},
    }
    mem = AlertMemory(hass, "rain_entry")
    await mem.async_load()
    assert mem.rain == {"armed": False, "dry_since": NOW.isoformat()}

    # Malformed rain memory shapes are ignored safely.
    hass_storage[key]["data"] = {"rain": {"armed": "yes", "dry_since": 123}}
    await mem.async_load()
    assert mem.rain == {}

    hass_storage[key]["data"] = {"rain": {"armed": True, "dry_since": "bad-date"}}
    await mem.async_load()
    assert mem.rain == {"armed": True, "dry_since": None}

    # Unit cycle: rain approaching disarms & writes memory; rehydrated RainArming does not re-fire mid-episode.
    arm_state: dict[str, Any] = {}
    arm1 = RainArming(memory=arm_state)
    coming = rain_series("20260926040000", [("20260926040000", 0), ("20260926041500", 3)])
    assert arm1.update(coming, NOW) is True and arm1.dirty is True
    arm2 = RainArming(memory=dict(arm_state))
    assert arm2.update(coming, NOW + timedelta(minutes=5)) is False
    # Invalid dry_since inside direct memory fallback doesn't break RainArming.
    assert RainArming(memory={"armed": False, "dry_since": "bad"})._dry_since is None


# ---------------------------------------------------------------- H4 & H12: 304 header refresh & canonical params key


async def test_h4_h12_api_304_refreshes_validators_and_canonical_param_key() -> None:
    shared = SharedHttp()
    headers_queue: list[tuple[int, dict[str, str], bytes]] = [
        (200, {"ETag": '"v1"', "Last-Modified": "Sat, 26 Sep 2026 00:00:00 GMT"}, b'{"ok": 1}'),
        (304, {"ETag": '"v2"'}, b""),
    ]
    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, status: int, hdrs: dict[str, str], body: bytes) -> None:
            self.status = status
            self.headers = hdrs
            self._body = body

        @property
        def content(self) -> Any:
            body = self._body

            class _Stream:
                async def iter_chunked(self, _n: int) -> Any:
                    if body:
                        yield body

            return _Stream()

        async def __aenter__(self) -> _FakeResp:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

    class _FakeSession:
        def get(self, url: str, *, params: Any = None, headers: dict[str, str] | None = None, **_k: Any) -> _FakeResp:
            seen_headers.append(dict(headers or {}))
            status, hdrs, body = headers_queue.pop(0)
            return _FakeResp(status, hdrs, body)

    api = JmaApi(_FakeSession(), shared)  # type: ignore[arg-type]
    assert await api.get_json("https://example.test/data", {"b": 2, "a": 1}) == {"ok": 1}
    # Different dict key insertion order uses the exact same cache/validator entry (H12).
    assert await api.get_json("https://example.test/data", {"a": 1, "b": 2}) == {"ok": 1}
    assert seen_headers[1]["If-None-Match"] == '"v1"'
    # Validator ETag was updated from 304 response header (H4), keeping previous Last-Modified.
    stored = next(iter(shared.validators.values()))
    assert stored[:2] == ('"v2"', "Sat, 26 Sep 2026 00:00:00 GMT")
    # Sequence params (non-dict) still key properly.
    headers_queue.append((200, {}, b"[]"))
    assert await api.get_json("https://example.test/list", [("codes", "551")]) == []


# ---------------------------------------------------------------- H6: eew.yaml None shindo & M0.0 rendering


async def test_h6_eew_blueprint_handles_missing_shindo_and_zero_magnitude(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "eew.yaml", min_scale="0")
    await _fire(
        hass,
        "2026-09-26T03:00:01.000+00:00",
        event_type="eew",
        predicted_scale=30,
        predicted_shindo=None,
        areas=["東京都２３区"],
        hypocenter=None,
        magnitude=0.0,
    )
    assert len(calls) == 1
    assert calls[0].data["message"].startswith("Expected shindo unknown in 東京都２３区 (epicentre unknown, M0.0)")

    await _fire(
        hass,
        "2026-09-26T03:00:02.000+00:00",
        event_type="eew",
        predicted_scale=30,
        predicted_shindo="3",
        areas=["東京都２３区"],
        hypocenter="千葉",
        magnitude=None,
    )
    assert len(calls) == 2
    assert calls[1].data["message"].startswith("Expected shindo 3 in 東京都２３区 (千葉, M?)")


# ---------------------------------------------------------------- H7: jma.simulate preserves event_type


async def test_h7_simulate_cannot_overwrite_event_type(
    tokyo: HomeAssistant, aioclient_mock
) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    mock_restore_cache(hass, ())
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=TITLE,
        unique_id=ENTRY_DATA["area"],
        data=ENTRY_DATA,
        options={"station_primary": ENTRY_DATA["station_primary"], "station_secondary": ENTRY_DATA["station_secondary"], "debug_simulate": True},
    )
    await setup(hass, entry)
    hass.state = CoreState.running
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()

    events = async_capture_events(hass, "state_changed")
    await hass.services.async_call(
        DOMAIN,
        "simulate",
        {
            "event_type": "warning_in_force",
            "data": {"event_type": "eew", "custom": 1},
            "config_entry_id": entry.entry_id,
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    alert_events = [e for e in events if e.data["entity_id"].startswith("event.jma_") and e.data["new_state"].attributes.get("simulated")]
    assert len(alert_events) == 1
    assert alert_events[0].data["new_state"].attributes["event_type"] == "warning_in_force"
    assert alert_events[0].data["new_state"].attributes["custom"] == 1
