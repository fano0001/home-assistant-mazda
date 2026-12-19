"""The Mazda Connected Services integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import re
from typing import TYPE_CHECKING

import aiohttp
import jwt
import voluptuous as vol


from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE, CONF_REGION, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import (
    aiohttp_client,
    config_entry_oauth2_flow,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import MazdaAuth
from .const import (
    CONF_ENABLE_DEV_SENSORS,
    CONF_ENABLE_PUSH,
    CONF_ENABLE_VEHICLE_IMAGES,
    CONF_FCM_CREDENTIALS,
    DOMAIN,
)
from .fcm_listener import MazdaFcmListener
from .pymazda.push._conductor import conductor_device_id_from_user_sub
from .locales import (
    async_create_confirm_locale_issue,
    async_delete_confirm_locale_issue,
    configured_locale,
    suggested_locale,
)
from .oauth import MazdaOAuth2Implementation
from .pymazda.client import Client as MazdaAPI
from .pymazda.connection import mask_email, tail
from .pymazda.exceptions import (
    MazdaConnectionException,
    MazdaInvalidInputException,
    MazdaRateLimitException,
    MazdaTermsNotAcceptedException,
)

_LOGGER = logging.getLogger(__name__)

# Entry titles this integration set itself: "Mazda (email)" since v2, the bare
# email in v1. A masked address contains "•" and does not match.
_EMAIL_TITLE = re.compile(
    r"Mazda \((?P<v2>[^\s()@•]+@[^\s()@•]+)\)|(?P<v1>[^\s()@•]+@[^\s()@•]+)"
)


@dataclass
class MazdaEntryData:
    """Runtime data stored on the config entry."""

    client: MazdaAPI
    coordinator: DataUpdateCoordinator
    health_coordinator: DataUpdateCoordinator
    image_coordinator: DataUpdateCoordinator
    fcm_listener: MazdaFcmListener | None
    region: str
    vehicles: list[dict] = field(default_factory=list)
    # False when any vehicle lacks the healthReports service: the health
    # coordinator then never polls, so no health entities are created.
    health_report_available: bool = True


type MazdaConfigEntry = ConfigEntry[MazdaEntryData]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.DEVICE_TRACKER,
    Platform.IMAGE,
    Platform.LOCK,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

# Vehicle images change about once a year, so they are fetched once per load. A failed
# or empty fetch is retried hourly, but only a few times, so a lasting outage or API
# change does not turn into endless polling.
IMAGE_RETRY_INTERVAL = timedelta(hours=1)
IMAGE_MAX_RETRIES = 6


def image_refresh_interval(
    images: list[list[dict]], retries: int
) -> timedelta | None:
    """Return when to fetch vehicle images again, or None to stop until reload.

    Any vehicle with an empty list counts as incomplete - that is also what a changed
    response shape would look like.
    """
    if all(images):
        return None
    if retries >= IMAGE_MAX_RETRIES:
        _LOGGER.warning(
            "Vehicle images still unavailable after %s retries; "
            "not retrying until the integration is reloaded",
            retries,
        )
        return None
    return IMAGE_RETRY_INTERVAL


# Vehicle dict key: Connected Services stopped serving this vehicle mid-session
# (lapsed subscription). It keeps its slot, since entities find their vehicle by
# position in coordinator.data, but is no longer polled; entities are unavailable.
# Nothing checks whether it comes back: an owner who renews reloads the entry,
# and one who subscribes only some vehicles is not asked about the others.
VEHICLE_INACTIVE = "connectedServicesInactive"

# Repairs issue raised only when no vehicle on the account is active, i.e. the
# integration has nothing to show. One inactive vehicle beside an active one is
# logged once instead.
ISSUE_NO_ACTIVE_VEHICLE = "no_active_vehicle"


def no_active_vehicle_issue_id(entry_id: str) -> str:
    """Return the issue id of an entry's no-active-vehicle repair."""
    return f"{ISSUE_NO_ACTIVE_VEHICLE}_{entry_id}"


async def with_timeout(task, timeout_seconds=30):
    """Run an async task with a timeout."""
    async with asyncio.timeout(timeout_seconds):
        return await task


def _bg_image_label(name: str | None) -> str:
    """Turn a server filename like "MAZDA3 HB=01.jpg" into "Mazda3 HB 01"."""
    label = re.sub(r"\.(jpe?g|png|webp)$", "", name or "", flags=re.IGNORECASE)
    label = re.sub(r"\bMAZDA", "Mazda", label.replace("=", " "))
    return " ".join(label.split())


