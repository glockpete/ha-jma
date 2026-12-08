"""No route to JMA is UpdateFailedUnreachable (Home Assistant 2026.12: logged at INFO); a file that arrived but did not
parse stays a plain UpdateFailed (logged at ERROR). On Home Assistant before 2026.12 both are UpdateFailed."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed, UpdateFailedUnreachable
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.jma.const import (
    INTERVAL_TYPHOON,
    URL_AMEDAS_LATEST,
    URL_AMEDAS_POINT,
    URL_FORECAST,
    URL_HIMAWARI_TIMES,
    URL_NOWC_TIMES,
    URL_RASRF_TIMES,
    URL_RISK_TIMES,
    URL_TYPHOON_TARGET,
    URL_WARNINGS,
)

from .conftest import mock_jma, setup

ROOT = Path(__file__).parents[1]
POINT = URL_AMEDAS_POINT.format(station="44132", ymd="20260926", hh="12")  # the tests' place has one station
LAYER_LISTS = (URL_NOWC_TIMES.format(n="N3"), URL_RISK_TIMES, URL_RASRF_TIMES, URL_HIMAWARI_TIMES)


def _fetch_errors(records: list[logging.LogRecord], name: str) -> list[str]:
    return [r.getMessage() for r in records if r.levelno >= logging.ERROR and name in r.getMessage()]


async def test_an_http_error_at_start_is_unreachable_and_logged_at_info(
    tokyo: HomeAssistant, aioclient_mock, entry, caplog
) -> None:
    aioclient_mock.get(URL_TYPHOON_TARGET, status=503)  # registered first: answers instead of the sample
    mock_jma(aioclient_mock)
    with caplog.at_level(logging.INFO):
        await setup(tokyo, entry)
    typhoon = entry.runtime_data.typhoon
    assert typhoon.last_update_success is False
    assert isinstance(typhoon.last_exception, UpdateFailedUnreachable)
    assert "HTTP 503" in str(typhoon.last_exception)
    assert any("jma typhoon is unavailable" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)
    assert _fetch_errors(caplog.records, "jma typhoon") == []


@pytest.mark.parametrize("status", [403, 410])  # (a 404 of the typhoon list reads as "no storm", by design)
async def test_a_refused_or_moved_url_stays_an_error(
    tokyo: HomeAssistant, aioclient_mock, entry, caplog, status
) -> None:
    """403/410 (and 404, where a file must exist) say JMA moved or blocked the file: someone must look, so it is not an outage."""
    aioclient_mock.get(URL_TYPHOON_TARGET, status=status)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    typhoon = entry.runtime_data.typhoon
    assert type(typhoon.last_exception) is UpdateFailed
    assert _fetch_errors(caplog.records, "jma typhoon")


async def test_a_file_that_does_not_parse_stays_an_error(tokyo: HomeAssistant, aioclient_mock, entry, caplog) -> None:
    aioclient_mock.get(URL_TYPHOON_TARGET, text="<html>maintenance</html>")
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    typhoon = entry.runtime_data.typhoon
    assert typhoon.last_update_success is False
    assert type(typhoon.last_exception) is UpdateFailed
    assert _fetch_errors(caplog.records, "jma typhoon")


async def test_map_layers_unreachable_only_when_no_list_could_be_fetched(
    tokyo: HomeAssistant, aioclient_mock, entry
) -> None:
    for url in LAYER_LISTS:
        aioclient_mock.get(url, status=502)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    assert isinstance(entry.runtime_data.layers.last_exception, UpdateFailedUnreachable)


async def test_map_layers_with_a_list_that_did_not_parse_is_not_unreachable(
    tokyo: HomeAssistant, aioclient_mock, entry
) -> None:
    for url in LAYER_LISTS[1:]:
        aioclient_mock.get(url, status=502)
    aioclient_mock.get(LAYER_LISTS[0], json={"not": "a list"})  # N3 arrived, in a shape the parser refuses
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    assert type(layers.last_exception) is UpdateFailed


def test_before_2026_12_the_fallback_is_plain_update_failed() -> None:
    """Home Assistant 2026.9 to 2026.11 has no UpdateFailedUnreachable: the import falls back. Run in a child process
    with the name removed, so this process keeps its own modules."""
    code = (
        "import homeassistant.helpers.update_coordinator as uc\n"
        "del uc.UpdateFailedUnreachable\n"
        "from custom_components.jma import coordinator\n"
        "assert coordinator.UpdateFailedUnreachable is uc.UpdateFailed\n"
        "print('fallback ok')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    assert "fallback ok" in out.stdout


@pytest.mark.parametrize("status", [404, 500])
async def test_the_core_feeds_unreachable_at_start_still_raise_not_ready(
    tokyo: HomeAssistant, aioclient_mock, entry, status
) -> None:
    """The setup's own 'no route to JMA' check (ConfigEntryNotReady, jma_unreachable) still sees the fetch errors."""
    for url in (URL_FORECAST.format(office="130000"), URL_WARNINGS.format(office="130000"),
                URL_AMEDAS_LATEST, URL_NOWC_TIMES.format(n="N1")):
        aioclient_mock.get(url, status=status)
    mock_jma(aioclient_mock)
    entry.add_to_hass(tokyo)
    assert not await tokyo.config_entries.async_setup(entry.entry_id)
    assert entry.state.name == "SETUP_RETRY"


