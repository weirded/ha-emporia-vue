"""Config entry setup must return at once; sign-in and discovery run in the background."""

import asyncio
from datetime import UTC, datetime
import time
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pyemvue.device import VueDevice, VueDeviceChannel, VueDeviceChannelUsage, VueUsageDevice
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.emporia_vue as emporia
from custom_components.emporia_vue.const import (
    DOMAIN,
    ENABLE_1D,
    ENABLE_1M,
    ENABLE_1MON,
)

POWER_SENSOR = "sensor.main_power_minute_average"

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """A password config entry with only the minute sensors enabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "pw",
            ENABLE_1M: True,
            ENABLE_1D: False,
            ENABLE_1MON: False,
        },
    )
    entry.add_to_hass(hass)
    return entry


def fake_vue() -> MagicMock:
    """A PyEmVue stand-in with one device that has one channel."""
    device = VueDevice(gid=1, manId="m", modelNum="Vue2", firmwareVersion="1")
    device.device_name = "Main"
    device.time_zone = "America/Los_Angeles"
    device.billing_cycle_start_day = 1
    device.channels = [VueDeviceChannel(gid=1, name="Main", channelNum="1,2,3")]
    usage = VueUsageDevice(gid=1, timestamp=datetime.now(UTC))
    usage.channels = {
        "1,2,3": VueDeviceChannelUsage(
            gid=1, usage=0.5, channelNum="1,2,3", name="Main", timestamp=datetime.now(UTC)
        )
    }
    vue = MagicMock()
    vue.get_devices.return_value = [device]
    vue.get_device_list_usage.return_value = {1: usage}
    vue.get_devices_status.return_value = ([], [])
    return vue


def patch_login(result=True, gate: asyncio.Event | None = None, error=None):
    """Replace the (blocking, networked) sign-in."""

    async def login(loop, vue, entry_data):
        if gate is not None:
            await gate.wait()
        if error is not None:
            raise error
        return result

    return patch.object(emporia, "async_login_vue", login)


async def test_setup_returns_before_login_finishes(hass, entry):
    """A hung sign-in no longer holds up setup (or Home Assistant's startup)."""
    gate = asyncio.Event()
    with patch_login(gate=gate), patch.object(emporia, "PyEmVue", return_value=fake_vue()):
        started = time.monotonic()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert time.monotonic() - started < 1
        assert entry.state is ConfigEntryState.LOADED
        assert entry.entry_id not in hass.data[DOMAIN]  # nothing connected yet
        assert hass.states.async_entity_ids("sensor") == []

        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.entry_id in hass.data[DOMAIN]
    assert POWER_SENSOR in hass.states.async_entity_ids("sensor")
    assert entry.state is ConfigEntryState.LOADED


async def test_unload_while_still_connecting(hass, entry):
    """Unloading cancels the pending connection and leaves nothing behind."""
    gate = asyncio.Event()
    with patch_login(gate=gate), patch.object(emporia, "PyEmVue", return_value=fake_vue()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_unload_after_connected(hass, entry):
    """The normal unload path still works once the platforms were forwarded."""
    with patch_login(), patch.object(emporia, "PyEmVue", return_value=fake_vue()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert POWER_SENSOR in hass.states.async_entity_ids("sensor")
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_bad_credentials_start_reauth(hass, entry):
    """A rejected login starts re-authentication instead of retrying forever."""
    with (
        patch_login(result=False),
        patch.object(emporia, "PyEmVue", return_value=fake_vue()),
        patch.object(type(entry), "async_start_reauth") as start_reauth,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    start_reauth.assert_called_once_with(hass)
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_transient_failure_is_retried(hass, entry, monkeypatch):
    """Network errors back off and retry in the background until sign-in works."""
    monkeypatch.setattr(emporia, "CONNECT_RETRY_INITIAL_DELAY", 0)
    attempts = []

    async def login(loop, vue, entry_data):
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("network is unreachable")
        return True

    with patch.object(emporia, "async_login_vue", login), patch.object(
        emporia, "PyEmVue", return_value=fake_vue()
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert len(attempts) == 3
    assert POWER_SENSOR in hass.states.async_entity_ids("sensor")


async def test_first_refreshes_run_concurrently(hass, entry):
    """Minute, monthly and daily first refreshes overlap instead of running in turn."""
    import threading

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, ENABLE_1D: True, ENABLE_1MON: True}
    )
    lock = threading.Lock()
    state = {"active": 0, "max": 0, "calls": 0}
    vue = fake_vue()
    usage = vue.get_device_list_usage.return_value

    def slow_usage(*_args, **_kwargs):
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.3)
        with lock:
            state["active"] -= 1
        return usage

    vue.get_device_list_usage.side_effect = slow_usage
    with patch_login(), patch.object(emporia, "PyEmVue", return_value=vue):
        assert await hass.config_entries.async_setup(entry.entry_id)
        started = time.monotonic()
        await hass.async_block_till_done(wait_background_tasks=True)
        elapsed = time.monotonic() - started
    assert state["calls"] == 3
    assert state["max"] == 3
    assert elapsed < 0.85  # three sequential 0.3 s calls would take 0.9 s+


async def test_null_usage_retries_are_counted_in_the_sensor_data(hass, entry):
    """A transient null channel is retried without blocking and shows in the counter."""
    vue = fake_vue()
    good = vue.get_device_list_usage.return_value
    nulled = fake_vue().get_device_list_usage.return_value
    nulled[1].channels["1,2,3"].usage = None
    vue.get_device_list_usage.side_effect = [nulled, good]
    with (
        patch_login(),
        patch.object(emporia, "PyEmVue", return_value=vue),
        patch("custom_components.emporia_vue.usage._sleep") as sleep,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    sleep.assert_awaited_once_with(2.0)
    method = hass.data[DOMAIN][entry.entry_id]["retry_update_methods"]["minute"]
    assert method.data_retries == 1 and method.total_failures == 0
    assert vue.get_device_list_usage.call_args.kwargs["max_retry_attempts"] == 1


async def test_time_zone_lookup_is_resolved_once():
    """#282: gettz opens files; resolve each zone once, not per device and poll."""
    emporia._TZ_CACHE.clear()
    with patch.object(emporia.dateutil.tz, "gettz", wraps=emporia.dateutil.tz.gettz) as g:
        first = await emporia.change_time_to_local(datetime(2026, 12, 2, 12, tzinfo=UTC), "America/Los_Angeles")
        second = await emporia.change_time_to_local(datetime(2026, 12, 2, 13, tzinfo=UTC), "America/Los_Angeles")
    assert g.call_count == 1
    assert (first.hour, second.hour) == (4, 5)
    emporia._TZ_CACHE.clear()
