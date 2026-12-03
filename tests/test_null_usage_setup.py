"""Null-usage retries are wired through config entry setup and counted."""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pyemvue.device import VueDevice, VueDeviceChannel, VueDeviceChannelUsage, VueUsageDevice
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.emporia_vue as emporia
from custom_components.emporia_vue.const import DOMAIN, ENABLE_1D, ENABLE_1M, ENABLE_1MON

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def fake_vue() -> MagicMock:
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
    vue.get_device_list_usage.return_value = usage and {1: usage}
    vue.get_devices_status.return_value = ([], [])
    return vue


async def test_null_usage_retries_are_counted_in_the_sensor_data(hass: HomeAssistant):
    """A transient null channel is retried without PyEmVue's 30 s sleep and counted."""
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
    vue = fake_vue()
    good = vue.get_device_list_usage.return_value
    nulled = fake_vue().get_device_list_usage.return_value
    nulled[1].channels["1,2,3"].usage = None
    vue.get_device_list_usage.side_effect = [nulled, good]

    async def login(loop, vue, entry_data):
        return True

    with (
        patch.object(emporia, "async_login_vue", login),
        patch.object(emporia, "PyEmVue", return_value=vue),
        patch("custom_components.emporia_vue.usage._sleep") as sleep,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    sleep.assert_awaited_once_with(2.0)
    method = hass.data[DOMAIN][entry.entry_id]["retry_update_methods"]["minute"]
    assert method.data_retries == 1 and method.total_failures == 0
    assert vue.get_device_list_usage.call_args.kwargs["max_retry_attempts"] == 1
