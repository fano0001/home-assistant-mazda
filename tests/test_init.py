"""Tests for the Mazda Connected Services integration setup and migrations.

These target ``custom_components/mazda_cs/__init__.py``. The historical core test
(``test_mazda_repair_issue``) exercised a single-entry "repair issue" that the
current OAuth2-based integration no longer implements, so it has been replaced with
coverage of the behaviour that actually exists today: config-entry migrations, the
v1 -> reauth path, the ``send_poi`` service registration, and the ``MazdaEntity``
base class shared by every platform.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE, CONF_REGION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.setup import async_setup_component
import pytest

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mazda_cs import (
    MazdaEntity,
    _enable_all_notify_settings,
    async_migrate_entry,
    async_remove_entry,
)
from custom_components.mazda_cs.const import (
    CONF_ENABLE_DEV_SENSORS,
    CONF_ENABLE_PUSH,
    CONF_FCM_CREDENTIALS,
    DOMAIN,
)

# A minimally-valid OAuth2 token blob, enough for entry.data to carry a "token".
MOCK_TOKEN = {
    "access_token": "mock-access-token",
    "refresh_token": "mock-refresh-token",
    "expires_in": 7200,
    "expires_at": 9999999999,
    "token_type": "Bearer",
}


async def test_async_setup_registers_send_poi_service(hass: HomeAssistant) -> None:
    """Setting up the domain registers the send_poi service."""
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, "send_poi")


async def test_migrate_entry_v1_to_v2(hass: HomeAssistant) -> None:
    """A v1 (email/password) entry migrates to v2 keeping only the region."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={
            CONF_REGION: "MME",
            "email": "user@example.com",
            "password": "hunter2",
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    # Region is preserved; the stale credentials are dropped so async_setup_entry
    # (no "token" key) will raise ConfigEntryAuthFailed and trigger reauth. The
    # suggested country and language are stored, but no repair is raised: the
    # reauth asks for them.
    assert entry.version == 2
    assert entry.minor_version == 6
    assert set(entry.data) == {CONF_REGION, CONF_COUNTRY, CONF_LANGUAGE}
    assert entry.data[CONF_REGION] == "MME"
    assert not ir.async_get(hass).issues


async def test_v1_upgrade_keeps_push_choice_and_masks_title(
    hass: HomeAssistant,
) -> None:
    """Push enabled after a v1 upgrade survives the next migration run."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="alexander@example.com",
        version=1,
        data={CONF_REGION: "MME", "email": "alexander@example.com"},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert entry.title == "Mazda (al•••er@ex•••.com)"
    # Push is never turned on for an upgraded entry on its own.
    assert not entry.options.get(CONF_ENABLE_PUSH, False)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ENABLE_PUSH: True}
    )
    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 6
    assert entry.options[CONF_ENABLE_PUSH] is True


async def test_migrate_entry_v2_1_reaches_current_version(
    hass: HomeAssistant,
) -> None:
    """A v2.1 entry has no step of its own, but is not left behind."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=1,
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
        options={},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 6
    # It predates push, so push stays off.
    assert not entry.options.get(CONF_ENABLE_PUSH, False)