def bg_image_options(images: list[dict] | None) -> dict[str, str]:
    """Map vehicle image option labels to URLs, preserving server order."""
    options: dict[str, str] = {}
    for n, image in enumerate(images or [], start=1):
        base = label = _bg_image_label(image.get("name")) or f"Image {n}"
        suffix = 2
        while label in options:
            label = f"{base} ({suffix})"
            suffix += 1
        options[label] = image["url"]
    return options


_NOTIFY_EXCLUDE = {"resultCode", "visitNo", "settingSaveFlag"}


async def _check_service_permissions(
    client: MazdaAPI, vehicles: list
) -> tuple[bool, bool]:
    """Return (status_alert_available, health_report_available) across all vehicles.

    Logs a warning per missing permission. WARNING lines end up in pasted bug
    reports, so they show only the VIN's tail; the full service list is debug.
    """
    status_alert_available = True
    health_report_available = True
    for vehicle in vehicles:
        vin_tail = tail(vehicle["vin"])
        try:
            available = await client.get_available_service(vehicle["id"])
        except Exception as ex:  # noqa: BLE001
            _LOGGER.warning(
                "getAvailableService for vehicle %s failed: %s", vin_tail, ex
            )
            continue
        _LOGGER.debug("Available services for vehicle %s: %s", vin_tail, available)
        if available.get("vehicleStatusAlert") != 1:
            status_alert_available = False
            _LOGGER.warning(
                "Mazda account lacks vehicle status-alert permission "
                "for vehicle %s — push notifications and remote commands may "
                "not work as expected.",
                vin_tail,
            )
        if available.get("healthReports") != 1:
            health_report_available = False
            _LOGGER.warning(
                "Mazda account lacks Health Report permission "
                "for vehicle %s — health report entities will not be created.",
                vin_tail,
            )
        if available.get("remoteControl") != 1:
            _LOGGER.warning(
                "Mazda account lacks remote control permission "
                "for vehicle %s — remote commands may not work "
                "as expected.",
                vin_tail,
            )
    return status_alert_available, health_report_available


# getSubscriptionStatus `status`, as the app (10.1.0) reads it: 2 is
# isUnsubscribed(); 3 hides the service from the menu (not offered for the car).
_SUBSCRIPTION_STATUS_LABELS = {1: "subscribed", 2: "unsubscribed", 3: "not offered"}


async def _log_subscription_status(client: MazdaAPI) -> None:
    """Log the account's subscriptions at debug level; never raises.

    Diagnostic only: nothing reads the result. Collects what Mazda returns for
    an active and a lapsed Connected Services subscription before any handling
    is built on it. Runs only when debug logging is on, so it costs no request
    otherwise.
    """
    try:
        response = await with_timeout(client.get_subscription_status())
    except Exception as ex:  # noqa: BLE001
        _LOGGER.debug("getSubscriptionStatus failed: %s", ex)
        return
    vehicles = response.get("cvSubscriptions")
    if not isinstance(vehicles, list):
        _LOGGER.debug(
            "getSubscriptionStatus: no cvSubscriptions list; keys=%s",
            sorted(response),
        )
        return
    for vehicle in vehicles:
        # One line per vehicle, services grouped by status (and plan/expiry);
        # the connection's payload log above it holds every field.
        groups: dict[str, list[str]] = {}
        for sub in vehicle.get("subscriptions") or []:
            status = sub.get("status")
            label = _SUBSCRIPTION_STATUS_LABELS.get(status, f"status {status}")
            if sub.get("expireTime") or sub.get("planName"):
                label += f" ({sub.get('planName')}, expireTime {sub.get('expireTime')})"
            groups.setdefault(label, []).append(str(sub.get("name") or sub.get("id")))
        _LOGGER.debug(
            "Subscriptions for vehicle %s: %s",
            tail(vehicle.get("vin")),
            "; ".join(f"{label}: {', '.join(names)}" for label, names in groups.items())
            or "none",
        )


async def _vehicle_lapsed(client: MazdaAPI, vin: str) -> bool:
    """Return True if Connected Services confirms it no longer serves ``vin``.

    Asked after a 400C04, which is a general input error: only a vehicle Mazda
    reports as not enrolled or not subscribed counts as lapsed. A failed check is
    no confirmation.
    """
    try:
        activity = await with_timeout(client.get_connected_services_activity())
    except Exception as ex:  # noqa: BLE001
        _LOGGER.debug("Connected Services check failed: %s", ex)
        return False
    return activity.get(vin) is False


