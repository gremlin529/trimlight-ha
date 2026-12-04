"""Patterns that share a name but differ: the notice in Repairs and its fix.

Run with: pip install pytest-homeassistant-custom-component && pytest tests -o asyncio_mode=auto
"""

from dataclasses import replace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight_select.const import DOMAIN
from custom_components.trimlight_select.groups import async_update_mismatch_issues, look
from custom_components.trimlight_select.protocol import Detail, DeviceInfo, Pattern, TrimlightError

RED, GREEN = b"\xff\x00\x00", b"\x00\xff\x00"


def pattern(pid, name, color, unused=b"\x00"):
    return Pattern(pid, name, 2, 9, 128, 255, b"\x02" + bytes(6), color + unused * 18)


class FakeController:
    """Stands in for the network client."""

    def __init__(self, host, patterns):
        self.host = host
        self.saved = {p.id: p for p in patterns}
        self.down = False
        self.ignore_saves = False

    async def device_info(self, now=None):
        if self.down:
            raise TrimlightError("down")
        return DeviceInfo(self.host, 0, 0, 0, 100)

    async def detail(self):
        return Detail(list(self.saved), [], [])

    async def patterns(self, ids):
        return [self.saved[i] for i in ids]

    async def schedules(self, ids):
        return []

    async def update_pattern(self, p):
        if not self.ignore_saves:
            self.saved[p.id] = p


@pytest.fixture
async def house(hass, enable_custom_integrations):
    fakes = {
        "front": FakeController("front", [pattern(1, "Christmas", RED), pattern(2, "Same", RED)]),
        # "Same" differs only in unused colour slots, which nobody can see.
        "back": FakeController("back", [pattern(5, "christmas", GREEN), pattern(6, "Same", RED, b"\x07")]),
    }
    entries = {h: MockConfigEntry(domain=DOMAIN, title=h, unique_id=h, data={"host": h}) for h in fakes}
    group = MockConfigEntry(
        domain=DOMAIN, title="House", data={"type": "group", "members": [e.entry_id for e in entries.values()]}
    )
    for e in (*entries.values(), group):
        e.add_to_hass(hass)
    with patch("custom_components.trimlight_select.Trimlight", side_effect=lambda h: fakes[h]):
        assert await async_setup_component(hass, "repairs", {})
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        assert group.state is ConfigEntryState.LOADED
        async_update_mismatch_issues(hass, group)
        yield fakes, entries, group


def issues(hass):
    return [i for (d, i) in ir.async_get(hass).issues if d == DOMAIN]


async def start_fix(client, issue_id):
    r = await client.post("/api/repairs/issues/fix", json={"handler": DOMAIN, "issue_id": issue_id})
    assert r.status == 200
    return await r.json()


def test_static_patterns_that_look_the_same():
    def static(speed, counts, colors):
        return Pattern(1, "x", 2, 0, speed, 255, bytes(counts).ljust(7, b"\0"), b"".join(colors).ljust(21, b"\0"))

    one = static(127, [1], [RED])
    assert look(one) == look(static(10, [4, 1], [RED, RED]))
    assert look(static(1, [1, 1], [RED, GREEN])) == look(static(1, [1, 1, 1, 1], [RED, GREEN, RED, GREEN]))
    assert look(one) != look(static(127, [1, 1], [RED, GREEN]))
    # Once it moves, speed shows.
    assert look(replace(one, effect=9)) != look(replace(one, effect=9, speed=10))


async def test_keep_one_version(hass, hass_client, house):
    fakes, entries, _ = house
    (issue_id,) = issues(hass)
    client = await hass_client()
    form = await start_fix(client, issue_id)
    assert form["step_id"] == "choose"
    r = await client.post(
        f"/api/repairs/issues/fix/{form['flow_id']}", json={"keep": entries["back"].entry_id}
    )
    assert (await r.json())["type"] == "create_entry"
    assert fakes["front"].saved[1] == replace(fakes["back"].saved[5], id=1)
    assert not issues(hass)


async def test_save_that_does_not_take(hass, hass_client, house):
    fakes, entries, _ = house
    fakes["front"].ignore_saves = True
    client = await hass_client()
    form = await start_fix(client, issues(hass)[0])
    r = await client.post(
        f"/api/repairs/issues/fix/{form['flow_id']}", json={"keep": entries["back"].entry_id}
    )
    assert (await r.json())["errors"] == {"base": "not_saved"}
    assert issues(hass)


async def test_fixed_in_the_app_meanwhile(hass, hass_client, house):
    fakes, _, _ = house
    fakes["front"].saved[1] = pattern(1, "Christmas", GREEN)
    result = await start_fix(await hass_client(), issues(hass)[0])
    assert (result["type"], result["reason"]) == ("abort", "already_match")
    assert not issues(hass)


async def test_controller_down(hass, hass_client, house):
    fakes, entries, group = house
    issue_id = issues(hass)[0]
    fakes["front"].down = True
    result = await start_fix(await hass_client(), issue_id)
    assert (result["type"], result["reason"]) == ("abort", "cannot_connect")
    # The notice stays while a controller is missing, and goes with the group.
    await hass.config_entries.async_unload(entries["front"].entry_id)
    async_update_mismatch_issues(hass, group)
    assert issues(hass) == [issue_id]
    await hass.config_entries.async_remove(group.entry_id)
    assert not issues(hass)
