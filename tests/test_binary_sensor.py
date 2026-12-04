"""Tests for binary sensor creation, state after a field disappears, and power-save values."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mazda_cs import binary_sensor
from custom_components.mazda_cs.binary_sensor import (
    MazdaBinarySensorEntity,
    MazdaBinarySensorEntityDescription,
    MazdaHealthBinarySensorEntity,
)
from custom_components.mazda_cs.const import DOMAIN

_VEHICLE = {
    "id": 1,
    "vin": "JM1TESTVIN",
    "modelYear": "2021",
    "carlineName": "CX-5",
    "hasFuel": True,
}

_ALWAYS = MazdaBinarySensorEntityDescription(
    key="health_always", value_fn=lambda h: None
)
_NEVER = MazdaBinarySensorEntityDescription(
    key="health_never", value_fn=lambda h: None, is_supported=lambda data: False
)


async def _health_entities(
    hass: HomeAssistant, *, health_report_available: bool
) -> list[MazdaHealthBinarySensorEntity]:
    coordinator = MagicMock(data=[dict(_VEHICLE)])
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            client=None,
            coordinator=coordinator,
            health_coordinator=MagicMock(),
            health_report_available=health_report_available,
        )
    )
    added = []
    with (
        patch.object(binary_sensor, "BINARY_SENSOR_ENTITIES", []),
        patch.object(binary_sensor, "HEALTH_BINARY_SENSOR_ENTITIES", [_ALWAYS, _NEVER]),
    ):
        await binary_sensor.async_setup_entry(hass, entry, added.extend)
    return added


async def test_health_entities_respect_is_supported(hass: HomeAssistant) -> None:
    """A health description whose is_supported is False creates no entity."""
    entities = await _health_entities(hass, health_report_available=True)

    assert [e.entity_description.key for e in entities] == ["health_always"]


async def test_no_health_entities_without_permission(hass: HomeAssistant) -> None:
    """Without the healthReports service no health entity is created."""
    entities = await _health_entities(hass, health_report_available=False)

    assert entities == []


@pytest.mark.parametrize(
    ("raw", "supported", "is_on"),
    [
        (0, True, False),
        (1, True, True),
        # Not supported; also never "on" if it turns up after setup.
        (2, False, False),
        (None, False, False),
    ],
)
def test_power_save_mode(raw, supported, is_on) -> None:
    """Only 1 is power save; 2 means the vehicle does not support it."""
    description = next(
        d for d in binary_sensor.BINARY_SENSOR_ENTITIES if d.key == "pw_sav_mode"
    )
    data = {"status": {"vehicleCondition": {"pwSavMode": raw}}}

    assert description.is_supported(data) is supported
    assert description.value_fn(data) is is_on


def _binary_sensor(
    hass: HomeAssistant, key: str, vehicle: dict
) -> MazdaBinarySensorEntity:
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
    coordinator.data = [{**_VEHICLE, **vehicle}]
    description = next(d for d in binary_sensor.BINARY_SENSOR_ENTITIES if d.key == key)
    return MazdaBinarySensorEntity(None, coordinator, 0, description)


@pytest.mark.parametrize(
    ("key", "vehicle", "set_field"),
    [
        (
            "pw_sav_mode",
            {"status": {"vehicleCondition": {"pwSavMode": 0}}},
            lambda data, value: data["status"]["vehicleCondition"].update(
                pwSavMode=value
            ),
        ),
        (
            "tns_lamp",
            {"status": {"tnsLight": {"tnsLamp": 0}}},
            lambda data, value: data["status"]["tnsLight"].update(tnsLamp=value),
        ),
        (
            "ev_plugged_in",
            {"isElectric": True, "evStatus": {"chargeInfo": {"pluggedIn": False}}},
            lambda data, value: data["evStatus"]["chargeInfo"].update(
                pluggedIn=value
            ),
        ),
    ],
)
async def test_binary_sensor_unknown_when_field_disappears(
    hass: HomeAssistant, key, vehicle, set_field
) -> None:
    """A null field after setup makes the sensor unknown instead of "off"."""
    sensor = _binary_sensor(hass, key, vehicle)
    assert sensor.available is True
    assert sensor.is_on is False

    set_field(sensor.coordinator.data[0], None)

    assert sensor.available is True
    assert sensor.is_on is None


async def test_power_save_mode_unknown_when_unsupported_after_setup(
    hass: HomeAssistant,
) -> None:
    """A later 2 (not supported) makes the power-save sensor unknown, not "off"."""
    sensor = _binary_sensor(
        hass, "pw_sav_mode", {"status": {"vehicleCondition": {"pwSavMode": 1}}}
    )
    assert sensor.is_on is True

    sensor.coordinator.data[0]["status"]["vehicleCondition"]["pwSavMode"] = 2

    assert sensor.available is True
    assert sensor.is_on is None


async def test_binary_sensor_unavailable_when_coordinator_fails(
    hass: HomeAssistant,
) -> None:
    """A failed poll, not a missing field, is what makes the sensor unavailable."""
    sensor = _binary_sensor(
        hass, "pw_sav_mode", {"status": {"vehicleCondition": {"pwSavMode": 0}}}
    )
    sensor.coordinator.last_update_success = False

    assert sensor.available is False


async def test_setup_skips_binary_sensors_unsupported_at_setup(
    hass: HomeAssistant,
) -> None:
    """Only sensors that pass is_supported at setup exist, so only they can turn unknown."""
    wanted = ("pw_sav_mode", "tns_lamp")
    sensor = _binary_sensor(
        hass,
        "pw_sav_mode",
        {"status": {"vehicleCondition": {"pwSavMode": 2}, "tnsLight": {"tnsLamp": 0}}},
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            client=None,
            coordinator=sensor.coordinator,
            health_coordinator=MagicMock(),
            health_report_available=False,
        )
    )
    descriptions = [
        d for d in binary_sensor.BINARY_SENSOR_ENTITIES if d.key in wanted
    ]
    added = []
    with patch.object(binary_sensor, "BINARY_SENSOR_ENTITIES", descriptions):
        await binary_sensor.async_setup_entry(hass, entry, added.extend)

    assert [e.entity_description.key for e in added] == ["tns_lamp"]


@pytest.mark.parametrize(
    ("key", "has_rear_door", "supported"),
    [
        ("rear_left_door", True, True),
        ("rear_left_door", False, False),
        ("rear_right_door", True, True),
        ("rear_right_door", False, False),
        # A two-door car still has a trunk; the app shows it on the 2-door outline.
        ("trunk", True, True),
        ("trunk", False, True),
    ],
)
def test_rear_door_gate(key, has_rear_door, supported) -> None:
    """hasRearDoor hides only the rear doors, never the trunk."""
    description = next(
        d for d in binary_sensor.BINARY_SENSOR_ENTITIES if d.key == key
    )

    assert description.is_supported({"hasRearDoor": has_rear_door}) is supported


@pytest.mark.parametrize("has_bonnet", [True, False])
def test_hood_is_always_created(has_bonnet) -> None:
    """bonnetOpenFlg 2 cars still report the hood (issue #74), so it gates nothing."""
    description = next(
        d for d in binary_sensor.BINARY_SENSOR_ENTITIES if d.key == "hood"
    )

    assert description.is_supported({"hasBonnet": has_bonnet}) is True
