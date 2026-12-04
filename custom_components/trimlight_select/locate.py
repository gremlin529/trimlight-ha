"""Finds a controller again when the router gives it a new address.

The controllers don't report an ID, so each is recognised by its MAC address,
which the system learns whenever it talks to something on the same network."""

from __future__ import annotations

import logging
import time

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback

from .const import CONF_MAC, DOMAIN, SEARCH_INTERVAL
from .protocol import Trimlight, TrimlightError, open_hosts

_LOGGER = logging.getLogger(__name__)
_SEARCHES = f"{DOMAIN}_searches"  # entry ID -> when it was last searched for


def read_arp() -> dict[str, str]:
    """IP address -> MAC address, for what this machine talked to lately."""
    try:
        with open("/proc/net/arp", encoding="ascii") as f:
            rows = [line.split() for line in f.readlines()[1:]]
    except OSError:
        return {}
    return {r[0]: r[3].lower() for r in rows if len(r) >= 4 and r[3] != "00:00:00:00:00:00"}


async def async_mac(hass: HomeAssistant, host: str) -> str | None:
    """The MAC address of a host we've just connected to, if it's known."""
    return (await hass.async_add_executor_job(read_arp)).get(host)


async def async_own_networks(hass: HomeAssistant) -> list[tuple[str, int]]:
    """Home Assistant's IPv4 address and network size (prefix length) on each
    enabled network adapter (the source IP alone can be an IPv6 one)."""
    found: dict[str, int] = {}
    for adapter in await network.async_get_adapters(hass):
        if not adapter.get("enabled"):
            continue
        for ip in adapter.get("ipv4", []):
            address = ip.get("address")
            if address and not address.startswith("127."):
                found.setdefault(address, ip.get("network_prefix") or 24)
    if not found:
        source = await network.async_get_source_ip(hass)
        if source and ":" not in source:
            found[source] = 24
    return list(found.items())


def _mac_shared(hass: HomeAssistant, entry: ConfigEntry, mac: str) -> bool:
    """Some Wi-Fi extenders show their own MAC address for everything behind
    them, so one that two controllers have says nothing about which is which."""
    return any(
        e.entry_id != entry.entry_id and e.data.get(CONF_MAC) == mac for e in hass.config_entries.async_entries(DOMAIN)
    )


async def async_check_mac(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """After reaching a controller: remember its MAC address, or if something
    else has its address now, look for where it went."""
    mac = await async_mac(hass, entry.data[CONF_HOST])
    known = entry.data.get(CONF_MAC)
    if mac is None or mac == known:
        return
    if known is None:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MAC: mac})
    else:
        async_search(hass, entry, instead=mac)


@callback
def async_search(hass: HomeAssistant, entry: ConfigEntry, instead: str | None = None) -> None:
    """Looks for a controller by its MAC address (or name, if that was never
    learned), in the background and not too
    often. `instead` is the MAC address now answering at its address, which is
    taken as its new one if the old one is nowhere to be found."""
    known = entry.data.get(CONF_MAC)
    if known is not None and _mac_shared(hass, entry, known):
        return
    searches = hass.data.setdefault(_SEARCHES, {})
    now = time.monotonic()
    if entry.entry_id in searches and now - searches[entry.entry_id] < SEARCH_INTERVAL.total_seconds():
        return
    searches[entry.entry_id] = now
    # Not the entry's own task: those are cancelled when its setup fails.
    hass.async_create_background_task(_search(hass, entry, known, instead), f"{DOMAIN} search {entry.title}")


async def _by_name(hass: HomeAssistant, entry: ConfigEntry, hosts: set[str]) -> set[str]:
    """For a controller that moved before its MAC address was known: the ones
    nobody has set up that have its name."""
    taken = {e.data.get(CONF_HOST) for e in hass.config_entries.async_entries(DOMAIN)}
    out = set()
    for host in hosts - taken:
        try:
            if (await Trimlight(host).device_info()).name == entry.title:
                out.add(host)
        except TrimlightError:
            pass
    return out


async def _search(hass: HomeAssistant, entry: ConfigEntry, known: str | None, instead: str | None) -> None:
    hosts: list[str] = []
    for own_ip, prefix in await async_own_networks(hass):
        hosts += await open_hosts(own_ip, prefix)
    arp = await hass.async_add_executor_job(read_arp)
    if known is not None:
        matches = {h for h in hosts if arp.get(h) == known}
    else:
        matches = await _by_name(hass, entry, set(hosts))
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        return  # removed meanwhile
    if len(matches) == 1 and (host := matches.pop()) != entry.data[CONF_HOST]:
        _LOGGER.warning("%s moved from %s to %s", entry.title, entry.data[CONF_HOST], host)
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: host})
        hass.config_entries.async_schedule_reload(entry.entry_id)
    elif not matches and instead and not _mac_shared(hass, entry, instead):
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MAC: instead})
