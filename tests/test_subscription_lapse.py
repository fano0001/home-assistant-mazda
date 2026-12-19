"""Tests for a lapsed Connected Services subscription.

Live behaviour (MNAO, 2026-12-19) these are built on: once a trial ended, every
getVehicleStatus answered 400C04 "Please check the input and try again."; after a
reload, getVecBaseInfos still listed the vehicle with vinRegistStatus 1 (not
enrolled) and getSubscriptionStatus reported every service as status 3.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_REGION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import pytest

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mazda_cs import (
    VEHICLE_INACTIVE,
    MazdaEntity,
    _async_poll_vehicles,
    _log_unenrolled_vehicles,
    _update_no_active_vehicle_issue,
    async_remove_config_entry_device,
    no_active_vehicle_issue_id,
)
from custom_components.mazda_cs.const import DOMAIN
from custom_components.mazda_cs.pymazda.client import Client
from custom_components.mazda_cs.pymazda.connection import Connection
from custom_components.mazda_cs.pymazda.exceptions import (
    MazdaException,
    MazdaInvalidInputException,
)

VIN_A = "JM1TESTVIN0001111"
VIN_B = "JM1TESTVIN0002222"
INPUT_ERROR = "Please check the input and try again. (400C04)"

MOCK_TOKEN = {
    "access_token": "mock-access-token",
    "refresh_token": "mock-refresh-token",
    "expires_in": 7200,
    "expires_at": 9999999999,
    "token_type": "Bearer",
}


def _make_client() -> Client:
    client = Client(
        user_sub="test-sub",
        region="MNAO",
        access_token_provider=AsyncMock(return_value="token"),
        websession=AsyncMock(),
    )
    client.controller = AsyncMock()
    return client


def _vec_base_infos(*vehicles: tuple[str, int]) -> dict:
    """A getVecBaseInfos answer listing (vin, vinRegistStatus) pairs."""
    info = json.dumps({"OtherInformation": {"modelYear": "2024"}})
    return {
        "vecBaseInfos": [
            {
                "vin": vin,
                "Vehicle": {
                    "vehicleInformation": info,
                    "CvInformation": {"internalVin": n},
                },
            }
            for n, (vin, _) in enumerate(vehicles, start=1)
        ],
        "vehicleFlags": [{"vinRegistStatus": status} for _, status in vehicles],
    }


def _subscriptions(vin: str, vehicle_status: int) -> dict:
    return {
        "cvSubscriptions": [
            {
                "vin": vin,
                "subscriptions": [
                    {"id": 4, "name": "emergencyCall", "status": 1},
                    {"id": 15, "name": "vehicleStatus", "status": vehicle_status},
                ],
            }
        ]
    }


# --- connection ------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"state": "E", "error": INPUT_ERROR}, id="error-text"),
        pytest.param(
            {"state": "E", "errorCode": 920000, "extraCode": "400C04", "error": "x"},
            id="extra-code",
        ),
    ],
)
async def test_400c04_raises_invalid_input(body) -> None:
    """400C04 has its own type, still a MazdaException for every other caller."""
    resp = MagicMock(status=200)
    resp.json = AsyncMock(return_value=body)
    session = MagicMock(request=AsyncMock(return_value=resp))
    conn = Connection("test-sub", "MNAO", AsyncMock(), websession=session)

    with pytest.raises(MazdaInvalidInputException, match="Request failed"):
        await conn._Connection__send_api_request("POST", "service/checkVersion")

    assert issubclass(MazdaInvalidInputException, MazdaException)


async def test_other_errors_stay_generic() -> None:
    resp = MagicMock(status=200)
    resp.json = AsyncMock(return_value={"state": "E", "error": "Other (400C09)"})
    session = MagicMock(request=AsyncMock(return_value=resp))
    conn = Connection("test-sub", "MNAO", AsyncMock(), websession=session)

    with pytest.raises(MazdaException) as exc:
        await conn._Connection__send_api_request("POST", "service/checkVersion")

    assert not isinstance(exc.value, MazdaInvalidInputException)


# --- client ----------------------------------------------------------------


async def test_get_vehicles_records_unenrolled_vins() -> None:
    client = _make_client()
    client.controller.get_vec_base_infos.return_value = _vec_base_infos(
        (VIN_A, 3), (VIN_B, 1)
    )
    client.controller.get_nickname.return_value = ""

    vehicles = await client.get_vehicles()

    assert [v["vin"] for v in vehicles] == [VIN_A]
    assert client.unenrolled_vins == [VIN_B]


@pytest.mark.parametrize(
    ("subscriptions", "expected_a"),
    [
        pytest.param(_subscriptions(VIN_A, 1), True, id="subscribed"),
        pytest.param(_subscriptions(VIN_A, 3), False, id="lapsed-status-3"),
        pytest.param(_subscriptions(VIN_A, 2), False, id="unsubscribed"),
        pytest.param({"cvSubscriptions": []}, True, id="vin-not-listed"),
        pytest.param(Exception("boom"), True, id="check-failed"),
    ],
)
async def test_connected_services_activity(subscriptions, expected_a) -> None:
    """Enrollment decides; a non-subscribed vehicleStatus also counts as inactive."""
    client = _make_client()
    client.controller.get_vec_base_infos.return_value = _vec_base_infos(
        (VIN_A, 3), (VIN_B, 1)
    )
    if isinstance(subscriptions, Exception):
        client.controller.get_subscription_status.side_effect = subscriptions
    else:
        client.controller.get_subscription_status.return_value = subscriptions

    activity = await client.get_connected_services_activity()

    assert activity == {VIN_A: expected_a, VIN_B: False}


# --- polling ---------------------------------------------------------------


def _vehicle(vin: str, vehicle_id: int, **extra) -> dict:
    return {"vin": vin, "id": vehicle_id, "isElectric": False, **extra}


def _poll_client(activity: dict | Exception) -> MagicMock:
    """Vehicle 2 is refused with 400C04; the activity check answers ``activity``."""
    client = MagicMock()

    async def get_vehicle_status(vehicle_id):
        if vehicle_id == 2:
            raise MazdaInvalidInputException("Request failed: " + INPUT_ERROR)
        return {"fresh": vehicle_id}

    client.get_vehicle_status = AsyncMock(side_effect=get_vehicle_status)
    if isinstance(activity, Exception):
        client.get_connected_services_activity = AsyncMock(side_effect=activity)
    else:
        client.get_connected_services_activity = AsyncMock(return_value=activity)
    return client


async def test_lapse_mid_session_keeps_slot_and_other_vehicle(caplog) -> None:
    """The lapsed vehicle keeps its slot (entities index by position), stops being
    polled and is logged once; the active one keeps updating."""
    client = _poll_client({VIN_A: True, VIN_B: False})
    vehicles = [_vehicle(VIN_A, 1), _vehicle(VIN_B, 2, status={"old": True})]

    with caplog.at_level(logging.WARNING):
        first = await _async_poll_vehicles(client, vehicles)
        second = await _async_poll_vehicles(client, vehicles)

    assert [v["vin"] for v in first] == [VIN_A, VIN_B]
    assert second == first
    assert first[0]["status"] == {"fresh": 1}
    assert first[1][VEHICLE_INACTIVE] is True
    assert first[1]["status"] == {"old": True}
    # Vehicle 2 is asked once, then skipped.
    assert [c.args[0] for c in client.get_vehicle_status.await_args_list] == [1, 2, 1]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "…2222" in warnings[0]
    assert VIN_B not in caplog.text


async def test_lapse_before_first_status_leaves_vehicle_out() -> None:
    """With no status to show, the vehicle is not handed to the entities at all."""
    client = _poll_client({VIN_A: True, VIN_B: False})
    vehicles = [_vehicle(VIN_A, 1), _vehicle(VIN_B, 2)]

    polled = await _async_poll_vehicles(client, vehicles)

    assert [v["vin"] for v in polled] == [VIN_A]
    assert vehicles[1][VEHICLE_INACTIVE] is True


@pytest.mark.parametrize(
    "activity",
    [
        pytest.param({VIN_A: True, VIN_B: True}, id="still-active"),
        pytest.param({VIN_A: True}, id="vin-unknown"),
        pytest.param(Exception("down"), id="check-failed"),
    ],
)
async def test_unconfirmed_400c04_fails_the_update(activity) -> None:
    """400C04 is a general input error: unconfirmed, it fails the update as before."""
    client = _poll_client(activity)
    vehicles = [_vehicle(VIN_A, 1), _vehicle(VIN_B, 2)]

    with pytest.raises(MazdaInvalidInputException):
        await _async_poll_vehicles(client, vehicles)

    assert VEHICLE_INACTIVE not in vehicles[1]


# --- repair ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("vehicles", "unenrolled", "raised"),
    [
        pytest.param(
            [{"vin": VIN_A, VEHICLE_INACTIVE: True}], [], True, id="only-vehicle-lapsed"
        ),
        pytest.param([], [VIN_A], True, id="only-vehicle-unenrolled"),
        pytest.param(
            [{"vin": VIN_A}, {"vin": VIN_B, VEHICLE_INACTIVE: True}],
            [],
            False,
            id="one-of-two-lapsed",
        ),
        pytest.param([{"vin": VIN_A}], [VIN_B], False, id="one-active-one-unenrolled"),
        pytest.param([], [], False, id="no-vehicles-at-all"),
    ],
)
async def test_repair_only_when_nothing_is_active(
    hass: HomeAssistant, vehicles, unenrolled, raised
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Mazda (te••@ex••.com)")
    entry.add_to_hass(hass)
    issue_id = no_active_vehicle_issue_id(entry.entry_id)

    _update_no_active_vehicle_issue(hass, entry, vehicles, unenrolled)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert (issue is not None) is raised
    if raised:
        assert not issue.is_fixable
        assert issue.translation_placeholders == {"title": entry.title}


async def test_repair_clears_once_a_vehicle_is_active(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    issue_id = no_active_vehicle_issue_id(entry.entry_id)

    _update_no_active_vehicle_issue(hass, entry, [], [VIN_A])
    _update_no_active_vehicle_issue(hass, entry, [{"vin": VIN_A}], [])

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# --- entities and devices --------------------------------------------------


def _entity(hass: HomeAssistant, vehicle: dict) -> MazdaEntity:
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
    coordinator.last_update_success = True
    return MazdaEntity(client=None, coordinator=coordinator, index=0)


async def test_entity_unavailable_once_inactive(hass: HomeAssistant) -> None:
    vehicle = {"vin": VIN_A, "id": 1, "modelYear": "2024", "carlineName": "MAZDA3"}
    entity = _entity(hass, vehicle)
    assert entity.available

    vehicle[VEHICLE_INACTIVE] = True

    assert not entity.available


@pytest.mark.parametrize(
    ("loaded", "allowed"),
    [
        pytest.param([{"vin": VIN_A}], False, id="loaded-vehicle"),
        pytest.param([{"vin": VIN_B}], True, id="left-out-vehicle"),
        pytest.param(None, True, id="no-data"),
    ],
)
async def test_device_delete_only_for_vehicles_not_loaded(loaded, allowed) -> None:
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=SimpleNamespace(data=loaded))
    )
    device = MagicMock(spec=dr.DeviceEntry, identifiers={(DOMAIN, VIN_A)})

    assert await async_remove_config_entry_device(None, entry, device) is allowed


async def test_device_delete_allowed_when_entry_not_loaded() -> None:
    device = MagicMock(spec=dr.DeviceEntry, identifiers={(DOMAIN, VIN_A)})

    assert await async_remove_config_entry_device(None, SimpleNamespace(), device)


# --- setup -----------------------------------------------------------------


async def _setup(hass: HomeAssistant, client: AsyncMock) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=5,
        title="Mazda (te••@ex••.com)",
        data={CONF_REGION: "MNAO", "token": MOCK_TOKEN},
    )
    entry.add_to_hass(hass)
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
    return entry


def _setup_client(unenrolled: list[str]) -> AsyncMock:
    client = AsyncMock()
    client.get_user_info.return_value = {}
    client.attach.return_value = {}
    client.get_vehicles.return_value = []
    client.unenrolled_vins = unenrolled
    return client


async def test_setup_with_only_unenrolled_vehicle_raises_repair(
    hass: HomeAssistant, caplog
) -> None:
    """The silent zero-vehicle load seen live now says why."""
    client = _setup_client([VIN_A])

    with caplog.at_level(logging.WARNING, logger="custom_components.mazda_cs"):
        entry = await _setup(hass, client)

    assert entry.state is ConfigEntryState.LOADED
    issue_id = no_active_vehicle_issue_id(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert "…1111" in caplog.text
    assert VIN_A not in caplog.text

    await hass.config_entries.async_unload(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("vehicles", "level"),
    [
        pytest.param([{"vin": VIN_A}], logging.INFO, id="beside-an-active-vehicle"),
        pytest.param(
            [{"vin": VIN_A, VEHICLE_INACTIVE: True}], logging.WARNING, id="none-active"
        ),
        pytest.param([], logging.WARNING, id="no-other-vehicle"),
    ],
)
def test_unenrolled_vehicle_logged_without_assuming_renewal(
    caplog, vehicles, level
) -> None:
    """Subscribing only some vehicles is a choice: info beside an active one."""
    with caplog.at_level(logging.INFO, logger="custom_components.mazda_cs"):
        _log_unenrolled_vehicles([VIN_B], vehicles)

    assert [r.levelno for r in caplog.records] == [level]
    assert "…2222" in caplog.text
    assert "reload" in caplog.text
    assert VIN_B not in caplog.text