async def test_amedas_with_both_point_files_down_is_unreachable(tokyo: HomeAssistant, aioclient_mock, entry) -> None:
    aioclient_mock.get(POINT, status=503)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    amedas = entry.runtime_data.amedas
    assert isinstance(amedas.last_exception, UpdateFailedUnreachable)


async def test_amedas_with_a_point_file_that_does_not_parse_is_an_error(
    tokyo: HomeAssistant, aioclient_mock, entry
) -> None:
    aioclient_mock.get(POINT, json=["not", "a", "point", "file"])
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    assert type(entry.runtime_data.amedas.last_exception) is UpdateFailed


async def test_a_run_with_a_parse_error_in_it_ends_as_an_error(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer, caplog
) -> None:
    """Inside the keep-last-good window a changed file is quiet; when the run ends on an outage it is still an ERROR."""
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    typhoon = entry.runtime_data.typhoon
    for body in ("<html>changed</html>", None, None, None):
        aioclient_mock.clear_requests()
        if body is None:
            aioclient_mock.get(URL_TYPHOON_TARGET, status=503)
        else:
            aioclient_mock.get(URL_TYPHOON_TARGET, text=body)
        mock_jma(aioclient_mock)
        freezer.tick(INTERVAL_TYPHOON + timedelta(seconds=1))
        async_fire_time_changed(tokyo)
        await tokyo.async_block_till_done()
    assert typhoon.last_update_success is False
    assert type(typhoon.last_exception) is UpdateFailed
    assert _fetch_errors(caplog.records, "jma typhoon")


async def test_a_changed_file_after_an_outage_is_logged_once_as_a_warning(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer, caplog
) -> None:
    aioclient_mock.get(URL_TYPHOON_TARGET, status=503)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    typhoon = entry.runtime_data.typhoon
    assert isinstance(typhoon.last_exception, UpdateFailedUnreachable)
    for _ in range(2):
        aioclient_mock.clear_requests()
        aioclient_mock.get(URL_TYPHOON_TARGET, text="<html>changed</html>")
        mock_jma(aioclient_mock)
        freezer.tick(INTERVAL_TYPHOON + timedelta(seconds=1))
        async_fire_time_changed(tokyo)
        await tokyo.async_block_till_done()
    warned = [r for r in caplog.records
              if r.levelno == logging.WARNING and "answers again but cannot be read" in r.getMessage()]
    assert len(warned) == 1
    assert type(typhoon.last_exception) is UpdateFailed
