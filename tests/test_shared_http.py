"""The shared HTTP layer (api.py SharedHttp): conditional GETs, one request for the same file, and the nationwide files
asked for once per poll round whatever the number of entries."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from http import HTTPStatus
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant.common import MockConfigEntry

from custom_components.jma import api as api_module
from custom_components.jma.api import FRESH_S, SHARED_KEY, JmaApi, SharedHttp, async_shared_http
from custom_components.jma.const import (
    DOMAIN,
    URL_JAPAN_FORECAST,
    URL_P2P_HISTORY,
    URL_P2P_TSUNAMI,
    URL_TYPHOON_TARGET,
    URL_VOLCANO_LIST,
    URL_VOLCANO_WARNINGS,
)
from custom_components.jma.errors import JmaFetchError

from .conftest import ENTRY_DATA, mock_jma, setup

URL = "https://www.jma.go.jp/bosai/example.json"


def _sent(aioclient_mock, url: str = URL) -> list[dict[str, str]]:
    return [dict(headers or {}) for _method, called, _data, headers in aioclient_mock.mock_calls if str(called) == url]


# ---------------------------------------------------------------- conditional GETs

async def test_an_etag_is_sent_back_and_a_304_returns_the_kept_body(hass: HomeAssistant, aioclient_mock) -> None:
    shared = SharedHttp()
    api = JmaApi(async_get_clientsession(hass), shared)
    aioclient_mock.get(URL, json={"v": 1}, headers={"ETag": '"abc"', "Last-Modified": "Mon, 30 Nov 2026 00:00:00 GMT"})
    assert await api.get_json(URL) == {"v": 1}
    assert "If-None-Match" not in _sent(aioclient_mock)[0]
    aioclient_mock.clear_requests()
    aioclient_mock.get(URL, status=HTTPStatus.NOT_MODIFIED)
    assert await api.get_json(URL) == {"v": 1}
    headers = _sent(aioclient_mock)[0]
    assert headers["If-None-Match"] == '"abc"' and headers["If-Modified-Since"] == "Mon, 30 Nov 2026 00:00:00 GMT"
    assert shared.not_modified == 1


async def test_a_late_304_does_not_restore_an_evicted_body(monkeypatch) -> None:
    monkeypatch.setattr(api_module, "CONDITIONAL_MAX", 1)
    shared = SharedHttp()
    shared.remember((URL, "None", True), '"old"', None, b"old")
    session = MagicMock()

    async def reply():
        shared.remember(("other", "None", True), '"new"', None, b"newer")
        return MagicMock(status=HTTPStatus.NOT_MODIFIED, headers={})

    session.get.return_value.__aenter__.side_effect = reply
    assert await JmaApi(session, shared).get_text(URL) == "old"
    assert list(shared.validators) == [("other", "None", True)]
    assert shared._validator_bytes == len(b"newer")


async def test_last_modified_alone_is_enough(hass: HomeAssistant, aioclient_mock) -> None:
    shared = SharedHttp()
    api = JmaApi(async_get_clientsession(hass), shared)
    aioclient_mock.get(URL, text="a", headers={"Last-Modified": "Mon, 30 Nov 2026 00:00:00 GMT"})
    assert await api.get_text(URL) == "a"
    aioclient_mock.clear_requests()
    aioclient_mock.get(URL, status=HTTPStatus.NOT_MODIFIED)
    assert await api.get_text(URL) == "a"
    assert "If-None-Match" not in _sent(aioclient_mock)[0]


async def test_a_304_without_a_kept_body_is_a_fetch_error(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(URL, status=HTTPStatus.NOT_MODIFIED)
    with pytest.raises(JmaFetchError, match="HTTP 304"):
        await JmaApi(async_get_clientsession(hass), SharedHttp()).get_text(URL)


async def test_an_answer_without_validators_or_a_binary_body_is_not_kept(hass: HomeAssistant, aioclient_mock) -> None:
    shared = SharedHttp()
    api = JmaApi(async_get_clientsession(hass), shared)
    aioclient_mock.get(URL, text="plain")
    aioclient_mock.get(URL + ".png", content=b"png", headers={"ETag": '"t"'})
    await api.get_text(URL)
    await api.get_bytes(URL + ".png")
    assert not shared.validators
    without_layer = JmaApi(async_get_clientsession(hass))  # the config flow's: no layer at all
    assert await without_layer.get_text(URL) == "plain"


def test_the_kept_bodies_are_bounded(monkeypatch) -> None:
    monkeypatch.setattr(api_module, "CONDITIONAL_MAX", 3)
    monkeypatch.setattr(api_module, "CONDITIONAL_MAX_BYTES", 40)
    shared = SharedHttp()
    for i in range(5):
        shared.remember((f"u{i}", "None", True), f'"{i}"', None, b"x" * 5)
    assert [k[0] for k in shared.validators] == ["u2", "u3", "u4"]
    shared.remember(("big", "None", True), '"b"', None, b"x" * 11)  # over a quarter of the byte limit: not kept
    assert ("big", "None", True) not in shared.validators
    shared.remember(("u3", "None", True), None, None, b"")  # no validator any more: dropped
    assert ("u3", "None", True) not in shared.validators
    for i in range(3):
        shared.remember((f"w{i}", "None", True), f'"{i}"', None, b"x" * 9)
    assert sum(len(v[2]) for v in shared.validators.values()) <= 40


# ---------------------------------------------------------------- one request for the same file

class _Slow(JmaApi):
    """A request that takes a turn of the loop, so that a second one can come while it is under way."""

    def __init__(self, shared: SharedHttp, answer: Any) -> None:
        super().__init__(None, shared)  # type: ignore[arg-type]
        self.calls = 0
        self.answer = answer

    async def _request(self, url: str, params: Any, conditional: bool) -> tuple[int, bytes]:
        self.calls += 1
        await asyncio.sleep(0)
        if isinstance(self.answer, Exception):
            raise self.answer
        return 200, self.answer


async def test_requests_under_way_for_the_same_file_are_joined() -> None:
    shared = SharedHttp()
    api = _Slow(shared, b'{"v": 1}')
    first, second = await asyncio.gather(api.get_json(URL), api.get_json(URL))
    assert first == second == {"v": 1}
    assert api.calls == 1 and shared.joined == 1 and not shared.inflight


async def test_a_joined_request_shares_the_error() -> None:
    shared = SharedHttp()
    api = _Slow(shared, JmaFetchError("timeout"))
    results = await asyncio.gather(api.get_json(URL), api.get_json(URL), return_exceptions=True)
    assert all(isinstance(r, JmaFetchError) for r in results) and api.calls == 1 and not shared.inflight


async def test_a_waiter_whose_owner_is_cancelled_asks_for_itself(hass: HomeAssistant) -> None:
    shared = SharedHttp()
    gate = asyncio.Event()
    calls: list[str] = []

    class Api(JmaApi):
        async def _request(self, url: str, params: Any, conditional: bool) -> tuple[int, bytes]:
            calls.append(url)
            if len(calls) == 1:
                await gate.wait()  # the owner hangs until cancelled
            return 200, b"ok"

    api = Api(None, shared)  # type: ignore[arg-type]
    owner = asyncio.ensure_future(api.get_text(URL))
    await asyncio.sleep(0)
    waiter = asyncio.ensure_future(api.get_text(URL))
    await asyncio.sleep(0)
    owner.cancel()
    assert await waiter == "ok" and len(calls) == 2
    with pytest.raises(asyncio.CancelledError):
        await owner


async def test_answers_are_reused_for_a_minute_only_while_two_entries_share(
        hass: HomeAssistant, aioclient_mock, freezer) -> None:
    data: dict[str, Any] = {}
    shared, release_one = async_shared_http(data)
    api = JmaApi(async_get_clientsession(hass), shared)
    aioclient_mock.get(URL, json={"v": 1})
    await api.get_json(URL)
    await api.get_json(URL)
    assert len(_sent(aioclient_mock)) == 2  # one entry: every poll asks (the answer is kept all the same)
    again, release_two = async_shared_http(data)
    assert again is shared and shared.users == 2
    await api.get_json(URL)
    await api.get_json(URL)
    assert len(_sent(aioclient_mock)) == 2  # two entries: an ask within the minute is answered from the last one
    freezer.tick(timedelta(seconds=FRESH_S + 1))
    await api.get_json(URL)
    assert len(_sent(aioclient_mock)) == 3  # older than a minute: asked again
    release_two()
    release_two()  # a second release of the same entry counts once
    assert shared.users == 1 and data[SHARED_KEY] is shared
    release_one()
    assert SHARED_KEY not in data


def test_the_fresh_answers_are_bounded(monkeypatch) -> None:
    monkeypatch.setattr(api_module, "FRESH_MAX", 2)
    monkeypatch.setattr(api_module, "FRESH_MAX_BYTES", 10)
    shared = SharedHttp()
    for i in range(4):
        shared.keep_fresh((f"u{i}", "None", False), 200, b"x")
    assert [k[0] for k in shared.fresh] == ["u2", "u3"]
    shared.keep_fresh(("u3", "None", False), 200, b"y" * 4)  # the same file again: replaced, not added
    shared.keep_fresh(("big", "None", False), 200, b"z" * 9)
    assert list(shared.fresh) == [("big", "None", False)]
    shared.users = 1
    assert shared.fresh_answer(("big", "None", False)) is None  # kept, but not reused by one entry alone


# ---------------------------------------------------------------- the entries

async def test_two_entries_ask_for_the_nationwide_files_once(tokyo: HomeAssistant, aioclient_mock) -> None:
    hass = tokyo
    mock_jma(aioclient_mock)
    first = MockConfigEntry(domain=DOMAIN, title="JMA One", unique_id="1310100", data=ENTRY_DATA, minor_version=2)
    await setup(hass, first)
    aioclient_mock.mock_calls.clear()
    second = MockConfigEntry(domain=DOMAIN, title="JMA Two", unique_id="1310200",
                             data={**ENTRY_DATA, "area": "1310200"}, minor_version=2)
    await setup(hass, second)
    shared = hass.data[DOMAIN][SHARED_KEY]
    assert shared.users == 2 and first.runtime_data.api.shared is second.runtime_data.api.shared is shared
    # the second entry's start is within the minute of the first's: the nationwide files are not asked again ...
    asked = [str(url) for _m, url, *_ in aioclient_mock.mock_calls]
    for url in (URL_TYPHOON_TARGET, URL_VOLCANO_WARNINGS, URL_JAPAN_FORECAST):
        assert url not in asked, url
    assert URL_VOLCANO_LIST not in asked
    # ... and both entries read them
    assert second.runtime_data.japan.last_update_success and second.runtime_data.volcano.last_update_success
    from custom_components.jma.diagnostics import async_get_config_entry_diagnostics
    http = (await async_get_config_entry_diagnostics(hass, second))["http"]
    assert http["entries"] == 2 and http["joined"] > 0 and http["not_modified"] == 0
    assert await hass.config_entries.async_unload(first.entry_id)
    assert shared.users == 1
    assert await hass.config_entries.async_unload(second.entry_id)
    assert SHARED_KEY not in hass.data[DOMAIN]


# ---------------------------------------------------------------- review of 0.9.0

@pytest.mark.parametrize("url", [URL_P2P_HISTORY, URL_P2P_TSUNAMI])
async def test_a_quick_reconnect_reads_messages_published_since_the_last_connection(url: str) -> None:
    shared = SharedHttp(now=lambda: 0.0)
    shared.users = 2
    api = _Slow(shared, b"[]")
    assert await api.get_json(url) == []
    api.answer = b'[{"id":"during-outage"}]'
    assert await api.get_json(url) == [{"id": "during-outage"}]
    assert api.calls == 2
    if url == URL_P2P_HISTORY:
        # An older history request that is still in flight cannot satisfy a reconnect.
        await asyncio.gather(api.get_json(url), api.get_json(url))
        assert api.calls == 4


async def test_tsunami_catch_up_shares_only_a_request_that_has_not_started(monkeypatch) -> None:
    shared = SharedHttp()
    hub = JmaApi(MagicMock(), shared)
    late = JmaApi(MagicMock(), shared)
    started, finish = asyncio.Event(), asyncio.Event()
    sent = 0

    async def snapshot(_url, _params, conditional):
        nonlocal sent
        assert not conditional
        sent += 1
        if sent == 1:
            started.set()
            await finish.wait()
            return 200, b'["old"]'
        return 200, b'["fresh"]'

    monkeypatch.setattr(hub, "_request", snapshot)
    monkeypatch.setattr(late, "_request", snapshot)

    first = asyncio.create_task(hub.get_json(URL_P2P_TSUNAMI))
    try:
        await started.wait()
        assert await asyncio.gather(*(late.get_json(URL_P2P_TSUNAMI) for _ in range(10))) == [["fresh"]] * 10
        assert sent == 2
    finally:
        finish.set()
        assert await first == ["old"]


@pytest.mark.parametrize("reload_last_entry", [False, True])
async def test_staggered_tsunami_requests_wait_for_the_rolling_budget(monkeypatch, reload_last_entry) -> None:
    clock = 0.0
    monkeypatch.setattr(api_module, "time", MagicMock(monotonic=lambda: clock))
    api = _Slow(SharedHttp(), b"[]")
    domain_data = {}
    delays = []

    async def ask():
        if not reload_last_entry:
            return await api.get_json(URL_P2P_TSUNAMI)
        api.shared, release = async_shared_http(domain_data)
        try:
            return await api.get_json(URL_P2P_TSUNAMI)
        finally:
            release()
            assert SHARED_KEY not in domain_data

    async def advance(seconds: float) -> None:
        nonlocal clock
        if seconds:
            delays.append(seconds)
            # History must remain available while this feed is waiting for its quota.
            assert await api.get_json(URL_P2P_HISTORY) == []
            clock += seconds
        await asyncio.sleep(0)

    monkeypatch.setattr(api_module, "sleep", advance)
    for _ in range(10):
        assert await ask() == []
        clock += 1.0
    assert delays == [] and api.calls == 10
    assert await ask() == []
    assert delays == [50.0] and clock == 60.0 and api.calls == 12


@pytest.mark.parametrize("cancel_owner", [True, False])
async def test_a_cancelled_tsunami_caller_leaves_other_waiters_working(monkeypatch, cancel_owner) -> None:
    api = _Slow(SharedHttp(), b"[]")
    started, finish = asyncio.Event(), asyncio.Event()
    sent = 0

    async def snapshot(_url, _params, _conditional):
        nonlocal sent
        sent += 1
        if sent == 1:
            started.set()
            await finish.wait()
        return 200, b"[]"

    monkeypatch.setattr(api, "_request", snapshot)
    callers = [asyncio.create_task(api.get_json(URL_P2P_TSUNAMI)) for _ in range(3)]
    await started.wait()
    cancelled = callers.pop(0 if cancel_owner else 1)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    finish.set()
    assert await asyncio.gather(*callers) == [[], []]
    assert sent == (2 if cancel_owner else 1)


async def test_an_error_or_a_404_is_never_reused() -> None:
    """A 503 of JMA or a tile not on the CDN yet (404) is asked for again by the next entry, not served for 30 s."""
    shared = SharedHttp()
    shared.users = 2
    class Failing(JmaApi):
        status = 503
        calls = 0

        async def _request(self, url: str, params: Any, conditional: bool) -> tuple[int, bytes]:
            self.calls += 1
            return self.status, b"error"

    for status in (503, 404):
        api = Failing(None, shared)  # type: ignore[arg-type]
        api.status = status
        await api._get(URL, None)
        await api._get(URL, None)
        assert api.calls == 2 and not shared.fresh, status


def test_the_reuse_window_is_under_the_shortest_poll_and_monotonic() -> None:
    from custom_components.jma.const import INTERVAL_WARNINGS
    assert FRESH_S * 2 <= INTERVAL_WARNINGS.total_seconds()  # an entry's own next poll never finds its answer
    clock = {"t": 1000.0}
    shared = SharedHttp(now=lambda: clock["t"])
    shared.users = 2
    shared.keep_fresh(("u", "None", False), 200, b"x")
    clock["t"] += FRESH_S - 1
    assert shared.fresh_answer(("u", "None", False)) == (200, b"x")
    clock["t"] += 2
    assert shared.fresh_answer(("u", "None", False)) is None


async def test_get_bytes_can_be_conditional(hass: HomeAssistant, aioclient_mock) -> None:
    """The typhoon list and the WBGT file are fetched with get_bytes (a 404 is "none"); they keep their validators."""
    shared = SharedHttp()
    api = JmaApi(async_get_clientsession(hass), shared)
    aioclient_mock.get(URL, content=b"csv", headers={"ETag": '"w"'})
    assert await api.get_bytes(URL, conditional=True) == b"csv"
    aioclient_mock.clear_requests()
    aioclient_mock.get(URL, status=HTTPStatus.NOT_MODIFIED)
    assert await api.get_bytes(URL, conditional=True) == b"csv"
    assert _sent(aioclient_mock)[0]["If-None-Match"] == '"w"'
