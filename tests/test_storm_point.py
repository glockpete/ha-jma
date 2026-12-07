"""雷活動度 (thns) and 竜巻発生確度 (trns) read at the configured place: palette, frames, coordinator, sensors."""

from __future__ import annotations

import asyncio
import io
import logging
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from PIL import Image

from custom_components.jma.errors import JmaParseError
from custom_components.jma.parse_layers import n3_frames, storm_level_at, storm_nowcast, storm_point_frames

from .conftest import STORM_PX, STORM_PY, mock_jma, setup
from .helpers import load_json

EVENING = "2026-09-27T14:12:00+00:00"  # 12 minutes after the newest N3 frame of targetTimes_N3_b.json
THUNDER = "sensor.jma_chiyoda_thunder_activity"
TORNADO = "sensor.jma_chiyoda_tornado_potential"
# JMA's legend, written out here rather than read from const.py, so a changed constant fails a test.
THUNDER_LEGEND = {(255, 245, 0): 1, (255, 170, 0): 2, (255, 40, 0): 3, (200, 0, 255): 4}
TORNADO_LEGEND = {(250, 245, 0): 1, (255, 40, 0): 2}
FRAMES = storm_point_frames(n3_frames(load_json("targetTimes_N3_b.json"), "thns"))


def _solid(rgba: tuple[int, int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (256, 256), rgba).save(buf, "PNG")
    return buf.getvalue()


def _dot(rgb: tuple[int, int, int], x: int, y: int) -> bytes:
    """A transparent tile with one opaque pixel."""
    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    img.putpixel((x, y), (*rgb, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ---------- palette ----------

@pytest.mark.parametrize(("element", "palette"), [("thns", THUNDER_LEGEND), ("trns", TORNADO_LEGEND)])
def test_every_legend_colour_reads_its_level(element, palette) -> None:
    for rgb, level in palette.items():
        assert storm_level_at(_solid((*rgb, 255)), 100, 100, element) == level


def test_transparent_is_zero_and_an_unknown_colour_is_unread_and_logged(caplog) -> None:
    assert storm_level_at(_solid((0, 0, 0, 0)), 100, 100, "thns") == 0
    with caplog.at_level(logging.INFO, logger="custom_components.jma.parse_layers"):
        assert storm_level_at(_solid((10, 200, 10, 255)), 100, 100, "trns") is None
        # one odd pixel next to a known level: unread too, never a lower level
        assert storm_level_at(_dot((10, 200, 11), 100, 101), 100, 100, "thns") is None
    assert "Unlisted trns colour (10, 200, 10)" in caplog.text
    # a grey placeholder tile served with HTTP 200 is not "no thunder"
    assert storm_level_at(_solid((128, 128, 128, 255)), 100, 100, "thns") is None


def test_a_near_colour_reads_as_its_legend_level() -> None:
    assert storm_level_at(_solid((252, 168, 3, 255)), 100, 100, "thns") == 2


def test_the_block_takes_the_highest_level_within_one_pixel() -> None:
    assert storm_level_at(_dot((200, 0, 255), 101, 99), 100, 100, "thns") == 4
    assert storm_level_at(_dot((200, 0, 255), 102, 100), 100, 100, "thns") == 0  # two pixels away: outside


def test_not_a_tile_is_a_parse_error() -> None:
    with pytest.raises(JmaParseError):
        storm_level_at(b"<html>busy</html>", 1, 1, "thns")


# ---------- frames and the reading ----------

def test_point_frames_are_the_newest_observed_frame_and_its_forecasts() -> None:
    assert FRAMES[0] == {"basetime": "20260927140000", "validtime": "20260927140000"}
    assert [f["validtime"][8:12] for f in FRAMES] == ["1400", "1410", "1420", "1430", "1440", "1450", "1500"]
    assert {f["basetime"] for f in FRAMES} == {"20260927140000"}
    assert storm_point_frames([]) == []
    # forecasts of an older run only: nothing observed, nothing to read
    assert storm_point_frames([{"basetime": "20260927130000", "validtime": "20260927131000"}]) == []


def test_storm_nowcast_state_max_and_unread() -> None:
    r = storm_nowcast("20260927140000", [("20260927140000", 1), ("20260927141000", 3),
                                         ("20260927142000", None), ("20260927143000", 2)])
    assert (r.now, r.max_next_hour, r.unread) == (1, 3, 1)
    assert r.series[0] == {"time": "2026-09-27T14:00:00+00:00", "level": 1}
    assert r.series[2]["level"] is None
    only_now = storm_nowcast("20260927140000", [("20260927140000", 0)])
    assert (only_now.now, only_now.max_next_hour, only_now.unread) == (0, None, 0)


# ---------- coordinator and sensors ----------

async def test_calm_tiles_give_zero_now_and_next_hour(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    # the z8 tile of the tests' place, written out: a changed zoom or template fails here
    asked = {str(url) for _method, url, _data, _headers in aioclient_mock.mock_calls}
    assert ("https://www.jma.go.jp/bosai/jmatile/data/nowc/20260927140000/none/20260927140000/surf/thns/8/227/100.png"
            in asked)
    assert ("https://www.jma.go.jp/bosai/jmatile/data/nowc/20260927140000/none/20260927150000/surf/trns/8/227/100.png"
            in asked)
    for entity_id in (THUNDER, TORNADO):
        state = tokyo.states.get(entity_id)
        assert state.state == "0", entity_id
        assert state.attributes["max_next_hour"] == 0
        assert state.attributes["unread"] == 0
        assert len(state.attributes["series"]) == 7
        assert state.attributes["basetime"] == "20260927140000"
        assert "気象庁" in state.attributes["attribution"]


def _serve(by_element: dict[str, dict[str, bytes | None]]):
    """get_bytes stand-in: the tile of an element and validtime from the table, else a calm tile."""
    calm = _solid((0, 0, 0, 0))

    async def get_bytes(url: str) -> bytes | None:
        for element, table in by_element.items():
            if f"/surf/{element}/" in url:
                for validtime, body in table.items():
                    if f"/{validtime}/surf/" in url:
                        return body
        return calm

    return get_bytes


async def _refresh(hass: HomeAssistant, entry, get_bytes) -> None:
    layers = entry.runtime_data.layers
    layers._storm_levels.clear()  # the calm readings of setup are cached per frame
    layers.api.get_bytes = AsyncMock(side_effect=get_bytes)
    await layers.async_refresh()
    await hass.async_block_till_done()


async def test_levels_now_and_ahead(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    px, py = STORM_PX, STORM_PY
    await _refresh(tokyo, entry, _serve({
        "thns": {"20260927140000": _dot((255, 170, 0), px, py), "20260927143000": _dot((200, 0, 255), px, py),
                 "20260927150000": None, "20260927141000": b"<html>busy</html>",
                 "20260927142000": _solid((128, 128, 128, 255))},
        "trns": {"20260927144000": _dot((255, 40, 0), px, py)},
    }))
    thunder = tokyo.states.get(THUNDER)
    assert thunder.state == "2"
    assert thunder.attributes["max_next_hour"] == 4
    # +10 min odd body, +20 min grey placeholder, +60 min not on the CDN yet: unread, not 0, and the state stands
    assert thunder.attributes["unread"] == 3
    assert [s["level"] for s in thunder.attributes["series"]] == [2, None, None, 4, 0, 0, None]
    tornado = tokyo.states.get(TORNADO)
    assert (tornado.state, tornado.attributes["max_next_hour"]) == ("0", 2)
    # a failure is not cached: the next poll asks for that tile again; the readings are
    cached = entry.runtime_data.layers._storm_levels
    assert ("thns", "20260927140000", "20260927150000") not in cached
    assert ("thns", "20260927140000", "20260927141000") not in cached
    assert cached[("thns", "20260927140000", "20260927143000")] == 4


async def test_no_observed_tile_keeps_the_last_reading_then_goes_unavailable(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    await _refresh(tokyo, entry, _serve({"thns": {"20260927140000": None}}))
    # the reading from setup is still young: kept
    assert tokyo.states.get(THUNDER).state == "0"
    assert "newest observed frame" in layers._storm["thns"].last_error
    layers._storm["thns"].last_ok = None  # as if it had never been read
    await _refresh(tokyo, entry, _serve({"thns": {"20260927140000": None}}))
    assert tokyo.states.get(THUNDER).state == "unavailable"
    assert tokyo.states.get(TORNADO).state == "0"  # the other element is not touched


async def test_a_bad_observed_tile_fails_its_element_alone_and_keeps_the_cache(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    layers._storm["trns"].last_ok = None
    del layers._storm_levels[("trns", "20260927140000", "20260927140000")]  # the observed reading is gone
    layers.api.get_bytes = AsyncMock(side_effect=_serve({"trns": {"20260927140000": b"<html>busy</html>"}}))
    await layers.async_refresh()
    await tokyo.async_block_till_done()
    assert tokyo.states.get(TORNADO).state == "unavailable"
    assert "not readable" in layers._storm["trns"].last_error
    assert tokyo.states.get(THUNDER).state == "0"
    assert tokyo.states.get("sensor.jma_chiyoda_kikikuru").state == "0"  # the rest of the poll stands
    # only the failed tile was asked for again: the six good trns readings from setup stayed cached
    asked = [c.args[0] for c in layers.api.get_bytes.await_args_list if "/surf/trns/" in c.args[0]]
    assert len(asked) == 1


async def test_an_old_observed_frame_is_not_now(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    """A frame list that stopped moving still answers 200; its newest frame must not stand as "now" for ever."""
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    freezer.move_to("2026-09-27T14:31:00+00:00")
    layers._storm["thns"].last_ok = layers._storm["trns"].last_ok = None
    await layers.async_refresh()
    await tokyo.async_block_till_done()
    assert tokyo.states.get(THUNDER).state == "unavailable"
    assert "older than 0:30:00" in layers._storm["thns"].last_error


async def test_a_malformed_forecast_time_fails_its_element_alone(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    bad = [*FRAMES, {"basetime": "20260927140000", "validtime": "20260927150000Z"}]
    layers.api.get_bytes = AsyncMock(return_value=None)  # its tile: not on the CDN
    await layers._read_storm({"thns": bad, "trns": FRAMES}, layers.sources["n3"].last_ok, asyncio.Semaphore(6))
    assert "unconverted data" in layers._storm["thns"].last_error
    assert layers._storm["trns"].last_error is None


async def test_a_list_without_an_observed_frame_fails_the_reading(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    await layers._read_storm({"thns": [], "trns": FRAMES}, layers.sources["n3"].last_ok, asyncio.Semaphore(6))
    assert layers._storm["thns"].last_error == "no observed thns frame"
    assert layers._storm["trns"].last_error is None
    # no list at all: nothing is read and nothing fails
    layers._storm["thns"].last_error = None
    await layers._read_storm(None, None, asyncio.Semaphore(6))
    assert layers._storm["thns"].last_error is None