async def test_migrate_entry_v2_2_to_v2_3_drops_enable_windows(
    hass: HomeAssistant,
) -> None:
    """v2.2 -> v2.3 removes the enable_windows option left by the deleted switch."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=2,
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
        options={CONF_ENABLE_PUSH: True, "enable_windows": True},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 6
    assert "enable_windows" not in entry.options
    # Unrelated options survive the migration.
    assert entry.options[CONF_ENABLE_PUSH] is True


async def test_migrate_entry_v2_3_to_v2_4_removes_dev_sensors_switch(
    hass: HomeAssistant,
) -> None:
    """v2.3 -> v2.4 drops the orphaned dev sensors switch but keeps the option."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=3,
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
        options={CONF_ENABLE_PUSH: True, CONF_ENABLE_DEV_SENSORS: True},
    )
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    dev_switch = ent_reg.async_get_or_create(
        "switch", DOMAIN, "VIN1_enable_dev_sensors", config_entry=entry
    )
    charging = ent_reg.async_get_or_create("switch", DOMAIN, "VIN1", config_entry=entry)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 6
    assert ent_reg.async_get(dev_switch.entity_id) is None
    assert ent_reg.async_get(charging.entity_id) is not None
    assert entry.options[CONF_ENABLE_DEV_SENSORS] is True


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Mazda (alexander@example.com)", "Mazda (al•••er@ex•••.com)"),
        ("alexander@example.com", "Mazda (al•••er@ex•••.com)"),
        # Not set by this integration, or already free of an address.
        ("Alex's Mazda", "Alex's Mazda"),
        ("Alex alexander@example.com", "Alex alexander@example.com"),
        ("Mazda (1a2b3c4d)", "Mazda (1a2b3c4d)"),
        ("Mazda (al•••er@ex•••.com)", "Mazda (al•••er@ex•••.com)"),
        ("Mazda (•••@ex•••.com)", "Mazda (•••@ex•••.com)"),
    ],
)
async def test_migrate_entry_v2_4_to_v2_5_masks_email_title(
    hass: HomeAssistant, title: str, expected: str
) -> None:
    """v2.4 -> v2.5 masks the email in generated titles and keeps other titles."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        version=2,
        minor_version=4,
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
        options={CONF_ENABLE_PUSH: True},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 6
    assert entry.title == expected
    assert entry.options == {CONF_ENABLE_PUSH: True}


async def test_migrate_entry_current_version_is_noop(hass: HomeAssistant) -> None:
    """A current-version entry is left untouched by the migration hook."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=6,
        data={
            CONF_REGION: "MNAO",
            CONF_COUNTRY: "US",
            CONF_LANGUAGE: "en",
            "token": MOCK_TOKEN,
        },
        options={CONF_ENABLE_PUSH: True},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == 2
    assert entry.minor_version == 6
    assert entry.options[CONF_ENABLE_PUSH] is True


@pytest.mark.parametrize(
    ("region", "stored", "placeholders"),
    [
        # Europe and Canada store the suggestion and ask the user to confirm it
        (
            "MME",
            {CONF_COUNTRY: "AT", CONF_LANGUAGE: "de"},
            {"country": "Österreich", "language": "Deutsch"},
        ),
        (
            "MCI",
            {CONF_COUNTRY: "CA", CONF_LANGUAGE: "en"},
            {"country": "Canada", "language": "English"},
        ),
        # A single-country region just stores its pair
        ("MNAO", {CONF_COUNTRY: "US", CONF_LANGUAGE: "en"}, None),
    ],
)
async def test_migrate_entry_v2_5_to_v2_6_stores_locale(
    hass: HomeAssistant, region: str, stored: dict, placeholders: dict | None
) -> None:
    """The suggested country and language are stored; choice regions get a repair."""
    hass.config.language = "de"
    hass.config.country = "AT"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Mazda (dr•••@ex•••.com)",
        version=2,
        minor_version=5,
        data={CONF_REGION: region, "token": MOCK_TOKEN},
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.minor_version == 6
    assert {key: entry.data[key] for key in stored} == stored
    assert entry.data["token"] == MOCK_TOKEN
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"confirm_locale_{entry.entry_id}"
    )
    if placeholders is None:
        assert issue is None
        return
    assert issue.is_fixable
    assert issue.is_persistent
    assert issue.data == {"entry_id": entry.entry_id}
    assert issue.translation_placeholders == {
        "title": "Mazda (dr•••@ex•••.com)",
        **placeholders,
    }


async def test_migrate_entry_keeps_a_stored_locale(hass: HomeAssistant) -> None:
    """An entry that already stores a choice keeps it and raises no repair."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=5,
        data={
            CONF_REGION: "MME",
            CONF_COUNTRY: "BE",
            CONF_LANGUAGE: "nl",
            "token": MOCK_TOKEN,
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert (entry.data[CONF_COUNTRY], entry.data[CONF_LANGUAGE]) == ("BE", "nl")
    assert not ir.async_get(hass).issues


async def test_remove_entry_resolves_locale_repair(hass: HomeAssistant) -> None:
    """Deleting the entry removes its open confirm-locale repair."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=5,
        data={CONF_REGION: "MME", "token": MOCK_TOKEN},
    )
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    assert ir.async_get(hass).issues

    await async_remove_entry(hass, entry)

    assert not ir.async_get(hass).issues


