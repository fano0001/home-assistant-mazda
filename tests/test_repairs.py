"""Tests for the confirm-locale repair raised by the minor_version 6 migration.

Chore:remove confirm-locale repair in June 2027 or later,
with repairs.py (see its removal plan).
"""

from unittest.mock import patch

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE, CONF_REGION
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mazda_cs import async_migrate_entry
from custom_components.mazda_cs.const import DOMAIN

TOKEN = {
    "access_token": "access",
    "refresh_token": "refresh",
    "expires_at": 9999999999,
    "expires_in": 3600,
}


@pytest.fixture
async def migrated_entry(hass: HomeAssistant) -> MockConfigEntry:
    """A Europe entry migrated from 2.5, with hass.config suggesting de/AT."""
    hass.config.language = "de"
    hass.config.country = "AT"
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, DOMAIN, {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Mazda (dr•••@ex•••.com)",
        version=2,
        minor_version=5,
        data={CONF_REGION: "MME", "token": TOKEN},
    )
    entry.add_to_hass(hass)
    assert await async_migrate_entry(hass, entry)
    return entry


async def _start_fix_flow(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    return await repairs_flow_manager(hass).async_init(
        DOMAIN, data={"issue_id": f"confirm_locale_{entry.entry_id}"}
    )


def _schema_defaults(result: dict) -> dict:
    return {str(key): key.default() for key in result["data_schema"].schema}


async def test_fix_flow_shows_the_stored_locale(
    hass: HomeAssistant, migrated_entry: MockConfigEntry
) -> None:
    """The repair names the stored country and language and pre-selects them."""
    result = await _start_fix_flow(hass, migrated_entry)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {
        "title": "Mazda (dr•••@ex•••.com)",
        "country": "Österreich",
        "language": "Deutsch",
    }
    assert _schema_defaults(result) == {"country": "AT", "language": "de"}


async def test_confirming_keeps_the_entry_and_resolves_the_issue(
    hass: HomeAssistant, migrated_entry: MockConfigEntry
) -> None:
    """Confirming the stored values resolves the repair without a reload."""
    result = await _start_fix_flow(hass, migrated_entry)

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await repairs_flow_manager(hass).async_configure(
            result["flow_id"], {"country": "AT", "language": "de"}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    reload.assert_not_called()
    assert not ir.async_get(hass).issues


async def test_changing_stores_the_choice_and_reloads(
    hass: HomeAssistant, migrated_entry: MockConfigEntry
) -> None:
    """A different choice is stored and the entry reloads to send it."""
    result = await _start_fix_flow(hass, migrated_entry)

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await repairs_flow_manager(hass).async_configure(
            result["flow_id"], {"country": "CH", "language": "fr"}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert migrated_entry.data[CONF_COUNTRY] == "CH"
    assert migrated_entry.data[CONF_LANGUAGE] == "fr"
    assert migrated_entry.data["token"] == TOKEN
    reload.assert_called_once_with(migrated_entry.entry_id)
    assert not ir.async_get(hass).issues
