"""雷活動度 (thns) and 竜巻発生確度 (trns) read at the configured place: palette, frames, coordinator, sensors."""

from __future__ import annotations

import io
import logging
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from PIL import Image

from custom_components.jma.const import THUNDER_PALETTE, TORNADO_PALETTE
from custom_components.jma.errors import JmaParseError
from custom_components.jma.parse_layers import n3_frames, storm_level_at, storm_nowcast, storm_point_frames

from .conftest import STORM_PX, STORM_PY, mock_jma, setup
from .helpers import load_json

EVENING = "2026-09-27T14:30:00+00:00"  # after the newest N3 frame of targetTimes_N3_b.json
THUNDER = "sensor.jma_chiyoda_thunder_activity"
TORNADO = "sensor.jma_chiyoda_tornado_probability"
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

@pytest.mark.parametrize(("element", "palette"), [("thns", THUNDER_PALETTE), ("trns", TORNADO_PALETTE)])
def test_every_legend_colour_reads_its_level(element, palette) -> None:
    for rgb, level in palette.items():
        assert storm_level_at(_solid((*rgb, 255)), 100, 100, element) == level


def test_transparent_is_zero_and_an_unknown_colour_is_zero_and_logged(caplog) -> None:
    assert storm_level_at(_solid((0, 0, 0, 0)), 100, 100, "thns") == 0
    with caplog.at_level(logging.INFO, logger="custom_components.jma.parse_layers"):
        assert storm_level_at(_solid((10, 200, 10, 255)), 100, 100, "trns") == 0
    assert "Unlisted trns colour (10, 200, 10)" in caplog.text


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
                 "20260927150000": None},
        "trns": {"20260927144000": _dot((255, 40, 0), px, py)},
    }))
    thunder = tokyo.states.get(THUNDER)
    assert thunder.state == "2"
    assert thunder.attributes["max_next_hour"] == 4
    assert thunder.attributes["unread"] == 1  # the +60 min tile was not on the CDN yet
    assert [s["level"] for s in thunder.attributes["series"]] == [2, 0, 0, 4, 0, 0, None]
    tornado = tokyo.states.get(TORNADO)
    assert (tornado.state, tornado.attributes["max_next_hour"]) == ("0", 2)
    # the 404 is not cached: the next poll asks for that tile again
    assert ("thns", "20260927140000", "20260927150000") not in entry.runtime_data.layers._storm_levels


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


async def test_a_bad_tile_fails_its_element_alone(tokyo: HomeAssistant, aioclient_mock, entry, freezer) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    layers._storm["trns"].last_ok = None
    await _refresh(tokyo, entry, _serve({"trns": {"20260927142000": b"<html>busy</html>"}}))
    assert tokyo.states.get(TORNADO).state == "unavailable"
    assert "trns tile" in layers._storm["trns"].last_error
    assert tokyo.states.get(THUNDER).state == "0"
    assert tokyo.states.get("sensor.jma_chiyoda_kikikuru").state == "0"  # the rest of the poll stands


async def test_a_list_without_an_observed_frame_fails_the_reading(
    tokyo: HomeAssistant, aioclient_mock, entry, freezer
) -> None:
    freezer.move_to(EVENING)
    mock_jma(aioclient_mock)
    await setup(tokyo, entry)
    layers = entry.runtime_data.layers
    await layers._read_storm({"thns": [], "trns": FRAMES}, layers.sources["n3"].last_ok)
    assert layers._storm["thns"].last_error == "no observed thns frame"
    assert layers._storm["trns"].last_error is None
    # no list at all: nothing is read and nothing fails
    layers._storm["thns"].last_error = None
    await layers._read_storm(None, None)
    assert layers._storm["thns"].last_error is None
