"""Tests for the automation blueprints in blueprints/.

Each is checked against Home Assistant's blueprint schema, then run in a test
Home Assistant: an automation is made from it, the charger and E.ON sensors
are set, and the actions it calls are recorded.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint import models
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

BLUEPRINTS = Path(__file__).parent.parent / "blueprints" / "automation"
FOLDER = "eon_next_home"
NUDGE = f"{FOLDER}/show_eon_the_car_is_plugged_in.yaml"
RELEASE = f"{FOLDER}/release_charger_for_eon_slots.yaml"

STATUS = "sensor.charger_status"
SCHEDULED = "binary_sensor.e_on_smart_charging_scheduled"
SLOT = "binary_sensor.e_on_smart_charge_slot_active"


@pytest.mark.parametrize(
    "path", sorted(p.name for p in (BLUEPRINTS / FOLDER).glob("*.yaml"))
)
def test_each_blueprint_is_valid(path) -> None:
    data = yaml_util.load_yaml_dict(BLUEPRINTS / FOLDER / path)
    blueprint = models.Blueprint(
        data, expected_domain="automation", schema=AUTOMATION_BLUEPRINT_SCHEMA
    )
    assert blueprint.metadata["source_url"].endswith(f"{FOLDER}/{path}")


@pytest.fixture
def calls(hass):
    """The charger actions an automation calls, by name."""
    return {
        name: async_mock_service(hass, "test", name)
        for name in ("start", "pause", "resume")
    }


def _install(config_dir, path):
    target = Path(config_dir, "blueprints", "automation", FOLDER)
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(BLUEPRINTS / path, target)


async def _automation(hass, path, inputs):
    await hass.async_add_executor_job(_install, hass.config.config_dir, path)
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": {"use_blueprint": {"path": path, "input": inputs}}},
    )
    await hass.async_block_till_done()


async def _settle(hass):
    """Let the automation run as far as it can now.

    Not async_block_till_done: that waits for every task to finish, and an
    automation waiting for a time that never comes (the clock is frozen)
    never does.
    """
    for _ in range(30):
        await asyncio.sleep(0)


async def _after(hass, freezer, minutes):
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await _settle(hass)


# ── Show E.ON a newly plugged-in car ──────────────────────────────────────────


@pytest.fixture
async def nudge(hass, calls):
    hass.states.async_set(STATUS, "disconnected")
    hass.states.async_set(SCHEDULED, "off")
    hass.states.async_set(SLOT, "off")
    await _automation(
        hass,
        NUDGE,
        {
            "charger_status": STATUS,
            "start_charging": [{"action": "test.start"}],
            "pause_charging": [{"action": "test.pause"}],
            "scheduled": SCHEDULED,
            "slot_active": SLOT,
        },
    )
    return calls


async def test_a_car_with_no_plan_is_started_then_paused(hass, freezer, nudge) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    assert not nudge["start"]  # E.ON gets a few minutes first

    await _after(hass, freezer, 3)
    assert len(nudge["start"]) == 1
    hass.states.async_set(STATUS, "charging")
    hass.states.async_set(SCHEDULED, "on")  # E.ON planned
    await _settle(hass)
    assert len(nudge["pause"]) == 1


async def test_a_car_e_on_plans_for_by_itself_isnt_started(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    hass.states.async_set(SCHEDULED, "on")
    await _after(hass, freezer, 3)
    assert not nudge["start"]
    assert not nudge["pause"]


async def test_the_charger_is_paused_even_with_no_plan(hass, freezer, nudge) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "charging")
    await _after(hass, freezer, 5)
    assert len(nudge["pause"]) == 1


async def test_it_isnt_paused_once_an_e_on_slot_is_running(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "charging")
    hass.states.async_set(SLOT, "on")
    hass.states.async_set(SCHEDULED, "on")
    await _settle(hass)
    assert not nudge["pause"]


async def test_a_car_unplugged_while_waiting_is_left_alone(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    hass.states.async_set(STATUS, "disconnected")
    await _after(hass, freezer, 3)
    assert not nudge["start"]


async def test_the_charger_pausing_again_doesnt_start_it_again(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "charging")
    await _after(hass, freezer, 5)
    hass.states.async_set(STATUS, "awaiting_start")  # the pause
    await _after(hass, freezer, 10)
    assert len(nudge["start"]) == 1


async def test_a_status_that_isnt_waiting_starts_nothing(hass, freezer, nudge) -> None:
    hass.states.async_set(STATUS, "unavailable")
    await _after(hass, freezer, 5)
    assert not nudge["start"]


async def test_it_is_paused_even_before_the_charger_shows_charging(
    hass, freezer, nudge
) -> None:
    # E.ON plans before the charger's status catches up
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(SCHEDULED, "on")
    await _settle(hass)
    assert len(nudge["pause"]) == 1


async def test_it_is_paused_with_the_charger_status_unavailable(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "unavailable")
    await _after(hass, freezer, 5)
    assert len(nudge["pause"]) == 1


async def test_nothing_is_started_while_e_on_is_unavailable(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(SCHEDULED, "unavailable")
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    assert not nudge["start"]


async def test_an_unplugged_car_isnt_paused(hass, freezer, nudge) -> None:
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "disconnected")
    await _settle(hass)
    assert len(nudge["start"]) == 1
    assert not nudge["pause"]


async def test_a_start_that_errors_is_still_paused(hass, freezer, nudge) -> None:
    hass.services.async_remove("test", "start")
    started = []

    async def start(call):
        started.append(call)
        raise HomeAssistantError("Timed out waiting for the charger")

    hass.services.async_register("test", "start", start)
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    assert len(started) == 1
    hass.states.async_set(STATUS, "charging")
    await _after(hass, freezer, 5)
    assert len(nudge["pause"]) == 1


async def test_a_charger_preparing_first_is_still_started(hass, freezer, nudge) -> None:
    hass.states.async_set(STATUS, "preparing")
    await _settle(hass)
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    assert len(nudge["start"]) == 1


async def test_a_charger_preparing_past_the_wait_is_still_started(
    hass, freezer, nudge
) -> None:
    hass.states.async_set(STATUS, "preparing")
    await _after(hass, freezer, 5)  # past the 3 minutes for E.ON
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    assert len(nudge["start"]) == 1


async def test_a_pause_that_fails_is_tried_again(hass, freezer, nudge) -> None:
    hass.services.async_remove("test", "pause")
    paused = []

    async def pause(call):
        paused.append(call)
        if len(paused) == 1:
            raise HomeAssistantError("The charger's cloud timed out")
        hass.states.async_set(STATUS, "awaiting_start")

    hass.services.async_register("test", "pause", pause)
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "charging")
    await _after(hass, freezer, 5)
    await _after(hass, freezer, 1)
    assert len(paused) == 2
    assert not hass.states.async_all("persistent_notification")


async def test_a_pause_that_never_takes_is_reported(hass, freezer, nudge) -> None:
    assert await async_setup_component(hass, "persistent_notification", {})
    created = async_mock_service(hass, "persistent_notification", "create")
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(STATUS, "charging")
    await _after(hass, freezer, 5)
    for _ in range(3):
        await _after(hass, freezer, 1)
    assert len(nudge["pause"]) == 3
    assert len(created) == 1
    assert "couldn't pause it" in created[0].data["message"]


async def test_a_stale_waiting_status_isnt_taken_as_paused(
    hass, freezer, nudge
) -> None:
    # E.ON planned before the charger showed charging, and the pause failed:
    # the old waiting status mustn't count as the pause having worked
    hass.services.async_remove("test", "pause")
    paused = []

    async def pause(call):
        paused.append(call)
        if len(paused) == 1:
            raise HomeAssistantError("The charger's cloud timed out")

    hass.services.async_register("test", "pause", pause)
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 3)
    hass.states.async_set(SCHEDULED, "on")
    await _settle(hass)
    assert len(paused) == 1
    hass.states.async_set(STATUS, "charging")  # the start shows up late
    await _after(hass, freezer, 1)
    assert len(paused) == 2


# ── Release the charger for E.ON's slots ──────────────────────────────────────


@pytest.fixture
async def release(hass, calls):
    hass.states.async_set(STATUS, "awaiting_start")
    hass.states.async_set(SLOT, "off")
    await _automation(
        hass,
        RELEASE,
        {
            "slot_active": SLOT,
            "charger_status": STATUS,
            "resume_charging": [{"action": "test.resume"}],
        },
    )
    return calls


async def test_a_slot_starting_resumes_a_paused_charger(hass, freezer, release) -> None:
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    assert len(release["resume"]) == 1
    hass.states.async_set(STATUS, "charging")
    await _after(hass, freezer, 10)
    assert len(release["resume"]) == 1


async def test_it_tries_again_then_gives_up(hass, freezer, release) -> None:
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    for _ in range(4):
        await _after(hass, freezer, 3)
    assert len(release["resume"]) == 3  # the default number of attempts
    # A pause later in the slot is left alone
    await _after(hass, freezer, 30)
    assert len(release["resume"]) == 3


async def test_it_stops_trying_when_the_slot_ends(hass, freezer, release) -> None:
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    hass.states.async_set(SLOT, "off")
    await _after(hass, freezer, 10)
    assert len(release["resume"]) == 1


async def test_a_car_plugged_in_during_a_slot_is_released(
    hass, freezer, release
) -> None:
    hass.states.async_set(STATUS, "disconnected")
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    assert not release["resume"]  # nothing plugged in
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    assert len(release["resume"]) == 1


async def test_a_charger_already_charging_isnt_resumed(hass, freezer, release) -> None:
    hass.states.async_set(STATUS, "charging")
    hass.states.async_set(SLOT, "on")
    await _after(hass, freezer, 10)
    assert not release["resume"]


async def test_a_plug_in_outside_a_slot_does_nothing(hass, freezer, release) -> None:
    hass.states.async_set(STATUS, "disconnected")
    await _settle(hass)
    hass.states.async_set(STATUS, "awaiting_start")
    await _after(hass, freezer, 10)
    assert not release["resume"]


async def test_a_slot_found_running_after_e_on_was_unavailable_is_released(
    hass, freezer, release
) -> None:
    hass.states.async_set(SLOT, "unavailable")
    await _settle(hass)
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    assert len(release["resume"]) == 1


async def test_a_resume_that_errors_is_tried_again(hass, freezer, release) -> None:
    hass.services.async_remove("test", "resume")
    tried = []

    async def resume(call):
        tried.append(call)
        if len(tried) == 1:
            raise HomeAssistantError("The charger's cloud timed out")

    hass.services.async_register("test", "resume", resume)
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    await _after(hass, freezer, 3)
    assert len(tried) == 2


async def test_a_charger_preparing_first_uses_no_attempt(
    hass, freezer, release
) -> None:
    hass.states.async_set(STATUS, "disconnected")
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    hass.states.async_set(STATUS, "preparing")
    await _settle(hass)
    await _after(hass, freezer, 1)
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    assert len(release["resume"]) == 1  # at once, not at the next attempt


async def test_a_charger_preparing_for_long_still_gets_every_attempt(
    hass, freezer, release
) -> None:
    hass.states.async_set(STATUS, "disconnected")
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    hass.states.async_set(STATUS, "preparing")
    await _settle(hass)
    for _ in range(4):  # 12 minutes preparing
        await _after(hass, freezer, 3)
    assert not release["resume"]
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    assert len(release["resume"]) == 1


async def test_only_real_resumes_count_as_attempts(hass, freezer, release) -> None:
    hass.states.async_set(SLOT, "on")
    await _settle(hass)
    assert len(release["resume"]) == 1
    hass.states.async_set(STATUS, "preparing")  # neither paused nor charging
    for _ in range(4):
        await _after(hass, freezer, 3)
    assert len(release["resume"]) == 1
    hass.states.async_set(STATUS, "awaiting_start")
    await _settle(hass)
    assert len(release["resume"]) == 2
