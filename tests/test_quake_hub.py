"""The one P2P connection shared by every entry (quake_ws.QuakeHub, async_subscribe).

P2P地震情報 allows two WebSocket connections per IP address. Each entry used to open its own, so a third entry had no
earthquake data. Now the hub owns the socket, the outage log, the back-off, the history and the tsunami list, and
every entry's QuakeClient subscribes its own place and trackers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.jma.const import DOMAIN, URL_P2P_HISTORY, URL_P2P_TSUNAMI
from custom_components.jma.parse_quake import QuakePlace
from custom_components.jma.quake_ws import (
    HISTORY_RETRY_S,
    HUB_KEY,
    TSUNAMI_RETRY_S,
    QuakeClient,
    QuakeHub,
    async_subscribe,
)

from .test_tsunami import _HUB_RUN, NS, _FrameSocket, _warning_bulletin, _yield_loop

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 9, 17, 0, 12, tzinfo=JST)
TOKYO = QuakePlace("東京都", "千代田区")
OSAKA = QuakePlace("大阪府", "大阪市北区")


def _551(qid: str, points: list[dict[str, Any]]) -> dict[str, Any]:
    return {"code": 551, "id": qid, "issue": {"type": "DetailScale", "time": "2026/09/17 00:11:50"},
            "earthquake": {"time": "2026/09/17 00:10:00", "maxScale": 40, "domesticTsunami": "None",
                           "hypocenter": {"name": "東京湾", "magnitude": 4.8, "depth": 30}},
            "points": points}


FRAME = _551("q1", [{"pref": "東京都", "addr": "東京千代田区大手町", "isArea": False, "scale": 30},
                    {"pref": "大阪府", "addr": "大阪北区茶屋町", "isArea": False, "scale": 10}])


class _Rec:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.pings = 0

    def fire(self, event_type: str, data: dict[str, Any]) -> None:
        self.events.append((event_type, data))

    def ping(self) -> None:
        self.pings += 1


def _client(hass: Any, api: Any, place: QuakePlace) -> tuple[QuakeClient, _Rec]:
    rec = _Rec()
    return QuakeClient(hass, api, rec.fire, rec.ping, place, tsunami_area="東京湾内湾"), rec


def _api(calls: list[str], *, history: Any = None, tsunami: Any = None, socket: Any = None) -> NS:
    async def get_json(url: str, params: Any = None) -> Any:
        calls.append(url)
        if url == URL_P2P_HISTORY:
            return [] if history is None else history
        return [] if tsunami is None else tsunami

    return NS(session=NS(ws_connect=lambda *a, **k: socket), get_json=get_json)


# ---------------------------------------------------------------- one frame, every entry

def test_a_frame_reaches_every_entry_with_its_own_place() -> None:
    hub = QuakeHub(None, None)  # type: ignore[arg-type]
    tokyo, tokyo_rec = _client(None, None, TOKYO)
    osaka, osaka_rec = _client(None, None, OSAKA)
    hub.subscribe(tokyo)
    hub.subscribe(osaka)
    hub._handle(FRAME, NOW)
    assert tokyo.last_quake is not None and tokyo.last_quake.pref_max_scale == 30
    assert osaka.last_quake is not None and osaka.last_quake.pref_max_scale == 10
    assert [t for t, _ in tokyo_rec.events] == ["earthquake"] and [t for t, _ in osaka_rec.events] == ["earthquake"]


def test_one_entry_that_fails_does_not_stop_the_others(caplog) -> None:
    hub = QuakeHub(None, None)  # type: ignore[arg-type]
    broken, _ = _client(None, None, TOKYO)
    broken._quakes.feed = lambda *a, **k: 1 / 0  # type: ignore[method-assign]
    fine, rec = _client(None, None, OSAKA)
    hub.subscribe(broken)
    hub.subscribe(fine)
    hub._handle(FRAME, NOW)
    assert [t for t, _ in rec.events] == ["earthquake"]
    assert any("P2P message skipped" in r.getMessage() for r in caplog.records)


def test_the_connection_state_goes_to_every_entry() -> None:
    hub = QuakeHub(None, None)  # type: ignore[arg-type]
    a, a_rec = _client(None, None, TOKYO)
    b, b_rec = _client(None, None, OSAKA)
    hub.subscribe(a)
    hub.subscribe(b)
    hub.connected = True
    hub._mark_back(NOW)
    assert (a.connected, a.down_since, b.connected, b.down_since) == (True, None, True, None)
    assert a_rec.pings == b_rec.pings == 1
    unsubscribe = hub.subscribe(c := _client(None, None, TOKYO)[0])
    assert (c.connected, c.down_since) == (True, None)  # a late entry takes the state as it is
    unsubscribe()
    unsubscribe()  # twice is harmless
    assert hub.clients == [a, b]


# ---------------------------------------------------------------- one fetch, every entry

async def test_the_history_and_the_tsunami_list_are_fetched_once_for_every_entry(hass: HomeAssistant) -> None:
    msg = _warning_bulletin()
    calls: list[str] = []
    api = _api(calls, history=[FRAME], tsunami=[msg])
    hub = QuakeHub(hass, api)
    tokyo, tokyo_rec = _client(hass, api, TOKYO)
    osaka, _ = _client(hass, api, OSAKA)
    hub.subscribe(tokyo)
    hub.subscribe(osaka)
    with patch("custom_components.jma.quake_ws.dt_util.now", return_value=NOW):
        await hub._backfill_quakes()
    assert tokyo.last_quake is not None and osaka.last_quake is not None
    assert await hub._replay_tsunami_list() is True
    assert calls == [URL_P2P_HISTORY, URL_P2P_TSUNAMI]
    assert tokyo.tsunami.replayed and osaka.tsunami.replayed  # (the 2025 bulletin is too old to announce)
    assert [t for t, _ in tokyo_rec.events] == ["earthquake"]  # the replayed quake, scoped to Tokyo


async def test_a_failed_history_or_list_replays_nothing(hass: HomeAssistant) -> None:
    calls: list[str] = []
    api = _api(calls, history={"not": "a list"}, tsunami={"not": "a list"})
    hub = QuakeHub(hass, api)
    client, rec = _client(hass, api, TOKYO)
    hub.subscribe(client)
    await hub._backfill_quakes()
    assert await hub._replay_tsunami_list() is False
    assert rec.events == [] and client.last_quake is None and not client.tsunami.replayed


async def test_one_entry_whose_tsunami_replay_fails_leaves_the_others(hass: HomeAssistant, caplog) -> None:
    calls: list[str] = []
    api = _api(calls, tsunami=[_warning_bulletin()])
    hub = QuakeHub(hass, api)
    broken, _ = _client(hass, api, TOKYO)
    broken.tsunami.replay = lambda *a: 1 / 0  # type: ignore[method-assign]
    fine, _ = _client(hass, api, TOKYO)
    hub.subscribe(broken)
    hub.subscribe(fine)
    assert await hub._replay_tsunami_list() is True
    assert fine.tsunami.replayed and "P2P tsunami replay skipped" in caplog.text


async def test_the_real_loop_serves_two_entries_over_one_socket(hass: HomeAssistant) -> None:
    calls: list[str] = []
    connects = {"n": 0}
    hold = asyncio.Event()

    def ws_connect(*_a: Any, **_k: Any) -> Any:
        connects["n"] += 1
        return _FrameSocket([json.dumps(FRAME, ensure_ascii=False), "not json"], hold)

    api = _api(calls)
    api.session = NS(ws_connect=ws_connect)
    hub = QuakeHub(hass, api)
    tokyo, _ = _client(hass, api, TOKYO)
    osaka, _ = _client(hass, api, OSAKA)
    hub.subscribe(tokyo)
    hub.subscribe(osaka)
    task = asyncio.ensure_future(_HUB_RUN(hub))
    try:
        await _yield_loop(100)
        assert connects["n"] == 1 and tokyo.connected and osaka.connected
        assert tokyo.last_quake is not None and osaka.last_quake is not None
        assert tokyo.last_message is not None and tokyo.last_message == osaka.last_message == hub.last_message
        assert calls.count(URL_P2P_HISTORY) == 1 and calls.count(URL_P2P_TSUNAMI) == 1
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_an_outage_is_one_warning_whatever_the_number_of_entries(hass: HomeAssistant, caplog) -> None:
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise OSError("refused")

    hub = QuakeHub(hass, NS(session=NS(ws_connect=refuse), get_json=AsyncMock(return_value=[])))
    for place in (TOKYO, OSAKA, TOKYO):
        hub.subscribe(_client(hass, None, place)[0])
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) >= 3:
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    hub._retry_sleep = wait
    with caplog.at_level(logging.DEBUG, logger="custom_components.jma.quake_ws"):
        task = asyncio.ensure_future(_HUB_RUN(hub))
        await _yield_loop(50)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert len(waits) == 3
    assert all(base <= w <= base * 1.25 for w, base in zip(waits, (1, 2, 4), strict=True))
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "P2P earthquake connection cannot be opened: refused; retrying"]


# ---------------------------------------------------------------- subscribing and the last one out

async def test_the_first_subscriber_opens_the_connection_and_the_last_closes_it(hass: HomeAssistant) -> None:
    with patch("custom_components.jma.quake_ws.QuakeHub.run", new=AsyncMock()):
        a, _ = _client(hass, None, TOKYO)
        b, _ = _client(hass, None, OSAKA)
        release_a = async_subscribe(hass, None, a)  # type: ignore[arg-type]
        hub = hass.data[DOMAIN][HUB_KEY]
        release_b = async_subscribe(hass, None, b)  # type: ignore[arg-type]
        assert hass.data[DOMAIN][HUB_KEY] is hub and hub.clients == [a, b]
        await hass.async_block_till_done()
        release_a()
        assert hass.data[DOMAIN][HUB_KEY] is hub and hub.clients == [b]
        release_b()
        assert HUB_KEY not in hass.data[DOMAIN]
        release_b()  # a second release is harmless and closes nothing else
        await hass.async_block_till_done()


async def test_an_entry_that_comes_while_connected_catches_up_for_itself(hass: HomeAssistant) -> None:
    msg = _warning_bulletin()
    calls: list[str] = []
    api = _api(calls, history=[FRAME], tsunami=[msg])
    with patch("custom_components.jma.quake_ws.QuakeHub.run", new=AsyncMock()):
        first, _ = _client(hass, api, TOKYO)
        release_first = async_subscribe(hass, api, first)
        hub = hass.data[DOMAIN][HUB_KEY]
        hub.connected = True
        late, _ = _client(hass, api, OSAKA)
        with patch("custom_components.jma.quake_ws.dt_util.now", return_value=NOW):
            release_late = async_subscribe(hass, api, late)
            await hass.async_block_till_done()
        assert late.connected is True and late.last_quake is not None and late.tsunami.replayed
        assert first.last_quake is None  # only the late entry asked
        assert sorted(calls) == sorted([URL_P2P_HISTORY, URL_P2P_TSUNAMI])
        release_late()
        release_first()
        await hass.async_block_till_done()


async def test_a_catch_up_still_out_is_cancelled_with_its_entry(hass: HomeAssistant) -> None:
    gate = asyncio.Event()

    async def slow(url: str, params: Any = None) -> Any:
        await gate.wait()
        return []

    api = NS(session=None, get_json=slow)
    with patch("custom_components.jma.quake_ws.QuakeHub.run", new=AsyncMock()):
        keep, _ = _client(hass, api, TOKYO)
        release_keep = async_subscribe(hass, api, keep)
        hass.data[DOMAIN][HUB_KEY].connected = True
        late, _ = _client(hass, api, OSAKA)
        release_late = async_subscribe(hass, api, late)
        await asyncio.sleep(0)
        release_late()
        await hass.async_block_till_done()
        assert not late.tsunami.replayed
        release_keep()
        await hass.async_block_till_done()


async def test_the_catch_up_of_one_entry_fetches_for_that_entry_alone_and_retries_the_list(
        hass: HomeAssistant) -> None:
    """A tsunami list that does not answer is asked for again every TSUNAMI_RETRY_S (review of 0.9.0: it was asked
    once, and the entry's tsunami sensor stayed unknown until the shared connection dropped)."""
    calls: list[str] = []
    answers: list[Any] = [{"not": "a list"}, {"not": "a list"}, [_warning_bulletin()]]

    async def get_json(url: str, params: Any = None) -> Any:
        calls.append(url)
        return [FRAME] if url == URL_P2P_HISTORY else answers.pop(0)

    client, _ = _client(hass, NS(session=None, get_json=get_json), TOKYO)
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    client._retry_sleep = wait
    with patch("custom_components.jma.quake_ws.dt_util.now", return_value=NOW):
        await client.catch_up()
    assert client.last_quake is not None and client.tsunami.replayed
    assert calls.count(URL_P2P_HISTORY) == 1 and calls.count(URL_P2P_TSUNAMI) == 3
    assert waits == [TSUNAMI_RETRY_S, TSUNAMI_RETRY_S]


async def test_an_older_hub_snapshot_cannot_finish_a_late_subscribers_catch_up() -> None:
    pending = asyncio.Event()
    release = asyncio.Event()

    async def old_snapshot(url, params):
        pending.set()
        await release.wait()
        return []

    hub = QuakeHub(None, NS(get_json=old_snapshot))
    hub.connected = True
    early, _ = _client(None, None, TOKYO)
    hub.subscribe(early)
    old = asyncio.gather(hub._backfill_quakes(), hub._replay_tsunami_list())
    await pending.wait()
    hub._handle(FRAME, NOW)
    late, rec = _client(None, _api([], history=[FRAME], tsunami=[_warning_bulletin()]), TOKYO)
    hub.subscribe(late)
    release.set()
    await old
    assert early.tsunami.replayed and not late.tsunami.replayed
    with patch("custom_components.jma.quake_ws.dt_util.now", return_value=NOW):
        await late.catch_up()
    assert [name for name, _ in rec.events] == ["earthquake"]
    assert late.tsunami.replayed


async def test_late_subscriber_retries_bad_history_independently() -> None:
    calls = []
    replies = iter([{}, [None], [None, FRAME]])
    waits = []

    async def get_json(url, params):
        calls.append(url)
        return next(replies) if url == URL_P2P_HISTORY else []

    async def wait(seconds):
        waits.append(seconds)
        assert len(waits) <= 2

    client, rec = _client(None, NS(get_json=get_json), TOKYO)
    client.connected = True
    client._retry_sleep = wait
    with patch("custom_components.jma.quake_ws.dt_util.now", return_value=NOW):
        await client.catch_up()
    assert calls.count(URL_P2P_TSUNAMI) == 1 and calls.count(URL_P2P_HISTORY) == 3
    assert waits == [HISTORY_RETRY_S] * 2
    assert [name for name, _ in rec.events] == ["earthquake"]


@pytest.mark.parametrize("failed", [URL_P2P_HISTORY, URL_P2P_TSUNAMI])
async def test_catch_up_yields_to_a_reconnect_during_retry(failed: str) -> None:
    calls = []
    client, _ = _client(None, _api(calls, history={} if failed == URL_P2P_HISTORY else [],
                                   tsunami={} if failed == URL_P2P_TSUNAMI else []), TOKYO)
    client.connected = True

    async def reconnect(seconds):
        await asyncio.sleep(0)
        client.connection_changed(False, NOW)
        client.connection_changed(True, None)
        assert len(calls) <= 2

    client._retry_sleep = reconnect
    await client.catch_up()
    assert calls.count(failed) == 1


def test_an_undated_quake_replay_neither_alerts_nor_consumes_the_live_id() -> None:
    client, rec = _client(None, None, TOKYO)
    client.handle({**FRAME, "earthquake": {}}, NOW, backfill=True)
    assert rec.events == []
    client.handle(FRAME, NOW)
    assert [name for name, _ in rec.events] == ["earthquake"]


async def test_the_catch_up_stops_when_the_hub_has_replayed_the_list(hass: HomeAssistant) -> None:
    calls: list[str] = []
    api = _api(calls, tsunami={"not": "a list"})
    client, _ = _client(hass, api, TOKYO)

    async def hub_replays_meanwhile(seconds: float) -> None:
        client.tsunami.replayed = True

    client._retry_sleep = hub_replays_meanwhile
    await client.catch_up()
    assert calls.count(URL_P2P_TSUNAMI) == 1
