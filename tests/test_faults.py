"""Fault cases run against Home Assistant's own automation engine.

Usage: python tests/test_faults.py   (needs `pip install homeassistant`)
"""

import asyncio
import datetime
import pathlib
import sys
import tempfile

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry, condition, device_registry, entity_registry, trigger
from homeassistant.helpers import floor_registry, label_registry, translation
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

ROOT = pathlib.Path(__file__).parent.parent


async def start(config_dir, name, inputs, services):
    """A minimal HA with one automation made from blueprint `name`. `services` are fakes."""
    target = pathlib.Path(config_dir, "blueprints/automation/test")
    target.mkdir(parents=True)
    text = (ROOT / "automation" / name).read_text()
    # the 5 min wait for mains to come back, shortened
    text = text.replace("timeout: 300\n  - variables:\n      mains_back", "timeout: 2\n  - variables:\n      mains_back")
    (target / name).write_text(text)
    hass = HomeAssistant(config_dir)
    hass.config.skip_pip = True
    loader.async_setup(hass)
    translation.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()  # the entity registry waits for this since 2026.12
    for registry in (area_registry, floor_registry, label_registry, device_registry, entity_registry):
        if hasattr(registry, "async_setup"):
            registry.async_setup(hass)
        await registry.async_load(hass)
    await condition.async_setup(hass)
    await trigger.async_setup(hass)
    for service, handler in services.items():
        hass.services.async_register(*service.split("."), handler)
    await hass.async_start()
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "t", "use_blueprint": {"path": f"test/{name}", "input": inputs}}})
    await hass.async_block_till_done()
    assert hass.states.get("automation.t").state == "on", "automation failed to load"
    return hass


async def run_ups(plug_after_off, turn_off_error=False, plug_after_on="on"):
    """Start a UPS test by hand; return (turn_on calls, last notification)."""
    calls, notes = [], []

    async def turn_off(call):
        hass.states.async_set("switch.plug", plug_after_off)
        hass.states.async_set("binary_sensor.online", "off")
        if turn_off_error:  # the command got through, the acknowledgement did not
            raise HomeAssistantError("no response from plug")

    async def turn_on(call):
        calls.append(call)
        hass.states.async_set("switch.plug", plug_after_on)
        if plug_after_on == "on":  # else the UPS stays on battery
            hass.states.async_set("binary_sensor.online", "on")

    async def note(call):
        notes.append(call.data)

    with tempfile.TemporaryDirectory() as config_dir:
        hass = await start(config_dir, "ups_battery_test.yaml", {
            "plug": "switch.plug", "online": "binary_sensor.online", "battery": "sensor.battery",
            "load": "sensor.load", "runtime": "sensor.runtime",
            "test_minutes": 0.005, "battery_wait": 1,
        }, {"switch.turn_off": turn_off, "switch.turn_on": turn_on, "persistent_notification.create": note})
        for entity, state in (("switch.plug", "on"), ("binary_sensor.online", "on"),
                              ("sensor.battery", "100"), ("sensor.load", "20"), ("sensor.runtime", "600")):
            hass.states.async_set(entity, state)
        run = hass.async_create_task(hass.services.async_call("automation", "trigger", {
            "entity_id": "automation.t"}, blocking=True))
        for _ in range(400):
            await asyncio.sleep(0.1)
            if run.done() or (notes and "running" not in notes[-1]["title"]):
                break
        await hass.async_stop(force=True)
    return calls, notes[-1]


async def test_ups_lost_turn_off_reply_still_restores_mains():
    calls, note = await run_ups(plug_after_off="off", turn_off_error=True)
    assert calls, f"plug was never switched back on: {note['title']}"
    assert "passed" in note["title"], note


async def test_ups_does_not_claim_a_dead_plug_was_switched_on():
    _, note = await run_ups(plug_after_off="off", plug_after_on="unavailable")
    assert "switched on but" not in note["message"] and "by hand" in note["message"], note["message"]


async def test_threshold_failed_announcement_does_not_drop_other_sensors():
    alerts = []

    async def alert(call):
        alerts.append(call.data["sensor"])

    async def announce(call):
        raise HomeAssistantError("speaker offline")

    with tempfile.TemporaryDirectory() as config_dir:
        hass = await start(config_dir, "sensor_threshold_alert.yaml", {
            "sensors": ["sensor.a", "sensor.b"], "threshold": 20,
            "duration": {"seconds": 3600}, "tts_entity": "tts.x", "speaker": "media_player.x",
            "announce_after": "00:00:00", "recheck_while_over": True,
            "alert": [{"action": "test.alert", "data": {"sensor": "{{ sensor }}"}}],
        }, {"test.alert": alert, "music_assistant.play_announcement": announce})
        hass.states.async_set("sensor.a", "25")
        hass.states.async_set("sensor.b", "25")
        # what a re-check run does, without waiting for the quarter hour
        await hass.services.async_call("automation", "trigger", {"entity_id": "automation.t"}, blocking=True)
        await hass.async_block_till_done()
        await hass.async_stop(force=True)
    assert alerts == ["sensor.a", "sensor.b"], alerts


async def test_threshold_cooldown_is_per_sensor():
    """b still alerts right after a; a itself stays quiet when it crosses again."""
    alerts, asked = [], []

    async def alert(call):
        alerts.append(call.data["sensor"])

    async def recorded(call):
        """sensor.a was past its threshold long enough a minute ago, sensor.b never was."""
        entity = call.data["entity_id"][0] if isinstance(call.data["entity_id"], list) else call.data["entity_id"]
        asked.append(entity)
        now = dt_util.utcnow()
        at = [(now - datetime.timedelta(seconds=s)).isoformat() for s in (300, 60, 40, 1)]
        states = ["10", "25" if entity == "sensor.a" else "10", "10", "25"]
        return {"history": {entity: [{"start": s, "end": s, "state": v} for s, v in zip(at, states)]}}

    with tempfile.TemporaryDirectory() as config_dir:
        hass = await start(config_dir, "sensor_threshold_alert.yaml", {
            "sensors": ["sensor.a", "sensor.b"], "threshold": 20, "duration": {"seconds": 0.1},
            "alert": [{"action": "test.alert", "data": {"sensor": "{{ sensor }}"}}],
        }, {"test.alert": alert})
        hass.services.async_register("recorder", "get_history", recorded, supports_response=SupportsResponse.ONLY)
        for sensor, value in (("a", 10), ("b", 10), ("a", 25), ("b", 25), ("a", 10), ("a", 25)):
            hass.states.async_set(f"sensor.{sensor}", str(value))
            await asyncio.sleep(0.4)
            await hass.async_block_till_done()
        await hass.async_stop(force=True)
    assert asked == ["sensor.b", "sensor.a"], asked
    assert alerts == ["sensor.a", "sensor.b"], alerts


async def main():
    failed = 0
    for name, case in sorted(globals().items()):
        if name.startswith("test_"):
            try:
                await asyncio.wait_for(case(), 60)
                print(f"OK   {name}")
            except Exception as err:  # noqa: BLE001 - report every failure
                failed += 1
                print(f"FAIL {name}: {err!r}")
    return failed


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