async def test_setup_entry_without_token_triggers_reauth(
    hass: HomeAssistant,
) -> None:
    """A v2 entry lacking an OAuth2 token fails setup and starts a reauth flow."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=2,
        data={CONF_REGION: "MNAO"},
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR

    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"]["source"] == "reauth" for flow in flows)


@pytest.mark.parametrize(
    ("region", "stored"),
    [
        ("MME", {CONF_COUNTRY: "US", CONF_LANGUAGE: "en"}),
        ("MCI", {CONF_LANGUAGE: "fr"}),
        ("MNAO", {CONF_COUNTRY: "US", CONF_LANGUAGE: "de"}),
    ],
)
async def test_setup_entry_with_invalid_stored_locale_says_how_to_fix(
    hass: HomeAssistant, region: str, stored: dict
) -> None:
    """An invalid or missing stored pair fails setup with a fix, not a traceback."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=6,
        data={CONF_REGION: region, "token": MOCK_TOKEN, **stored},
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "Reconfigure" in entry.reason
    assert not hass.config_entries.flow.async_progress()


# A representative vehicle dict as produced by the coordinator (client.get_vehicles).
VEHICLE = {
    "id": 12345,
    "vin": "JM1ABCDEFG1234567",
    "modelYear": "2021",
    "carlineName": "CX-5",
    "nickname": "My Mazda",
}


