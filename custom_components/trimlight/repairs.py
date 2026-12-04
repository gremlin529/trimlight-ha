"""The fix for a pattern that differs between a group's controllers: pick
whose version to keep, and the others get a copy of it."""

from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import DOMAIN
from .coordinator import TrimlightCoordinator, describe
from .groups import all_members_ready, look, member_coordinators, mismatched_patterns
from .protocol import Pattern

CONF_KEEP = "keep"


def _summary(p: Pattern) -> str:
    """A pattern's look as Markdown, with its colours as coloured dots."""
    d = describe(p)
    look = f"speed {d['speed']}%, brightness {d['brightness']}%"
    if "preset" in d:
        return f"colour wheel pattern {d['preset']}, {look}"
    dots = " ".join(
        f'<font color="{color}">{"●" * min(count, 10)}</font> {count} × {color}'
        for color, count in zip(d["colors"], d["counts"])
    )
    return f"{dots}, {d['effect']}, {look}"


class PatternMismatchFlow(RepairsFlow):
    def __init__(self, entry_id: str, key: str) -> None:
        self._entry_id = entry_id
        self._key = key

    def _versions(self) -> list[tuple[TrimlightCoordinator, Pattern]]:
        """Each controller's version, or nothing if they match."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return []
        return mismatched_patterns(member_coordinators(self.hass, entry)).get(self._key, [])

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is not None:
            if not all_members_ready(self.hass, entry):
                return self.async_abort(reason="cannot_connect")
            # Patterns edited in the app can take a while to be noticed, so
            # read them again before anything is copied over.
            read = await asyncio.gather(*(c.refresh_library() for c in member_coordinators(self.hass, entry)))
            if not all(read):
                return self.async_abort(reason="cannot_connect")
        if not self._versions():
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="already_match")
        return await self.async_step_choose()

    async def async_step_choose(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        versions = self._versions()
        if user_input is not None:
            kept = next((p for c, p in versions if c.config_entry.entry_id == user_input[CONF_KEEP]), None)
            if kept is not None:
                try:
                    for c, p in versions:
                        if look(p) != look(kept):
                            await c.copy_pattern(kept)
                except HomeAssistantError:
                    errors["base"] = "not_saved"
            # The controllers don't confirm a save; what they read back does.
            versions = self._versions()
            if not versions and not errors:
                return self.async_create_entry(data={})
            errors["base"] = "not_saved"
        if not versions:
            return self.async_abort(reason="already_match")

        options = [SelectOptionDict(value=c.config_entry.entry_id, label=c.config_entry.title) for c, _ in versions]
        return self.async_show_form(
            step_id="choose",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_KEEP): SelectSelector(
                        SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "pattern": versions[0][1].name,
                "versions": "\n".join(f"- **{c.config_entry.title}**: {_summary(p)}" for c, p in versions),
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    data = data or {}
    return PatternMismatchFlow(str(data.get("entry_id")), str(data.get("pattern")))
