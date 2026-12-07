"""No route to JMA is UpdateFailedUnreachable (Home Assistant 2026.12: logged at INFO); a file that arrived but did not
parse stays a plain UpdateFailed (logged at ERROR). On Home Assistant before 2026.12 both are UpdateFailed."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed, UpdateFailedUnreachable

from custom_components.jma.const import (
    URL_AMEDAS_LATEST,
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
    assert layers._fetch_failed == {"risk": True, "rasrf": True, "himawari": True, "n3": False}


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
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=False)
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