def _make_entity(hass: HomeAssistant, vehicle: dict) -> MazdaEntity:
    """Build a MazdaEntity backed by a coordinator holding a single vehicle."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(
        hass,
        logging.getLogger(__name__),
        name=DOMAIN,
        update_method=AsyncMock(),
        update_interval=None,
        config_entry=entry,
    )
    coordinator.data = [vehicle]
    return MazdaEntity(client=None, coordinator=coordinator, index=0)


async def test_entity_uses_nickname_when_present(hass: HomeAssistant) -> None:
    """vehicle_name and device_info prefer the user-set nickname."""
    entity = _make_entity(hass, VEHICLE)

    assert entity.vin == "JM1ABCDEFG1234567"
    assert entity.vehicle_id == 12345
    assert entity.data is entity.coordinator.data[0]
    assert entity.vehicle_name == "My Mazda"

    device_info = entity.device_info
    assert device_info["identifiers"] == {(DOMAIN, "JM1ABCDEFG1234567")}
    assert device_info["manufacturer"] == "Mazda"
    assert device_info["model"] == "2021 CX-5"
    assert device_info["name"] == "My Mazda"


async def test_entity_falls_back_to_model_without_nickname(
    hass: HomeAssistant,
) -> None:
    """With no nickname key, the name falls back to model year + carline."""
    vehicle = {key: value for key, value in VEHICLE.items() if key != "nickname"}
    entity = _make_entity(hass, vehicle)

    assert entity.vehicle_name == "2021 CX-5"


async def test_entity_falls_back_to_model_with_empty_nickname(
    hass: HomeAssistant,
) -> None:
    """An empty-string nickname is treated as unset."""
    entity = _make_entity(hass, {**VEHICLE, "nickname": ""})

    assert entity.vehicle_name == "2021 CX-5"


async def test_enable_notify_skips_when_all_already_on() -> None:
    """No write is issued when every toggle is already enabled."""
    client = AsyncMock()
    client.get_notify_setting.return_value = {
        "resultCode": "200S00",
        "visitNo": "1700000000000",
        "settingSaveFlag": 0,
        "doorLock": 1,
        "doorOpen": 1,
    }

    await _enable_all_notify_settings(client, [{"id": 1, "vin": "VIN1"}])

    client.get_notify_setting.assert_awaited_once_with(1)
    client.set_notify_setting.assert_not_awaited()


async def test_enable_notify_writes_filtered_all_on_payload() -> None:
    """When a toggle is off, write every setting as 1 with the save flag.

    The metadata keys in ``_NOTIFY_EXCLUDE`` and ``None`` values are dropped, and
    the remaining keys are lower-cased.
    """
    client = AsyncMock()
    client.get_notify_setting.return_value = {
        "resultCode": "200S00",
        "visitNo": "1700000000000",
        "settingSaveFlag": 0,
        "doorLock": 1,
        "doorOpen": 0,
        "tpmsWarning": None,
    }

    await _enable_all_notify_settings(client, [{"id": 2, "vin": "VIN2"}])

    client.set_notify_setting.assert_awaited_once_with(
        2, {"doorlock": 1, "dooropen": 1, "settingsaveflag": 0}
    )


async def test_enable_notify_swallows_errors() -> None:
    """A failure reading one vehicle is caught and does not raise."""
    client = AsyncMock()
    client.get_notify_setting.side_effect = Exception("boom")

    # Must not propagate.
    await _enable_all_notify_settings(client, [{"id": 3, "vin": "VIN3"}])

    client.set_notify_setting.assert_not_awaited()


async def test_failed_setup_stops_push_listener(hass: HomeAssistant) -> None:
    """SETUP_RETRY runs no async_unload_entry, so the listener must stop on its own."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=5,
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
        options={CONF_ENABLE_PUSH: True},
    )
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.get_user_info.return_value = {}
    client.attach.return_value = {}
    client.get_vehicles.side_effect = Exception("Mazda is down")
    listener = MagicMock(async_start=AsyncMock(return_value="fcm-token"))
    listener.async_stop = AsyncMock()

    with (
        patch("custom_components.mazda_cs.MazdaAPI", return_value=client),
        patch("custom_components.mazda_cs.MazdaFcmListener", return_value=listener),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session"
            ".async_ensure_token_valid",
            AsyncMock(),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    listener.async_start.assert_awaited_once()
    listener.async_stop.assert_awaited_once()


async def test_setup_loads_every_platform(hass: HomeAssistant) -> None:
    """An entry sets up on the Home Assistant release under test.

    Setup imports every platform whatever the options are, so one name an older
    release lacks (image.infer_image_type, new in HA 2025.12) fails the entry.
    CI also runs this on the hacs.json minimum.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=5,
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
    )
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.get_user_info.return_value = {}
    client.attach.return_value = {}
    client.get_vehicles.return_value = []

    with (
        patch("custom_components.mazda_cs.MazdaAPI", return_value=client),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session"
            ".async_ensure_token_valid",
            AsyncMock(),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED


_REGISTER = "custom_components.mazda_cs.pymazda.push._register"
_GCM_CREDS = {"android_id": "123", "security_token": "456", "token": "gcm-token"}


async def _remove_with_creds(hass: HomeAssistant, creds: dict | None):
    data = {CONF_REGION: "MNAO", "token": MOCK_TOKEN}
    if creds is not None:
        data[CONF_FCM_CREDENTIALS] = creds
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=5, data=data)
    with (
        patch(f"{_REGISTER}.fis_delete_installation", AsyncMock()) as fis_delete,
        patch(f"{_REGISTER}.gcm_unregister", AsyncMock()) as gcm_unregister,
    ):
        await async_remove_entry(hass, entry)
    return fis_delete, gcm_unregister


async def test_remove_entry_deletes_firebase_installation(hass: HomeAssistant) -> None:
    """FIS-path credentials delete the Firebase Installation, not a GCM unregister."""
    creds = {**_GCM_CREDS, "fid": "fid-1", "refresh_token": "fis-refresh"}
    fis_delete, gcm_unregister = await _remove_with_creds(hass, creds)

    fis_delete.assert_awaited_once()
    assert fis_delete.await_args.kwargs == {
        "fid": "fid-1",
        "refresh_token": "fis-refresh",
    }
    gcm_unregister.assert_not_awaited()


async def test_remove_entry_unregisters_gcm_fallback_token(hass: HomeAssistant) -> None:
    """Plain register3 fallback credentials (no fid) get a GCM unregister."""
    fis_delete, gcm_unregister = await _remove_with_creds(hass, _GCM_CREDS)

    fis_delete.assert_not_awaited()
    gcm_unregister.assert_awaited_once()
    assert gcm_unregister.await_args.kwargs == {
        "android_id": "123",
        "security_token": "456",
        "fcm_token": "gcm-token",
    }


async def test_remove_entry_without_push_credentials_is_noop(
    hass: HomeAssistant,
) -> None:
    """No FCM credentials (push never set up) means no Firebase call at all."""
    fis_delete, gcm_unregister = await _remove_with_creds(hass, None)

    fis_delete.assert_not_awaited()
    gcm_unregister.assert_not_awaited()