async def _async_poll_vehicles(client: MazdaAPI, vehicles: list[dict]) -> list[dict]:
    """Fetch the status of each active vehicle; return the ones entities can show.

    Requests run one at a time: Mazda can refuse simultaneous requests for one
    account. A vehicle refused with 400C04 that Connected Services no longer
    serves is marked inactive and the others keep updating; any other error
    fails the update as before.

    Only vehicles with a status are returned. One that lapsed before its first
    status never gets one and stays out. One that lapsed later keeps its slot and
    last status, because entities find their vehicle by position, so the list is
    the same from the first successful update until the entry reloads.
    """
    for vehicle in vehicles:
        if vehicle.get(VEHICLE_INACTIVE):
            continue
        try:
            vehicle["status"] = await with_timeout(
                client.get_vehicle_status(vehicle["id"])
            )
            # If vehicle is electric, get additional EV-specific status info
            if vehicle["isElectric"]:
                vehicle["evStatus"] = await with_timeout(
                    client.get_ev_vehicle_status(vehicle["id"])
                )
                vehicle["hvacSetting"] = await with_timeout(
                    client.get_hvac_setting(vehicle["id"])
                )
        except MazdaInvalidInputException:
            if not await _vehicle_lapsed(client, vehicle["vin"]):
                raise
            vehicle[VEHICLE_INACTIVE] = True
            _LOGGER.warning(
                "Connected Services is no longer active for vehicle %s, so Mazda "
                "refuses its status; its entities are unavailable. If it is "
                "renewed, reload the integration.",
                tail(vehicle["vin"]),
            )
    return [vehicle for vehicle in vehicles if "status" in vehicle]


def _log_unenrolled_vehicles(unenrolled: list, vehicles: list[dict]) -> None:
    """Log once per load each vehicle skipped as not enrolled.

    A warning only when no vehicle is active, alongside the repair. Beside an
    active vehicle it is info: subscribing only some vehicles is a choice.
    """
    level = (
        logging.INFO
        if any(not v.get(VEHICLE_INACTIVE) for v in vehicles)
        else logging.WARNING
    )
    for vin in unenrolled:
        _LOGGER.log(
            level,
            "Vehicle %s is on the Mazda account but not enrolled in Connected "
            "Services, so it is skipped. If it is renewed, reload the "
            "integration.",
            tail(vin),
        )


