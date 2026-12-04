"""Controllers that get a new IP address are found again by MAC address."""

from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight_select.const import DOMAIN
from custom_components.trimlight_select.protocol import Detail, DeviceInfo, TrimlightError

PKG = "custom_components.trimlight_select"
A, B = "5c:cf:7f:00:00:0a", "5c:cf:7f:00:00:0b"


class Net:
    """The network: which MAC address is at each IP, and which are Trimlights."""

    def __init__(self):
        self.arp = {}
        self.up = set()

    def client(self, host, *_args, **_kwargs):
        net = self

        class Client:
            def __init__(self):
                self.host = host

            async def device_info(self, now=None):
                if host not in net.up:
                    raise TrimlightError("refused")
                return DeviceInfo("Lights", 0, 0, 0, 10)

            async def detail(self):
                return Detail()

            async def patterns(self, ids):
                return []

            schedules = patterns

        return Client()


@pytest.fixture
def net(hass, enable_custom_integrations):
    net = Net()

    async def open_hosts(*_args):
        return sorted(net.up)

    async def networks(_hass):
        return [("10.0.0.1", 24)]

    with (
        patch(f"{PKG}.Trimlight", side_effect=net.client),
        patch(f"{PKG}.config_flow.Trimlight", side_effect=net.client),
        patch(f"{PKG}.locate.Trimlight", side_effect=net.client),
        patch(f"{PKG}.locate.read_arp", side_effect=lambda: dict(net.arp)),
        patch(f"{PKG}.locate.open_hosts", side_effect=open_hosts),
        patch(f"{PKG}.locate.async_own_networks", side_effect=networks),
    ):
        yield net


async def add(hass, host, **data):
    entry = MockConfigEntry(domain=DOMAIN, title=host, unique_id=host, data={"host": host, **data})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_learns_mac_then_follows_it(hass, net):
    net.up, net.arp = {"10.0.0.5"}, {"10.0.0.5": A}
    entry = await add(hass, "10.0.0.5")
    assert entry.data["mac"] == A
    # The router moves it; something else takes the old address.
    net.up, net.arp = {"10.0.0.9"}, {"10.0.0.5": "aa:aa:aa:aa:aa:aa", "10.0.0.9": A}
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data["host"] == "10.0.0.9"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == "10.0.0.5"  # entity IDs hang off it


async def test_two_controllers_swap_addresses(hass, net):
    net.up, net.arp = {"10.0.0.5", "10.0.0.6"}, {"10.0.0.5": B, "10.0.0.6": A}
    a = await add(hass, "10.0.0.5", mac=A)
    b = await add(hass, "10.0.0.6", mac=B)
    assert (a.data["host"], b.data["host"]) == ("10.0.0.6", "10.0.0.5")


async def test_shared_mac_is_not_followed(hass, net):
    """Behind a Wi-Fi extender, both can show the extender's MAC address."""
    net.up, net.arp = {"10.0.0.6"}, {"10.0.0.6": A}
    await add(hass, "10.0.0.6", mac=A)
    a = await add(hass, "10.0.0.5", mac=A)
    assert a.data["host"] == "10.0.0.5"


async def test_moved_before_mac_was_known(hass, net):
    """Found by name, but not at an address another entry has."""
    net.up, net.arp = {"10.0.0.6", "10.0.0.9"}, {"10.0.0.6": B, "10.0.0.9": A}
    await add(hass, "10.0.0.6")
    entry = MockConfigEntry(domain=DOMAIN, title="Lights", unique_id="10.0.0.5", data={"host": "10.0.0.5"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert dict(entry.data) == {"host": "10.0.0.9", "mac": A}


async def test_reconfigure(hass, net):
    entry = await add(hass, "10.0.0.5")  # never reached, so no MAC address
    assert entry.state is ConfigEntryState.SETUP_RETRY
    net.up, net.arp = {"10.0.0.9"}, {"10.0.0.9": A}
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"host": "10.0.0.9"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == {"host": "10.0.0.9", "mac": A}
