"""Adds a Trimlight controller (found on the network, or typed), or a group
of controllers in the same space."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import CONF_MAC, CONF_MEMBERS, CONF_TYPE, DOMAIN, TYPE_GROUP
from .groups import is_group, member_ids
from .locate import async_mac, async_own_networks
from .protocol import Trimlight, TrimlightError, discover

_LOGGER = logging.getLogger(__name__)


def _controllers(entries: list[ConfigEntry]) -> list[SelectOptionDict]:
    return [SelectOptionDict(value=e.entry_id, label=e.title) for e in entries if not is_group(e)]


def _members_selector(options: list[SelectOptionDict]) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST))


def _connection(host: str, mac: str | None) -> dict[str, str]:
    return {CONF_HOST: host, CONF_MAC: mac} if mac else {CONF_HOST: host}


class TrimlightConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._found: list[str] | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return GroupOptionsFlow()

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        return is_group(config_entry)  # only a group has anything to change

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # A group needs controllers to put in it.
        if len(_controllers(self._async_current_entries())) < 2:
            return await self.async_step_controller()
        return self.async_show_menu(step_id="user", menu_options=["controller", "group"])

    # -------------------------------------------------------- controller

    async def async_step_controller(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            self._async_abort_entries_match({CONF_HOST: host})
            try:
                info = await Trimlight(host).device_info()
            except TrimlightError:
                errors["base"] = "cannot_connect"
            else:
                mac = await async_mac(self.hass, host)
                if mac:
                    self._async_abort_entries_match({CONF_MAC: mac})
                # Controllers added before MAC addresses were known have their
                # first IP address as their ID; their entity IDs hang off it.
                await self.async_set_unique_id(mac or host)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=info.name, data=_connection(host, mac))

        if self._found is None:
            # The controllers have no discovery protocol: like the Trimlight
            # app, try their port on every address of this network.
            self._found = []
            try:
                configured = {e.data.get(CONF_HOST) for e in self._async_current_entries()}
                for own_ip, prefix in await async_own_networks(self.hass):
                    found = await discover(own_ip, prefix)
                    _LOGGER.info("Trimlight scan of %s/%s found %s", own_ip, prefix, found or "nothing")
                    self._found += [h for h in found if h not in configured and h not in self._found]
            except Exception:  # noqa: BLE001 - a failed scan just means typing the address
                _LOGGER.exception("Trimlight network scan failed")

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=self._found[0] if self._found else ""): SelectSelector(
                    SelectSelectorConfig(options=self._found, custom_value=True, mode=SelectSelectorMode.DROPDOWN)
                )
            }
        )
        return self.async_show_form(
            step_id="controller",
            data_schema=schema,
            errors=errors,
            description_placeholders={"found": str(len(self._found))},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Changes a controller's address by hand, keeping everything else."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if is_group(entry):
            return self.async_abort(reason="use_configure")
        errors: dict[str, str] = {}
        host = entry.data[CONF_HOST]
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            if host != entry.data[CONF_HOST]:
                self._async_abort_entries_match({CONF_HOST: host})
            try:
                await Trimlight(host).device_info()
            except TrimlightError:
                errors["base"] = "cannot_connect"
            else:
                mac = await async_mac(self.hass, host)
                self.hass.config_entries.async_update_entry(entry, data=_connection(host, mac))
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required(CONF_HOST, default=host): TextSelector()}),
            errors=errors,
        )

    # ------------------------------------------------------------- group

    async def async_step_group(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        options = _controllers(self._async_current_entries())
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            members = user_input.get(CONF_MEMBERS, [])
            if not name:
                errors[CONF_NAME] = "name_required"
            elif len(members) < 2:
                errors[CONF_MEMBERS] = "two_members"
            else:
                return self.async_create_entry(
                    title=name, data={CONF_TYPE: TYPE_GROUP, CONF_MEMBERS: members}
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=(user_input or {}).get(CONF_NAME, "")): TextSelector(),
                vol.Required(CONF_MEMBERS, default=(user_input or {}).get(CONF_MEMBERS, [])): _members_selector(options),
            }
        )
        return self.async_show_form(step_id="group", data_schema=schema, errors=errors)


class GroupOptionsFlow(OptionsFlow):
    """Changes which controllers are in a group."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if len(user_input.get(CONF_MEMBERS, [])) < 2:
                errors[CONF_MEMBERS] = "two_members"
            else:
                return self.async_create_entry(data={CONF_MEMBERS: user_input[CONF_MEMBERS]})
        options = _controllers(self.hass.config_entries.async_entries(DOMAIN))
        current = [m for m in member_ids(self.config_entry) if any(o["value"] == m for o in options)]
        schema = vol.Schema({vol.Required(CONF_MEMBERS, default=current): _members_selector(options)})
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
