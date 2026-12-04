"""Repairs for Mazda Connected Services.

The only repair confirms the country and language that the minor_version 6
migration stored from hass.config for an existing Europe or Canada entry.

Chore:remove confirm-locale repair in June 2027 or later
(about six months after the release that ships it). Removal plan:

1. Delete this file, ``tests/test_repairs.py`` and the ``issues`` section of
   ``strings.json`` / ``translations/en.json``.
2. Delete the confirm-locale helpers in ``locales.py`` and their calls in the
   migration, reconfigure and ``async_remove_entry`` (all tagged like this line).
3. Add a minor_version 7 migration that deletes any confirm-locale issue still
   open: the issue is persistent and would otherwise stay listed with no text and
   no fix flow.
4. Keep the minor_version 6 step that stores the suggested country and language:
   an entry still on minor_version 5 needs it once the fallbacks are gone.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE, CONF_REGION
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .config_flow import locale_from_input, locale_schema
from .locales import configured_locale, locale_placeholders


class ConfirmLocaleRepairFlow(RepairsFlow):
    """Confirm or change the country and language a migration stored."""

    def __init__(self, entry_id: str) -> None:
        """Initialize the flow for one config entry."""
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Start the flow; its input is the issue, not a form answer."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the stored country and language; saving resolves the issue."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            # The entry is gone; finishing the flow clears the stale issue.
            return self.async_create_entry(data={})

        region = entry.data[CONF_REGION]
        if user_input is not None:
            locale = locale_from_input(region, user_input)
            if self.hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_COUNTRY: locale.country,
                    CONF_LANGUAGE: locale.language,
                },
            ):
                # Reload only on a change: setup attaches and registers push with
                # the new values.
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data={})

        current = configured_locale(self.hass, region, entry.data)
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema(locale_schema(region, current)),
            description_placeholders={
                "title": entry.title,
                **locale_placeholders(region, current),
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for a confirm-locale issue."""
    return ConfirmLocaleRepairFlow(str((data or {}).get("entry_id", "")))