def _update_no_active_vehicle_issue(
    hass: HomeAssistant, entry: ConfigEntry, vehicles: list[dict], unenrolled: list
) -> None:
    """Raise the repair when the account lists vehicles but none is active.

    ``vehicles`` is every enrolled vehicle, polled or not. Clears the repair as
    soon as one vehicle is active. An account with no vehicles at all is a
    different problem and gets no repair.
    """
    issue_id = no_active_vehicle_issue_id(entry.entry_id)
    if (vehicles or unenrolled) and all(v.get(VEHICLE_INACTIVE) for v in vehicles):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            # Setup raises it again while the condition holds.
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_NO_ACTIVE_VEHICLE,
            translation_placeholders={"title": entry.title},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def _enable_all_notify_settings(client: MazdaAPI, vehicles: list) -> None:
    """Ensure all notification toggles are enabled for each vehicle.

    Reads the current server state and skips the write if everything is already 1.
    """
    for vehicle in vehicles:
        try:
            notify_raw = await client.get_notify_setting(vehicle["id"])
            settings = {
                key.lower(): val
                for key, val in notify_raw.items()
                if key not in _NOTIFY_EXCLUDE and val is not None
            }
            if all(v == 1 for v in settings.values()):
                _LOGGER.debug(
                    "Notification settings already fully enabled for %s — skipping update",
                    tail(vehicle["vin"]),
                )
                continue
            await client.set_notify_setting(vehicle["id"], {k: 1 for k in settings} | {"settingsaveflag": 0})
            _LOGGER.debug("Notification settings enabled for %s", tail(vehicle["vin"]))
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "Could not configure notification settings for %s",
                tail(vehicle.get("vin")),
            )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Mazda Connected Services domain."""

    async def async_handle_service_call(service_call: ServiceCall) -> None:
        """Handle a service call."""
        dev_reg = dr.async_get(hass)
        device_id = service_call.data["device_id"]
        device_entry = dev_reg.async_get(device_id)
        if TYPE_CHECKING:
            # For mypy: it has already been checked in validate_mazda_device_id
            assert device_entry

        mazda_identifiers = (
            identifier
            for identifier in device_entry.identifiers
            if identifier[0] == DOMAIN
        )
        vin_identifier = next(mazda_identifiers)
        vin = vin_identifier[1]

        vehicle_id = 0
        api_client = None
        for loaded_entry in hass.config_entries.async_loaded_entries(DOMAIN):
            entry_data: MazdaEntryData = loaded_entry.runtime_data
            for vehicle in entry_data.vehicles:
                if vehicle["vin"] == vin:
                    vehicle_id = vehicle["id"]
                    api_client = entry_data.client
                    break

        if vehicle_id == 0 or api_client is None:
            raise HomeAssistantError("Vehicle ID not found")

        api_method = getattr(api_client, service_call.service)
        try:
            latitude = service_call.data["latitude"]
            longitude = service_call.data["longitude"]
            poi_name = service_call.data["poi_name"]
            await api_method(vehicle_id, latitude, longitude, poi_name)
        except Exception as ex:
            raise HomeAssistantError(ex) from ex

    def validate_mazda_device_id(device_id):
        """Check that a device ID exists in the registry and has at least one 'mazda' identifier."""
        dev_reg = dr.async_get(hass)

        if (device_entry := dev_reg.async_get(device_id)) is None:
            raise vol.Invalid("Invalid device ID")

        mazda_identifiers = [
            identifier
            for identifier in device_entry.identifiers
            if identifier[0] == DOMAIN
        ]
        if not mazda_identifiers:
            raise vol.Invalid("Device ID is not a Mazda vehicle")

        return device_id

    hass.services.async_register(
        DOMAIN,
        "send_poi",
        async_handle_service_call,
        schema=vol.Schema(
            {
                vol.Required("device_id"): vol.All(cv.string, validate_mazda_device_id),
                vol.Required("latitude"): cv.latitude,
                vol.Required("longitude"): cv.longitude,
                vol.Required("poi_name"): cv.string,
            }
        ),
    )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: MazdaConfigEntry) -> bool:
    """Set up Mazda Connected Services from a config entry."""
    region = entry.data[CONF_REGION]
    try:
        locale = configured_locale(region, entry.data)
    except (KeyError, ValueError) as err:
        # Only an edited entry, or a later release dropping a pair from the app's
        # table, gets here: the flows and the migration store valid pairs.
        # Reconfigure stores a valid pair in every region.
        msg = (
            f"Stored country {entry.data.get(CONF_COUNTRY)!r} and language "
            f"{entry.data.get(CONF_LANGUAGE)!r} are not offered in region {region}; "
            "choose them again under Reconfigure"
        )
        raise ConfigEntryError(msg) from err

    # Build the implementation from *this* entry's region rather than reading it
    # back out of the OAuth registry: ``impl.domain`` is always DOMAIN, so the
    # registry holds a single slot for the whole integration.
    implementation = MazdaOAuth2Implementation(hass, region, locale)
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        implementation,
    )

    # Check if this is an old entry that needs reauth (v1 with email/password)
    # Chore:remove v1 upgrade logic in 2027 or later.
    if not entry.data.get("token"):
        msg = "Authentication method has changed. Please reauthenticate."
        raise ConfigEntryAuthFailed(msg)

    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)

    try:
        await session.async_ensure_token_valid()
    except ConfigEntryAuthFailed:
        raise
    except (aiohttp.ClientConnectionError, TimeoutError) as err:
        raise ConfigEntryNotReady(
            f"Transient connection error during token validation, will retry: {err}"
        ) from err
    except Exception as err:
        raise ConfigEntryNotReady(
            f"Unexpected error during token validation: {err}"
        ) from err

    # Extract JWT sub claim for device identity (used to derive device-id header)
    user_sub = ""
    try:
        token_data = jwt.decode(
            session.token["access_token"], options={"verify_signature": False}
        )
        user_sub = token_data.get("sub", "")
        _LOGGER.debug(
            "Access token claims: sub=%s, scp=%s, tfp=%s, exp=%s, azp=%s",
            tail(token_data.get("sub")),
            token_data.get("scp"),
            token_data.get("tfp"),
            token_data.get("exp"),
            token_data.get("azp"),
        )
    except (jwt.DecodeError, KeyError):
        _LOGGER.warning("Could not decode sub claim from access token")

    if not user_sub:
        _LOGGER.error("No 'sub' claim in access token — cannot identify user")

    _LOGGER.debug(
        "Using sub=%s as device identity for region=%s, locale=%s",
        tail(user_sub),
        region,
        locale.locale,
    )

    auth = MazdaAuth(session)
    websession = aiohttp_client.async_get_clientsession(hass)
    mazda_client = MazdaAPI(
        user_sub,
        region,
        access_token_provider=auth.async_get_access_token,
        websession=websession,
        use_cached_vehicle_list=True,
        locale=locale.locale,
        iso_locale=locale.ui_locale,
    )

    async def async_update_data():
        """Fetch data from Mazda API."""
        try:
            vehicles = await with_timeout(mazda_client.get_vehicles())
            for vehicle in vehicles:
                vehicle["region"] = region
                vehicle["enableDevSensors"] = entry.options.get(
                    CONF_ENABLE_DEV_SENSORS, False
                )

            polled = await _async_poll_vehicles(mazda_client, vehicles)
            _update_no_active_vehicle_issue(
                hass, entry, vehicles, mazda_client.unenrolled_vins
            )

            entry.runtime_data.vehicles = polled

            return polled
        except MazdaTermsNotAcceptedException as ex:
            raise UpdateFailed(
                "Please accept the terms of service in the MyMazda app and try again"
            ) from ex
        except TimeoutError as ex:
            raise UpdateFailed(
                "Mazda API request timed out. The server may be temporarily unavailable."
            ) from ex
        except MazdaRateLimitException as ex:
            _LOGGER.warning("Mazda API rate limited (429); will retry next cycle")
            raise UpdateFailed(str(ex)) from ex
        except MazdaConnectionException as ex:
            # connection.py translates aiohttp errors and per-request timeouts.
            _LOGGER.warning("Mazda API unreachable (will retry): %s", ex)
            raise UpdateFailed(str(ex)) from ex
        except ConfigEntryAuthFailed:
            raise  # Let HA's coordinator trigger reauthentication
        except Exception as ex:
            _LOGGER.exception(
                "Unknown error occurred during Mazda update request: %s", ex
            )
            raise UpdateFailed(ex) from ex

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=async_update_data,
        # start with 3 min interval until we verify permissions and FCM availability
        update_interval=timedelta(minutes=3),
    )

    async def async_update_health_data():
        """Fetch health report data for each vehicle. Returns a list aligned with coordinator.data."""
        vehicles = coordinator.data or []
        result = []
        for vehicle in vehicles:
            if vehicle.get(VEHICLE_INACTIVE):
                result.append(None)
                continue
            try:
                health = await with_timeout(
                    mazda_client.get_health_report(vehicle["id"])
                )
                _LOGGER.debug("getHealthReport: %s", health)
                result.append(health)
            except Exception as ex:  # noqa: BLE001
                _LOGGER.warning("getHealthReport failed: %s", ex)
                result.append(None)
        return result

    health_coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=f"{DOMAIN}_health",
        update_method=async_update_health_data,
        update_interval=None, # set to 24h later if health report permission
    )

    image_retries = 0

    async def async_update_image_data():
        """Fetch vehicle background images for each vehicle. Returns a list aligned with coordinator.data."""
        nonlocal image_retries
        vehicles = coordinator.data or []
        result = []
        for vehicle in vehicles:
            try:
                images = await with_timeout(
                    mazda_client.get_home_bg_images(vehicle.get("modelCode4"))
                )
                _LOGGER.debug("getHomeBgImages: %s", images)
                result.append(images)
            except Exception as ex:  # noqa: BLE001
                _LOGGER.warning("getHomeBgImages failed: %s", ex)
                result.append([])

        # The coordinator reads update_interval when scheduling the next refresh
        interval = image_refresh_interval(result, image_retries)
        if interval:
            image_retries += 1
        image_coordinator.update_interval = interval
        return result

    image_coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=f"{DOMAIN}_image",
        update_method=async_update_image_data,
        update_interval=None,  # fetched once at load; see IMAGE_RETRY_INTERVAL
    )

    # Start FCM listener — coordinator must exist first so it can be passed in.
    # Must complete before attach so we have a token to register with Mazda's backend.
    conductor_customer_id  = entry.data.get("conductor_customer_id", "")
    conductor_usher_id     = entry.data.get("conductor_usher_id", "")
    conductor_internal_id  = entry.data.get("conductor_internal_id", "")

    if not conductor_customer_id or not conductor_usher_id:
        try:
            user_info = await mazda_client.get_user_info()
            updates: dict = {}
            if not conductor_customer_id:
                cust_id = user_info.get("custId", "")
                if cust_id:
                    conductor_customer_id = cust_id
                    updates["conductor_customer_id"] = cust_id
            if not conductor_usher_id:
                usher_id = user_info.get("usherId", "")
                if usher_id:
                    conductor_usher_id = usher_id
                    updates["conductor_usher_id"] = usher_id
            if updates:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, **updates}
                )
                _LOGGER.debug("Conductor IDs stored: %s", list(updates.keys()))
        except Exception as ex:  # noqa: BLE001
            _LOGGER.warning("getUserInfo failed (Conductor IDs unavailable): %s", ex)

    # non-MNAO regions use partner2Id (internalUserId) instead of primaryId for userId
    if region != "MNAO" and not conductor_internal_id:
        try:
            cv_ids = await mazda_client.get_cv_user_ids()
            internal_user_id = str(
                cv_ids.get("data", {}).get("customerInfo", {}).get("internalUserId", "")
            )
            if internal_user_id:
                conductor_internal_id = internal_user_id
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "conductor_internal_id": internal_user_id}
                )
                _LOGGER.debug("Conductor internal ID stored")
            else:
                _LOGGER.warning("getCvUserIds returned no internalUserId — partner2Id will be omitted")
        except Exception as ex:  # noqa: BLE001
            _LOGGER.warning("getCvUserIds failed (partner2Id unavailable): %s", ex)

    # Derive Conductor deviceId from the JWT sub claim — same seed as the Mazda API
    # device-id header — so both systems see a consistent device identity.
    conductor_device_id = conductor_device_id_from_user_sub(user_sub) if user_sub else ""

    # Gate IDs to the region where each is applicable (APK: SDMBaseActivity)
    effective_customer_id = conductor_customer_id if region == "MNAO" else ""
    effective_internal_id = conductor_internal_id if region != "MNAO" else ""

    # New entries store this as on; one without it predates push and stays off.
    enable_push = entry.options.get(CONF_ENABLE_PUSH, False)
    fcm_listener = MazdaFcmListener(
        hass,
        entry,
        coordinator,
        region=region,
        conductor_customer_id=effective_customer_id,
        conductor_usher_id=conductor_usher_id,
        conductor_internal_id=effective_internal_id,
        conductor_device_id=conductor_device_id,
    )
    # A failed setup (SETUP_RETRY) skips async_unload_entry but still runs the
    # on_unload callbacks, so stop the listener here or every retry leaks a live
    # MCS connection on the same android_id.
    entry.async_on_unload(fcm_listener.async_stop)

    # Set runtime_data before starting FCM so any push arriving during setup
    # (e.g. action_code "010") can safely access entry.runtime_data.health_coordinator.
    entry.runtime_data = MazdaEntryData(
        client=mazda_client,
        coordinator=coordinator,
        health_coordinator=health_coordinator,
        image_coordinator=image_coordinator,
        fcm_listener=fcm_listener,
        region=region,
    )

    if enable_push:
        fcm_token = await fcm_listener.async_start()
        if fcm_token:
            _LOGGER.debug("FCM listener ready, token will be passed to attach")
        else:
            _LOGGER.debug("FCM unavailable — attach will use fallback device ID")
    else:
        fcm_token = None
        _LOGGER.debug("Push notifications disabled — FCM registration skipped")

    coordinator.push_enabled = bool(fcm_token)

    # Register device session with Mazda backend (required before any remoteServices calls)
    _LOGGER.debug(
        "attach: using fcm_token prefix=%s...",
        fcm_token[:20] if fcm_token else None,
    )
    try:
        attach_result = await mazda_client.attach(fcm_token=fcm_token)
        _LOGGER.debug(
            "attach resultCode: %s", (attach_result or {}).get("resultCode")
        )
    except Exception as ex:
        _LOGGER.warning("Mazda attach failed; vehicle status will be unavailable: %s", ex)

    # Before the first refresh: if a lapsed subscription makes that refresh
    # fail, setup stops there, and this is the case worth logging.
    if _LOGGER.isEnabledFor(logging.DEBUG):
        await _log_subscription_status(mazda_client)

    # Fetch initial data so we have data when entities subscribe
    await coordinator.async_config_entry_first_refresh()

    _log_unenrolled_vehicles(mazda_client.unenrolled_vins, coordinator.data or [])

    # Verify the account has vehicle status-alert permission for each vehicle.
    # Missing permission keeps the coordinator at the degraded 3-min poll interval;
    # otherwise the FCM listener is allowed to promote it to 6 min once MCS is connected.
    status_alert_available, health_report_available = await _check_service_permissions(
        mazda_client, coordinator.data or []
    )

    if status_alert_available and coordinator.push_enabled:
        fcm_listener.enable_push_based_interval()

    # Enable all notification toggles on startup; skip the API write if already all-on.
    # Requires both push being enabled and a successfully registered FCM token.
    if coordinator.push_enabled:
        entry.async_create_background_task(
            hass,
            _enable_all_notify_settings(mazda_client, coordinator.data or []),
            "mazda_cs_notify_settings_init",
        )

    entry.runtime_data.health_report_available = health_report_available
    if health_report_available:
        health_coordinator.update_interval = timedelta(hours=24)
        entry.async_create_background_task(
            hass, health_coordinator.async_refresh(), "mazda_cs_health_initial_refresh"
        )

    # Disabled: no image entities and no requests to the Kintaro host at all.
    if entry.options.get(CONF_ENABLE_VEHICLE_IMAGES, False):
        entry.async_create_background_task(
            hass, image_coordinator.async_refresh(), "mazda_cs_image_initial_refresh"
        )

    # Setup components
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries to new format."""
    if entry.version == 1:
        # Preserve region; clear old email/password credentials.
        # async_setup_entry will raise ConfigEntryAuthFailed (no "token" key),
        # triggering reauth so the user completes OAuth2.
        new_data = {CONF_REGION: entry.data[CONF_REGION]}
        hass.config_entries.async_update_entry(
            entry, data=new_data, minor_version=1, version=2
        )

    # Deliberately fresh `if`s so an older entry, including one coming from v1
    # above, continues on to the current minor version in a single pass. There is
    # no step for minor_version 2: it only stored the push option as off, which is
    # already how a missing option is read.
    if entry.version == 2 and entry.minor_version < 3:
        # minor_version 3: window sensors removed. Their raw fields (Pw.PwPos*,
        # Door.SrSlideSignal, Door.SrTiltSignal) have never been observed as
        # anything but 0; non-zero values are now logged as warnings instead.
        hass.config_entries.async_update_entry(
            entry,
            options={
                key: value
                for key, value in entry.options.items()
                if key != "enable_windows"
            },
            minor_version=3,
        )

    if entry.version == 2 and entry.minor_version < 4:
        # minor_version 4: the per-vehicle "Development sensors" switch was replaced
        # by the options flow. The enable_dev_sensors option itself is kept; only the
        # orphaned switch entities are removed from the registry.
        ent_reg = er.async_get(hass)
        for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            if reg_entry.domain == "switch" and reg_entry.unique_id.endswith(
                "_enable_dev_sensors"
            ):
                ent_reg.async_remove(reg_entry.entity_id)
        hass.config_entries.async_update_entry(entry, minor_version=4)

    if entry.version == 2 and entry.minor_version < 5:
        # minor_version 5: mask the account email in the entry title, which HA
        # core repeats in its log messages. Titles the user changed are kept.
        title = entry.title
        if (match := _EMAIL_TITLE.fullmatch(title)) and (
            masked := mask_email(match["v2"] or match["v1"])
        ):
            title = f"Mazda ({masked})"
        hass.config_entries.async_update_entry(entry, title=title, minor_version=5)

    if entry.version == 2 and entry.minor_version < 6:
        # minor_version 6: store the MyMazda country and language, which every
        # request now sends. Entries made before the choice existed get the
        # suggestion from hass.config. In Europe, where the suggested country may
        # not be where the vehicle is registered, a repair asks the user to confirm
        # it. Canada's single country cannot be wrong, and its language only
        # changes Mazda's text, so it keeps the suggestion without asking. A v1
        # entry is asked by its reauth instead.
        # Chore:remove confirm-locale repair in June 2027 or later:
        # only the issue call below goes (see repairs.py); storing the suggestion
        # stays.
        data = dict(entry.data)
        if not data.get(CONF_COUNTRY):
            region = data[CONF_REGION]
            locale = suggested_locale(hass, region)
            data[CONF_COUNTRY] = locale.country
            data[CONF_LANGUAGE] = locale.language
            if region == "MME" and data.get("token"):
                async_create_confirm_locale_issue(hass, entry, locale)
        hass.config_entries.async_update_entry(entry, data=data, minor_version=6)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: MazdaConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        entry_data: MazdaEntryData = entry.runtime_data
        # Setup raises it again if the condition still holds.
        ir.async_delete_issue(hass, DOMAIN, no_active_vehicle_issue_id(entry.entry_id))

        # Detach the Mazda API session when unloading while HA is running (covers
        # both reload and explicit removal).  Skip on HA shutdown/restart so we
        # don't race the event loop teardown for a no-op cleanup call.
        if not hass.is_stopping:
            try:
                await entry_data.client.detach()
            except Exception:
                pass

        # The FCM listener is stopped by the entry.async_on_unload callback
        # registered in async_setup_entry (runs after this returns True).

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Called only when the config entry is permanently deleted by the user.

    async_unload_entry runs first (MCS connection closed, session detached).
    entry.runtime_data has already been cleaned up by that point, so
    we read cleanup state directly from entry.data.

    Invalidates the FCM token at Firebase so that Mazda's backend receives
    INVALID_REGISTRATION on its next push delivery attempt and removes the
    stale Conductor entry.  FIS-path credentials delete the Firebase
    Installation; credentials from the plain GCM register3 fallback (no fid)
    send a GCM unregister instead.  Both are best-effort.  Skipped if the
    entry has no FCM credentials (push never enabled or never set up).

    Also resolves the entry's confirm-locale repair, if still open
    (Chore:remove confirm-locale repair in June 2027 or later).
    """
    from .pymazda.push._register import (  # noqa: PLC0415
        fis_delete_installation,
        gcm_unregister,
    )

    async_delete_confirm_locale_issue(hass, entry.entry_id)
    ir.async_delete_issue(hass, DOMAIN, no_active_vehicle_issue_id(entry.entry_id))

    creds = entry.data.get(CONF_FCM_CREDENTIALS) or {}
    fid = creds.get("fid")
    refresh_token = creds.get("refresh_token")
    android_id = creds.get("android_id")
    security_token = creds.get("security_token")
    token = creds.get("token")
    if fid and refresh_token:
        async with aiohttp.ClientSession() as session:
            await fis_delete_installation(session, fid=fid, refresh_token=refresh_token)
    elif android_id and security_token and token:
        async with aiohttp.ClientSession() as session:
            await gcm_unregister(
                session,
                android_id=android_id,
                security_token=security_token,
                fcm_token=token,
            )


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MazdaConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a vehicle's device unless it is loaded this session.

    A vehicle that is no longer enrolled (lapsed subscription) is left out at
    setup, so its device and entities stay behind with nothing providing them.
    If the vehicle is renewed, the next load creates the device again.
    """
    vins = {value for domain, value in device_entry.identifiers if domain == DOMAIN}
    entry_data = getattr(entry, "runtime_data", None)
    if entry_data is None:
        return True
    loaded = {vehicle["vin"] for vehicle in entry_data.coordinator.data or []}
    return not vins & loaded


class MazdaEntity(CoordinatorEntity):
    """Defines a base Mazda entity."""

    _attr_has_entity_name = True

    def __init__(self, client, coordinator, index):
        """Initialize the Mazda entity."""
        super().__init__(coordinator)
        self.client = client
        self.index = index
        self.vin = self.data["vin"]
        self.vehicle_id = self.data["id"]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.vin)},
            manufacturer="Mazda",
            model=f"{self.data['modelYear']} {self.data['carlineName']}",
            name=self.vehicle_name,
        )

    @property
    def data(self):
        """Shortcut to access coordinator data for the entity."""
        return self.coordinator.data[self.index]

    @property
    def available(self) -> bool:
        """Unavailable once Connected Services stopped serving the vehicle."""
        return super().available and not self.data.get(VEHICLE_INACTIVE)

    @property
    def vehicle_name(self):
        """Return the vehicle name, to be used as a prefix for names of other entities."""
        if "nickname" in self.data and len(self.data["nickname"]) > 0:
            return self.data["nickname"]
        return f"{self.data['modelYear']} {self.data['carlineName']}"
