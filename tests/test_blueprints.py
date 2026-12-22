"""The automation blueprints in blueprints/automation/jma: each is a valid Home Assistant blueprint, and as an automation
it runs its actions for the event it is for, with `title`, `message` and `event`, and for nothing else (not for
another event type, a weaker one, or the state restored after a restart)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util
from pytest_homeassistant.common import async_mock_service

from custom_components.jma.const import EVENT_TYPES

BLUEPRINTS = Path(__file__).parent.parent / "blueprints" / "automation" / "jma"
ENTITY = "event.jma_test_alerts"
README = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")


def _blueprint(name: str) -> Blueprint:
    return Blueprint(yaml_util.load_yaml(BLUEPRINTS / name), expected_domain="automation", schema=BLUEPRINT_SCHEMA)


async def _automation(hass: HomeAssistant, name: str, **inputs: Any) -> list:
    blueprint = _blueprint(name)
    config = BlueprintInputs(blueprint, {"use_blueprint": {"path": f"jma/{name}", "input": {
        "alerts": ENTITY,
        "notify": [{"action": "test.record", "data": {"title": "{{ title }}", "message": "{{ message }}",
                                                       "event_type": "{{ event.event_type }}"}}],
        **inputs}}})
    config.validate()
    automation = {"id": name, "alias": name, **config.async_substitute()}
    calls = async_mock_service(hass, "test", "record")
    hass.states.async_set(ENTITY, "2026-09-26T03:00:00.000+00:00", {"event_type": None})
    assert await async_setup_component(hass, "automation", {"automation": [automation]})
    await hass.async_block_till_done()
    return calls


async def _fire(hass: HomeAssistant, when: str, **attributes: Any) -> None:
    hass.states.async_set(ENTITY, when, attributes)
    await hass.async_block_till_done()


def test_every_blueprint_is_valid_and_documented() -> None:
    names = sorted(p.name for p in BLUEPRINTS.glob("*.yaml"))
    assert names == ["eew.yaml", "rain_arriving.yaml", "typhoon_approach.yaml", "warning_level.yaml"]
    for name in names:
        blueprint = _blueprint(name)
        assert blueprint.domain == "automation" and set(blueprint.inputs) >= {"alerts", "notify"}
        assert blueprint.metadata["source_url"].endswith(f"blueprints/automation/jma/{name}")
        assert f"blueprints/automation/jma/{name}" in README, name


async def test_eew_without_a_magnitude_uses_the_unknown_marker(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "eew.yaml")
    await _fire(hass, "2026-09-26T03:00:01.000+00:00", event_type="eew", predicted_scale=40,
                predicted_shindo="4", areas=["東京都２３区"], hypocenter=None)
    assert len(calls) == 1 and "M?)" in calls[0].data["message"]


async def test_eew_runs_for_a_strong_enough_warning(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "eew.yaml", min_scale="45")
    await _fire(hass, "2026-09-26T03:00:01.000+00:00", event_type="eew", predicted_scale=40, predicted_shindo="4",
                areas=["東京都２３区"], hypocenter="東京湾", magnitude=5.1)
    assert calls == []  # 震度4 < 震度5弱
    await _fire(hass, "2026-09-26T03:00:02.000+00:00", event_type="eew", predicted_scale=50, predicted_shindo="5+",
                areas=["東京都２３区"], hypocenter="東京湾", magnitude=6.0)
    await _fire(hass, "2026-09-26T03:00:03.000+00:00", event_type="earthquake", pref_shindo="5+")
    assert len(calls) == 1
    assert calls[0].data["message"].startswith("Expected shindo 5+ in 東京都２３区 (東京湾, M6.0)")
    assert calls[0].data["event_type"] == "eew"


async def test_the_state_restored_after_a_restart_runs_nothing(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "eew.yaml")
    await _fire(hass, "unavailable")
    await _fire(hass, "2026-09-26T03:00:00.000+00:00", event_type="eew", predicted_scale=50)  # back from unavailable
    await _fire(hass, "unknown")
    assert calls == []


async def test_warning_level_runs_from_level_4_and_at_start_when_asked(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "warning_level.yaml", at_start=False)
    base = {"name_ja": "大雨危険警報", "name_en": "Heavy rain danger warning", "headline": "千代田区に大雨危険警報"}
    await _fire(hass, "2026-09-26T03:00:01.000+00:00", event_type="warning_issued", new_level=3, **base)
    await _fire(hass, "2026-09-26T03:00:02.000+00:00", event_type="warning_in_force", new_level=4, **base)
    await _fire(hass, "2026-09-26T03:00:03.000+00:00", event_type="warning_lowered", new_level=4, **base)
    assert calls == []
    await _fire(hass, "2026-09-26T03:00:04.000+00:00", event_type="warning_raised", new_level=4, **base)
    assert len(calls) == 1 and calls[0].data["title"] == "大雨危険警報 / Heavy rain danger warning (level 4)"
    assert calls[0].data["message"] == "千代田区に大雨危険警報"


async def test_warning_level_at_start_by_default(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "warning_level.yaml")
    await _fire(hass, "2026-09-26T03:00:01.000+00:00", event_type="warning_in_force", new_level=5,
                name_ja="大雨特別警報", name_en="Heavy rain emergency warning", headline=None, area="千代田区")
    assert len(calls) == 1 and calls[0].data["message"] == "千代田区"


async def test_rain_arriving_respects_the_minutes(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "rain_arriving.yaml", max_minutes=15)
    await _fire(hass, "2026-09-26T03:00:01.000+00:00", event_type="rain_arriving", minutes=25, mmh_upper=10,
                time="2026-09-26T12:25:00+09:00")
    assert calls == []
    await _fire(hass, "2026-09-26T03:00:02.000+00:00", event_type="rain_arriving", minutes=10, mmh_upper=20,
                time="2026-09-26T12:10:00+09:00")
    assert len(calls) == 1 and calls[0].data["title"] == "Rain in 10 minutes"


@pytest.mark.parametrize(("stage", "fired"), [("notice", ["notice", "urgent"]), ("urgent", ["urgent"])])
async def test_typhoon_approach_follows_the_lowest_stage(hass: HomeAssistant, stage: str, fired: list[str]) -> None:
    calls = await _automation(hass, "typhoon_approach.yaml", stage=stage)
    for i, event_stage in enumerate(("notice", "urgent")):
        await _fire(hass, f"2026-09-26T03:00:0{i + 1}.000+00:00", event_type="typhoon_approach", stage=event_stage,
                    number="2632", number_short="32", name_en="BUALOI", closest_km=120, closest_time="soon")
    assert [c.data["title"].rsplit(": ", 1)[1] for c in calls] == fired
    assert calls[0].data["title"].startswith("Typhoon 32 BUALOI")


def test_the_blueprints_name_only_event_types_the_integration_fires() -> None:
    for path in BLUEPRINTS.glob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        for event_type in ("eew", "warning_issued", "warning_raised", "warning_in_force", "rain_arriving",
                           "typhoon_approach"):
            if f'"{event_type}"' in text:
                assert event_type in EVENT_TYPES


def test_the_dialog_labels_are_bilingual() -> None:
    from custom_components.jma.config_flow import bilingual_label
    assert bilingual_label({"name": "東京都", "enName": "Tokyo"}, "130000") == "東京都 / Tokyo (130000)"
    assert bilingual_label({"name": "千代田区"}, "1310100") == "千代田区 (1310100)"
    assert bilingual_label({"name": "X", "enName": "X"}, "1") == "X (1)"  # the same name twice is shown once
    assert bilingual_label({"enName": "Tokyo"}, "130000") is None and bilingual_label("Tokyo", "130000") is None


async def test_the_set_up_lists_show_both_names(tokyo, aioclient_mock) -> None:
    from homeassistant import config_entries

    from custom_components.jma.const import DOMAIN

    from .conftest import mock_jma
    mock_jma(aioclient_mock)
    result = await tokyo.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    offices = result["data_schema"].schema["office"].config["options"]
    assert {"value": "130000", "label": "東京都 / Tokyo (130000)"} in offices
    result = await tokyo.config_entries.flow.async_configure(result["flow_id"], {"office": "130000"})
    areas = result["data_schema"].schema["area"].config["options"]
    assert {"value": "1310100", "label": "千代田区 / Chiyoda City (1310100)"} in areas


async def test_typhoon_text_without_a_name_or_a_track(hass: HomeAssistant) -> None:
    calls = await _automation(hass, "typhoon_approach.yaml")
    await _fire(hass, "2026-09-26T03:00:01.000+00:00", event_type="typhoon_approach", stage="notice",
                number="2632", number_short=None, name_en=None, name_ja=None, closest_km=None, closest_time=None)
    assert calls[0].data["title"] == "Typhoon 2632: notice"
    assert calls[0].data["message"] == "Approach stage notice; no forecast track yet."
    assert "None" not in calls[0].data["title"] + calls[0].data["message"]
