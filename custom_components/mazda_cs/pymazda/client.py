import base64  # noqa: D100
import datetime
import json
import logging

from .connection import REGION_CONFIG, tail
from .controller import Controller
from .exceptions import MazdaConfigException

_LOGGER = logging.getLogger(__name__)

# vehicleFlags.vinRegistStatus of an enrolled vehicle (app: isEnrolled(); 1 and 2
# are isCVNotEnrolled()). A lapsed Connected Services trial drops it to 1.
_ENROLLED = 3
# getSubscriptionStatus service id of vehicleStatus; status 1 = subscribed.
_VEHICLE_STATUS_SERVICE_ID = 15
_SUBSCRIBED = 1


def _parse_occurrence_date(value):
    """Parse a Mazda OccurrenceDate ("YYYYMMDDHHMMSS") as UTC, or None if absent/malformed."""
    try:
        return datetime.datetime.strptime(value, "%Y%m%d%H%M%S").replace(
            tzinfo=datetime.UTC
        )
    except (TypeError, ValueError):
        return None


def _frame_position(frame, *, signed):
    """Return (latitude, longitude, acquired_at) from a status frame's PositionInfo.

    For the same western position, remoteInfos sent a positive longitude and
    alertInfos a negative one, both with LongitudeFlag 0. So remoteInfos needs its
    flags applied (LatitudeFlag 1 = south, LongitudeFlag 0 = west), while
    alertInfos (``signed``) is used as sent.

    None when the frame has no coordinates, or out-of-range ones: Mazda sends
    999.999999 for both when the car has no GPS fix. ``acquired_at`` is the
    parsed AcquisitionDatetime (UTC), or None if absent or malformed.
    """
    info = frame.get("PositionInfo") or {}
    latitude = info.get("Latitude")
    longitude = info.get("Longitude")
    if latitude is None or longitude is None:
        return None
    if abs(latitude) > 90 or abs(longitude) > 180:
        _LOGGER.debug(
            "%s PositionInfo has no fix (coordinates out of range)",
            "alertInfos" if signed else "remoteInfos",
        )
        return None
    if not signed:
        latitude = latitude * (-1 if info.get("LatitudeFlag") == 1 else 1)
        longitude = longitude * (1 if info.get("LongitudeFlag") == 1 else -1)
    return latitude, longitude, _parse_occurrence_date(info.get("AcquisitionDatetime"))


# Sort key for an undated position: older than any real AcquisitionDatetime.
_EPOCH = datetime.datetime.min.replace(tzinfo=datetime.UTC)


def _newest_position(remote_info, alert_info):
    """Pick the position with the newer AcquisitionDatetime from the two frames.

    remoteInfos and alertInfos each carry a PositionInfo and are uploaded at
    different times, so either can hold the more recent fix. A dated position
    beats an undated one; on a tie remoteInfos wins (the historical source).
    """
    positions = (
        _frame_position(remote_info, signed=False),
        _frame_position(alert_info, signed=True),
    )
    candidates = [p for p in positions if p]
    if not candidates:
        return None, None, None
    # max() keeps the first of equal keys, so remoteInfos wins ties.
    return max(candidates, key=lambda p: (p[2] is not None, p[2] or _EPOCH))


# Fields with no confirmed usage: every observation to date returns 0, 0.0, or the
# key is absent.  Rather than surface them as entities nobody can interpret, we log
# whenever a vehicle reports anything else, so a usage gate can be correlated.
_UNDOCUMENTED_FIELDS = (
    ("alertInfos[0].Pw", "PwPosDrv"),
    ("alertInfos[0].Pw", "PwPosPsngr"),
    ("alertInfos[0].Pw", "PwPosRl"),
    ("alertInfos[0].Pw", "PwPosRr"),
    ("alertInfos[0].Door", "SrSlideSignal"),
    ("alertInfos[0].Door", "SrTiltSignal"),
    ("remoteInfos[0].DriveInformation", "Drv1AmntFuel"),
)

_UNDOCUMENTED_ISSUE_URL = (
    "https://github.com/fano0001/home-assistant-mazda/issues"
)


def _warn_undocumented_fields(vehicle_id, alert_info, remote_info):
    """Log any undocumented field reporting a value other than zero or None.

    Zero covers both the integer `0` of the Pw/Door flags and the float `0.0` of
    Drv1AmntFuel; anything else -- including a non-zero float -- warns.
    """
    groups = {
        "alertInfos[0].Pw": alert_info.get("Pw") or {},
        "alertInfos[0].Door": alert_info.get("Door") or {},
        "remoteInfos[0].DriveInformation": remote_info.get("DriveInformation") or {},
    }

    for group_path, key in _UNDOCUMENTED_FIELDS:
        value = groups[group_path].get(key)
        if value is None or value == 0:
            continue

        _LOGGER.warning(
            "Vehicle %s: undocumented field %s. %s reported %r (expected 0) at %s. "
            "This value has no known usage - please open an issue to report it, "
            "along with relevant vehicle information, at %s",
            tail(vehicle_id),
            group_path,
            key,
            value,
            alert_info.get("OccurrenceDate") or remote_info.get("OccurrenceDate"),
            _UNDOCUMENTED_ISSUE_URL,
        )


def _build_tpms_timestamp(tpms: dict):
    """Build a naive local datetime from TPMS display date/time fields, or None if unavailable."""
    try:
        return datetime.datetime(
            tpms["TPrsDispYear"],
            tpms["TPrsDispMonth"],
            tpms["TPrsDispDate"],
            tpms["TPrsDispHour"],
            tpms["TPrsDispMinute"],
        )
    except (KeyError, TypeError, ValueError):
        return None


def _maintenance_date(info):
    """Build the service due date, or None if it is unset or invalid.

    Same limits as the app (SDMVehicleRegularMntInfo.isMntSetDateInvalid).
    """
    try:
        due = datetime.date(info["MntSetYear"], info["MntSetMonth"], info["MntSetDate"])
    except (KeyError, TypeError, ValueError):
        return None
    return due if 2018 <= due.year <= 2272 else None


def _cabin_temperature(value):
    """Return the cabin temperature in °C, or None if the car has no reading.

    Same range as the app (SDMRemoteHvacInfo.getInCarTeDC): below -40 or above
    62.3 is not a temperature.
    """
    if value is None or not -40 <= value <= 62.3:
        return None
    return value


def _has_bonnet(vec_base_info, cv_service_info, region):
    """Return whether the car reports its hood (bonnet) state.

    Same rule as the app (SDMUserVehicleItem.supportBonnet): 1 is supported and
    2 is not. Without either, every car has one except manual cars in North
    America (MNAO, MCI).

    Not a reliable indicator, so it gates nothing: cars sending 2 still report
    DrStatHood correctly (issue #74). Kept for reference.
    """
    flag = vec_base_info.get("bonnetOpenFlg")
    if flag in (1, 2):
        return flag == 1
    manual = cv_service_info.get("transmissionType") == "1"
    return not (manual and region in ("MNAO", "MCI"))


class Client:  # noqa: D101
    def __init__(
        self,
        user_sub,
        region,
        access_token_provider,
        websession=None,
        use_cached_vehicle_list=False,
        locale=None,
        iso_locale=None,
    ):
        """``locale`` is the selected ``<language>-<COUNTRY>`` (API headers, attach
        ``country``); ``iso_locale`` the market's tag for it (attach ``locale``). Both
        default to the region's REGION_CONFIG locale."""
        if user_sub is None or len(user_sub) == 0:
            raise MazdaConfigException(
                "Invalid or missing user identity (JWT sub claim)"
            )

        self.controller = Controller(
            user_sub,
            region,
            access_token_provider,
            session_refresh_provider=self.attach,
            websession=websession,
            locale=locale,
        )
        self._region = region
        self._locale = locale or REGION_CONFIG[region]["locale"]
        self._iso_locale = iso_locale or self._locale
        self._use_cached_vehicle_list = use_cached_vehicle_list
        self._cached_vehicle_list = None
        # VINs the last getVecBaseInfos listed but get_vehicles skipped as not
        # enrolled (e.g. a lapsed subscription).
        self.unenrolled_vins: list[str] = []
        self._cached_state = {}
        self._session_id = None
        self._fcm_token: str | None = None  # stored so re-attach (600100 recovery) reuses it
        self._home_bg_image_selection: dict[int, str] = {}  # vehicle_id → option label
        self._flash_light_counts: dict[
            int, int
        ] = {}  # vehicle_id → CarFinderParameter (0/1/2)

    async def attach(self, fcm_token=None):  # noqa: D102
        """Register device session. Call once after authentication before other API calls.

        fcm_token: Firebase Cloud Messaging registration token. When provided it is
        stored on the client and forwarded as deviceToken. Subsequent calls (e.g. from
        the 600100 session-refresh path) reuse the stored token automatically.
        """
        if fcm_token:
            self._fcm_token = fcm_token
        # The app sends the selected market's isoLocale and the selected country.
        country = self._locale.split("-")[1]
        response = await self.controller.attach(
            self._iso_locale, country, fcm_token=self._fcm_token
        )
        if response and response.get("data"):
            session_id = response["data"].get("userinfo", {}).get("sessionId")
            if session_id:
                self._session_id = session_id
                self.controller.connection.device_session_id = session_id
        return response

    async def detach(self):  # noqa: D102
        """Deregister device session. Call on integration unload."""
        if self._session_id:
            await self.controller.detach(self._session_id)
            self._session_id = None
            self.controller.connection.device_session_id = None

    async def get_user_info(self):  # noqa: D102
        """Fetch account user info from getUserInfo/v4 and return the raw response."""
        return await self.controller.get_user_info()

    async def get_cv_user_ids(self):  # noqa: D102
        """Fetch CV user IDs from getCvUserIds/v4 and return the raw response."""
        return await self.controller.get_cv_user_ids()

    async def get_vehicles(self):  # noqa: D102
        if self._use_cached_vehicle_list and self._cached_vehicle_list is not None:
            return self._cached_vehicle_list

        vec_base_infos_response = await self.controller.get_vec_base_infos()

        vehicles = []
        unenrolled_vins = []
        for i, current_vec_base_info in enumerate(
            vec_base_infos_response.get("vecBaseInfos")
        ):
            current_vehicle_flags = vec_base_infos_response.get("vehicleFlags")[i]

            # Ignore vehicles which are not enrolled in Mazda Connected Services
            if current_vehicle_flags.get("vinRegistStatus") != _ENROLLED:
                unenrolled_vins.append(current_vec_base_info.get("vin"))
                continue

            other_veh_info = json.loads(
                current_vec_base_info.get("Vehicle").get("vehicleInformation")
            )

            nickname = await self.controller.get_nickname(
                current_vec_base_info.get("vin")
            )

            vehicle = {
                "vin": current_vec_base_info.get("vin"),
                "id": current_vec_base_info.get("Vehicle", {})
                .get("CvInformation", {})
                .get("internalVin"),
                "nickname": nickname,
                "carlineCode": other_veh_info.get("OtherInformation", {}).get(
                    "carlineCode"
                ),
                "carlineName": other_veh_info.get("OtherInformation", {}).get(
                    "carlineName"
                ),
                "modelYear": other_veh_info.get("OtherInformation", {}).get(
                    "modelYear"
                ),
                "modelCode": other_veh_info.get("OtherInformation", {}).get(
                    "modelCode"
                ),
                "modelCode4": other_veh_info.get("OtherInformation", {}).get(
                    "modelCode4"
                ),
                "modelName": other_veh_info.get("OtherInformation", {}).get(
                    "modelName"
                ),
                "automaticTransmission": other_veh_info.get("OtherInformation", {}).get(
                    "transmissionType"
                )
                == "A",
                "interiorColorCode": other_veh_info.get("OtherInformation", {}).get(
                    "interiorColorCode"
                ),
                "interiorColorName": other_veh_info.get("OtherInformation", {}).get(
                    "interiorColorName"
                ),
                "exteriorColorCode": other_veh_info.get("OtherInformation", {}).get(
                    "exteriorColorCode"
                ),
                "exteriorColorName": other_veh_info.get("OtherInformation", {}).get(
                    "exteriorColorName"
                ),
                "isPHEV": current_vec_base_info.get("phevFlg") == 1,
                "isElectric": current_vec_base_info.get("econnectType", 0) == 1,
                "hasFuel": other_veh_info.get("CVServiceInformation", {}).get("fuelType", "00") != "05",
                "hasRangeExtender": current_vec_base_info.get("rexFlg") == 1,
                "hasSCR": current_vec_base_info.get("scrFlg") == 1,
                "hasRemoteStart": current_vec_base_info.get("remoteEngineStartFlg") == 1,
                "hasBatteryHeater": current_vec_base_info.get("batteryHeaterFlg") == 1,
                "hasFlashLight": current_vec_base_info.get("flashLightFlg") == 1,
                "hasBonnet": _has_bonnet(
                    current_vec_base_info,
                    other_veh_info.get("CVServiceInformation", {}),
                    self._region,
                ),
                # 2 is a two-door, two-seat car (app: support2door2seat)
                "hasRearDoor": current_vec_base_info.get("rearDoorOpenFlg") != 2,
            }

            vehicles.append(vehicle)

        self.unenrolled_vins = unenrolled_vins
        if self._use_cached_vehicle_list:
            self._cached_vehicle_list = vehicles
        return vehicles

    async def get_connected_services_activity(self) -> dict[str, bool]:
        """Map each VIN on the account to whether Connected Services serves it.

        A vehicle is inactive when it is not enrolled, or when getSubscriptionStatus
        reports its vehicleStatus service as anything but subscribed: after a
        lapse, all services read 3, and enrollment may not drop at the same moment.
        A failed or missing subscription answer leaves enrollment to decide.
        """
        response = await self.controller.get_vec_base_infos()
        flags = response.get("vehicleFlags") or []
        activity = {
            info.get("vin"): i < len(flags)
            and flags[i].get("vinRegistStatus") == _ENROLLED
            for i, info in enumerate(response.get("vecBaseInfos") or [])
        }
        try:
            subscriptions = await self.controller.get_subscription_status()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.debug("getSubscriptionStatus failed: %s", ex)
            return activity
        for vehicle in subscriptions.get("cvSubscriptions") or []:
            vin = vehicle.get("vin")
            for sub in vehicle.get("subscriptions") or []:
                if (
                    sub.get("id") == _VEHICLE_STATUS_SERVICE_ID
                    and sub.get("status") != _SUBSCRIBED
                    and vin in activity
                ):
                    activity[vin] = False
        return activity

    async def get_vehicle_status(self, vehicle_id):  # noqa: D102
        vehicle_status_response = await self.controller.get_vehicle_status(vehicle_id)

        alert_info = (vehicle_status_response.get("alertInfos") or [{}])[0]
        remote_info = (vehicle_status_response.get("remoteInfos") or [{}])[0]

        _warn_undocumented_fields(vehicle_id, alert_info, remote_info)

        latitude, longitude, position_timestamp = _newest_position(
            remote_info, alert_info
        )

        vehicle_status = {
            "lastUpdatedTimestamp": max(
                (
                    ts
                    for ts in (
                        _parse_occurrence_date(remote_info.get("OccurrenceDate")),
                        _parse_occurrence_date(alert_info.get("OccurrenceDate")),
                    )
                    if ts is not None
                ),
                default=None,
            ),
            "latitude": latitude,
            "longitude": longitude,
            "positionTimestamp": position_timestamp,
            "fuelRemainingPercent": remote_info.get("ResidualFuel", {}).get(
                "FuelSegementDActl"
            ),
            "fuelDistanceRemainingKm": remote_info.get("ResidualFuel", {}).get(
                "RemDrvDistDActlKm"
            ),
            "odometerKm": remote_info.get("DriveInformation", {}).get("OdoDispValue"),
            "doors": {
                "driverDoorOpen": alert_info.get("Door", {}).get("DrStatDrv") == 1,
                "passengerDoorOpen": alert_info.get("Door", {}).get("DrStatPsngr") == 1,
                "rearLeftDoorOpen": alert_info.get("Door", {}).get("DrStatRl") == 1,
                "rearRightDoorOpen": alert_info.get("Door", {}).get("DrStatRr") == 1,
                "trunkOpen": alert_info.get("Door", {}).get("DrStatTrnkLg") == 1,
                "hoodOpen": alert_info.get("Door", {}).get("DrStatHood") == 1,
                "fuelLidOpen": alert_info.get("Door", {}).get("FuelLidOpenStatus") == 1,
                # Not yet integrated: doorOpenWarning
                "doorOpenWarning": alert_info.get("Door", {}).get("DrOpnWrn") == 1,
            },
            # LockLinkSw = physical lock linkage rod position switch per door.
            # Reads mechanical position, not commanded state — front/rear may differ
            # at rest due to door design differences (rear doors have child lock linkage).
            "doorLocks": {
                "driverDoorUnlocked": alert_info.get("Door", {}).get("LockLinkSwDrv")
                == 1,
                "passengerDoorUnlocked": alert_info.get("Door", {}).get(
                    "LockLinkSwPsngr"
                )
                == 1,
                "rearLeftDoorUnlocked": alert_info.get("Door", {}).get("LockLinkSwRl")
                == 1,
                "rearRightDoorUnlocked": alert_info.get("Door", {}).get("LockLinkSwRr")
                == 1,
                "allDoorsLockedSignal": alert_info.get("Door", {}).get("AllDrSwSignal") == 1,
            },
            # SeatBeltInformation — not yet integrated as sensors
            "seatBeltInformation": {
                "seatBeltWrnDRq": remote_info.get("SeatBeltInformation", {}).get("SeatBeltWrnDRq"),
                "firstRowBuckleDriver": remote_info.get("SeatBeltInformation", {}).get("FirstRowBuckleDriver"),
                "firstRowBucklePsngr": remote_info.get("SeatBeltInformation", {}).get("FirstRowBucklePsngr"),
                "ocsStatus": remote_info.get("SeatBeltInformation", {}).get("OCSStatus"),
                "seatBeltStatDActl": remote_info.get("SeatBeltInformation", {}).get("SeatBeltStatDActl"),
                "rlOcsStatDActl": remote_info.get("SeatBeltInformation", {}).get("RLOCSStatDActl"),
                "rcOcsStatDActl": remote_info.get("SeatBeltInformation", {}).get("RCOCSStatDActl"),
                "rrOcsStatDActl": remote_info.get("SeatBeltInformation", {}).get("RROCSStatDActl"),
            },
            "hazardLightsOn": alert_info.get("HazardLamp", {}).get("HazardSw") == 1,
            "tnsLight": {
                "tnsLamp": alert_info.get("TnsLight", {}).get("TnsLamp"),
                "lightCombiSWMode": alert_info.get("TnsLight", {}).get("LightCombiSWMode"),
                "lghtSwState": alert_info.get("TnsLight", {}).get("LghtSwState"),
            },
            "tirePressure": {
                "frontLeftTirePressurePsi": remote_info.get("TPMSInformation", {}).get(
                    "FLTPrsDispPsi"
                ),
                "frontRightTirePressurePsi": remote_info.get("TPMSInformation", {}).get(
                    "FRTPrsDispPsi"
                ),
                "rearLeftTirePressurePsi": remote_info.get("TPMSInformation", {}).get(
                    "RLTPrsDispPsi"
                ),
                "rearRightTirePressurePsi": remote_info.get("TPMSInformation", {}).get(
                    "RRTPrsDispPsi"
                ),
                "tirePressureTimestamp": _build_tpms_timestamp(
                    remote_info.get("TPMSInformation", {})
                ),
            },
            "tirePressureWarnings": {
                "tpmsStatus": remote_info.get("TPMSInformation", {}).get("TPMSStatus") == 1,
                "frontLeftTirePressureWarning": remote_info.get("TPMSInformation", {}).get("FLTyrePressWarn") == 1,
                "frontRightTirePressureWarning": remote_info.get("TPMSInformation", {}).get("FRTyrePressWarn") == 1,
                "rearLeftTirePressureWarning": remote_info.get("TPMSInformation", {}).get("RLTyrePressWarn") == 1,
                "rearRightTirePressureWarning": remote_info.get("TPMSInformation", {}).get("RRTyrePressWarn") == 1,
                "tpmsSystemFault": remote_info.get("TPMSInformation", {}).get("TPMSSystemFlt") == 1,
                "mntTyreAtFlg": remote_info.get("TPMSInformation", {}).get("MntTyreAtFlg") == 1,
            },
            "driveInformation": {
                "drive1DriveTimeSeconds": remote_info.get("DriveInformation", {}).get("Drv1DrvTm"),
                "drive1DistanceKm": remote_info.get("DriveInformation", {}).get("Drv1Distnc"),
                "drive1FuelEfficiencyKmL": remote_info.get("DriveInformation", {}).get("Drv1AvlFuelE"),
                "drive1FuelConsumptionL100km": remote_info.get("DriveInformation", {}).get("Drv1AvlFuelG"),
                "drive1FuelAmountL": remote_info.get("DriveInformation", {}).get("Drv1AmntFuel"),
            },
            "oilMaintenanceInfo": {
                "nextOilChangeDistanceKm": remote_info.get("OilMntInformation", {}).get("RemOilDistK"),
                "mntOilAtFlg": remote_info.get("OilMntInformation", {}).get("MntOilAtFlg"),
                "oilDeteriorateWarning": remote_info.get("OilMntInformation", {}).get("OilDeteriorateWarning") == 1,
                "oilDeteriorateLevel": remote_info.get("OilMntInformation", {}).get("DROilDeteriorateLevel"),
                "mntOilLvlAtFlg": remote_info.get("OilMntInformation", {}).get("MntOilLvlAtFlg"),  # not yet implemented
                "brakeOilLevelWarning": remote_info.get("OilMntInformation", {}).get("OilLevelSensWarnBRq") == 1,
                "oilLevelWarning": remote_info.get("OilMntInformation", {}).get("OilLevelWarning") == 1,
                "oilLevelStatus": remote_info.get("OilMntInformation", {}).get("OilLevelStatusMonitor"),
            },
            "scrMaintenanceInfo": {
                "scrMaintenanceWarning": remote_info.get("MntSCRInformation", {}).get("MntSCRAtFlg"),
                "ureaTankLevel": remote_info.get("MntSCRInformation", {}).get("UreaTankLevel"),
                "nextScrMaintenanceDistance": remote_info.get("MntSCRInformation", {}).get("RemainingMileage"),
            },
            "maintenanceInfo": {
                "nextMaintenanceDate": _maintenance_date(
                    remote_info.get("RegularMntInformation", {})
                ),
                "nextMaintenanceDistanceKm": remote_info.get("RegularMntInformation", {}).get("RemRegDistKm"),
            },
            "electricalInformation": {
                "engineState": remote_info.get("ElectricalInformation", {}).get("EngineState"),
                "powerControlStatus": remote_info.get("ElectricalInformation", {}).get("PowerControlStatus"),
            },
            "batteryStatus": {
                "socEcmAEst": remote_info.get("BatteryStatus", {}).get("SocEcmAEst"),
            },
            "vehicleCondition": {
                "pwSavMode": alert_info.get("VehicleCondition", {}).get("PwSavMode"),
            },
        }

        door_lock_status = vehicle_status["doorLocks"]
        lock_value = not (
            door_lock_status["driverDoorUnlocked"]
            or door_lock_status["passengerDoorUnlocked"]
            or door_lock_status["rearLeftDoorUnlocked"]
            or door_lock_status["rearRightDoorUnlocked"]
        )

        # A vehicle that has not yet reported returns an alert frame with
        # no OccurrenceDate — skip the cache write rather than stamp it
        # with now().
        alert_timestamp = _parse_occurrence_date(alert_info.get("OccurrenceDate"))
        if alert_timestamp is not None:
            self.__save_api_value(vehicle_id, "lock_state", lock_value, alert_timestamp)
        else:
            _LOGGER.debug(
                "Vehicle %s: alert info has no usable OccurrenceDate; "
                "leaving cached lock state untouched",
                tail(vehicle_id),
            )

        return vehicle_status

    async def get_ev_vehicle_status(self, vehicle_id):  # noqa: D102
        ev_vehicle_status_response = await self.controller.get_ev_vehicle_status(
            vehicle_id
        )

        result_data = (ev_vehicle_status_response.get("resultData") or [{}])[0]
        vehicle_info = result_data.get("PlusBInformation", {}).get("VehicleInfo", {})
        charge_info = vehicle_info.get("ChargeInfo", {})
        hvac_info = vehicle_info.get("RemoteHvacInfo", {})

        ev_vehicle_status = {
            "lastUpdatedTimestamp": result_data.get("OccurrenceDate"),
            "chargeInfo": {
                "batteryLevelPercentage": charge_info.get("SmaphSOC"),
                "drivingRangeKm": charge_info.get("SmaphRemDrvDistKm"),
                "drivingRangeBevKm": charge_info.get("BatRemDrvDistKm"),
                # Unknown, not off, when the car has sent no charge report
                "pluggedIn": charge_info.get("ChargerConnectorFitting") == 1
                if charge_info
                else None,
                "charging": charge_info.get("ChargeStatusSub") == 6
                if charge_info
                else None,
                "basicChargeTimeMinutes": charge_info.get("MaxChargeMinuteAC"),
                "quickChargeTimeMinutes": charge_info.get("MaxChargeMinuteQBC"),
                "batteryHeaterAuto": charge_info.get("CstmzStatBatHeatAutoSW") == 1,
                "batteryHeaterOn": charge_info.get("BatteryHeaterON") == 1,
            },
            "hvacInfo": {
                "hvacOn": hvac_info.get("HVAC") == 1,
                "frontDefroster": hvac_info.get("FrontDefroster") == 1,
                "rearDefroster": hvac_info.get("RearDefogger") == 1,
                "interiorTemperatureCelsius": _cabin_temperature(
                    hvac_info.get("InCarTeDC")
                ),
            },
        }

        ev_timestamp = _parse_occurrence_date(ev_vehicle_status["lastUpdatedTimestamp"])
        if ev_timestamp is not None:
            self.__save_api_value(
                vehicle_id,
                "hvac_mode",
                ev_vehicle_status["hvacInfo"]["hvacOn"],
                ev_timestamp,
            )
        else:
            _LOGGER.debug(
                "Vehicle %s: EV status has no usable OccurrenceDate; "
                "leaving cached hvac mode untouched",
                tail(vehicle_id),
            )

        return ev_vehicle_status

    def get_assumed_lock_state(self, vehicle_id):  # noqa: D102
        return self.__get_assumed_value(
            vehicle_id, "lock_state", datetime.timedelta(seconds=600)
        )

    def get_assumed_hvac_mode(self, vehicle_id):  # noqa: D102
        return self.__get_assumed_value(
            vehicle_id, "hvac_mode", datetime.timedelta(seconds=600)
        )

    def get_assumed_hvac_setting(self, vehicle_id):  # noqa: D102
        return self.__get_assumed_value(
            vehicle_id, "hvac_setting", datetime.timedelta(seconds=600)
        )

    async def turn_on_hazard_lights(self, vehicle_id):  # noqa: D102
        await self.controller.light_on(vehicle_id)

    async def turn_off_hazard_lights(self, vehicle_id):  # noqa: D102
        await self.controller.light_off(vehicle_id)

    _FLASH_COUNT_TO_PARAM = {"2": 1, "10": 2, "30": 3}

    def set_flash_light_count(self, vehicle_id: int, count: str) -> None:  # noqa: D102
        self._flash_light_counts[vehicle_id] = self._FLASH_COUNT_TO_PARAM.get(count, 1)

    async def flash_lights(self, vehicle_id: int) -> None:  # noqa: D102
        car_finder_parameter = self._flash_light_counts.get(
            vehicle_id, 1
        )  # default: 10 flashes
        await self.controller.flash_lights(vehicle_id, car_finder_parameter)

    # Assumed values (lock, HVAC) are saved only once Mazda accepts the command:
    # a rejected command (e.g. MSG400101) never reaches the car, so nothing
    # would ever arrive to correct it.
    async def unlock_doors(self, vehicle_id):  # noqa: D102
        await self.controller.door_unlock(vehicle_id)

        self.__save_assumed_value(vehicle_id, "lock_state", False)

    async def lock_doors(self, vehicle_id):  # noqa: D102
        await self.controller.door_lock(vehicle_id)

        self.__save_assumed_value(vehicle_id, "lock_state", True)

    async def start_engine(self, vehicle_id):  # noqa: D102
        await self.controller.engine_start(vehicle_id)

    async def stop_engine(self, vehicle_id):  # noqa: D102
        await self.controller.engine_stop(vehicle_id)

    async def send_poi(self, vehicle_id, latitude, longitude, name):  # noqa: D102
        await self.controller.send_poi(vehicle_id, latitude, longitude, name)

    async def start_charging(self, vehicle_id):  # noqa: D102
        await self.controller.charge_start(vehicle_id)

    async def stop_charging(self, vehicle_id):  # noqa: D102
        await self.controller.charge_stop(vehicle_id)

    async def get_hvac_setting(self, vehicle_id):  # noqa: D102
        response = await self.controller.get_hvac_setting(vehicle_id)

        response_hvac_settings = response.get("hvacSettings", {})

        hvac_setting = {
            "temperature": response_hvac_settings.get("Temperature"),
            "temperatureUnit": "C"
            if response_hvac_settings.get("TemperatureType") == 1
            else "F",
            "frontDefroster": response_hvac_settings.get("FrontDefroster") == 1,
            "rearDefroster": response_hvac_settings.get("RearDefogger") == 1,
        }

        self.__save_api_value(vehicle_id, "hvac_setting", hvac_setting)

        return hvac_setting

    async def get_notify_setting(self, vehicle_id):  # noqa: D102
        return await self.controller.get_notify_setting(vehicle_id)

    async def set_notify_setting(self, vehicle_id, settings_dict):  # noqa: D102
        return await self.controller.set_notify_setting(vehicle_id, settings_dict)

    async def set_hvac_setting(  # noqa: D102
        self, vehicle_id, temperature, temperature_unit, front_defroster, rear_defroster
    ):
        await self.controller.set_hvac_setting(
            vehicle_id, temperature, temperature_unit, front_defroster, rear_defroster
        )

        self.__save_assumed_value(
            vehicle_id,
            "hvac_setting",
            {
                "temperature": temperature,
                "temperatureUnit": temperature_unit,
                "frontDefroster": front_defroster,
                "rearDefroster": rear_defroster,
            },
        )

    async def turn_on_hvac(self, vehicle_id):  # noqa: D102
        await self.controller.hvac_on(vehicle_id)

        self.__save_assumed_value(vehicle_id, "hvac_mode", True)

    async def turn_off_hvac(self, vehicle_id):  # noqa: D102
        await self.controller.hvac_off(vehicle_id)

        self.__save_assumed_value(vehicle_id, "hvac_mode", False)

    async def refresh_vehicle_status(self, vehicle_id):  # noqa: D102
        await self.controller.refresh_vehicle_status(vehicle_id)

    async def get_health_report(self, vehicle_id):  # noqa: D102
        response = await self.controller.get_health_report(vehicle_id)
        remote_info = response.get("remoteInfos", [{}])[0]
        warnings = remote_info.get("Warnings", {})
        return {
            "warnings": {
                "oilAmountExceed": bool(warnings.get("WngOilAmountExceed")),
                "oilShortage": bool(warnings.get("WngOilShortage")),
                "headLamp": bool(warnings.get("WngHeadLamp")),
                "smallLamp": bool(warnings.get("WngSmallLamp")),
                "turnLamp": bool(warnings.get("WngTurnLamp")),
                "tailLamp": bool(warnings.get("WngTailLamp")),
                "brakeLamp": bool(warnings.get("WngBreakLamp")),
                "rearFogLamp": bool(warnings.get("WngRearFogLamp")),
                "backLamp": bool(warnings.get("WngBackLamp")),
                "tyrePressureLow": bool(warnings.get("WngTyrePressureLow")),
                "tpmsStatus": bool(warnings.get("WngTpmsStatus")),
            }
        }

    async def get_available_service(self, vehicle_id):  # noqa: D102
        """Fetch available services for a vehicle from getAvailableService/v4.

        Returns the decoded service flags dict, e.g. {"vehicleStatus": 1, "remoteControl": 1, ...}.
        """
        response = await self.controller.get_available_service(vehicle_id)
        encoded = response.get("availableService", "")
        if encoded:
            return json.loads(base64.b64decode(encoded))
        return {}

    async def get_subscription_status(self):  # noqa: D102
        """Fetch the account's Connected Services subscriptions.

        Returns the raw getSubscriptionStatus/v4 response. Per the app's model it
        holds ``cvSubscriptions``: one entry per vehicle (``vin``) with a
        ``subscriptions`` list of ``{id, name, status, expireTime, planId,
        planName, hideFlag}``; the app treats ``status == 2`` as unsubscribed.
        Not yet seen live.
        """
        return await self.controller.get_subscription_status()

    # Currently unused: remote-command results arrive via FCM push (see
    # fcm_listener.py), which replaced the inbox-polling path. Kept as the
    # client-layer entry point to getInboxList for possible future use.
    async def get_inbox_list(
        self,
        internal_vin_list,
        actiontype="001,021,031,033",
        status=0,
        limit=100,
        offset=0,
    ):  # noqa: D102
        return await self.controller.get_inbox_list(
            internal_vin_list, actiontype, status, limit, offset
        )

    async def get_home_bg_images(self, model_code4):  # noqa: D102
        # The app falls back to "0000" when modelCode4 is missing or malformed
        if not model_code4 or len(model_code4) != 4:
            model_code4 = "0000"
        response = await self.controller.get_home_bg_images(model_code4)
        return [
            {"name": image.get("name"), "url": image["url"]}
            for image in response.get("images") or []
            if image.get("url")
        ]

    def set_home_bg_image(self, vehicle_id: int, option: str) -> None:  # noqa: D102
        self._home_bg_image_selection[vehicle_id] = option

    def get_home_bg_image(self, vehicle_id: int) -> str | None:  # noqa: D102
        return self._home_bg_image_selection.get(vehicle_id)

    async def update_vehicle_nickname(self, vin, new_nickname):  # noqa: D102
        await self.controller.update_nickname(vin, new_nickname)

    async def close(self):  # noqa: D102
        await self.controller.close()

    def __get_assumed_value(self, vehicle_id, key, assumed_state_validity_duration):
        cached_state = self.__get_cached_state(vehicle_id)

        assumed_value_key = "assumed_" + key
        api_value_key = "api_" + key
        assumed_value_timestamp_key = assumed_value_key + "_timestamp"
        api_value_timestamp_key = api_value_key + "_timestamp"

        if assumed_value_key not in cached_state and api_value_key not in cached_state:
            return None

        if assumed_value_key in cached_state and api_value_key not in cached_state:
            return cached_state.get(assumed_value_key)

        if assumed_value_key not in cached_state and api_value_key in cached_state:
            return cached_state.get(api_value_key)

        now_timestamp = datetime.datetime.now(datetime.UTC)

        if (
            assumed_value_timestamp_key in cached_state
            and api_value_timestamp_key in cached_state
            and cached_state.get(assumed_value_timestamp_key)
            > cached_state.get(api_value_timestamp_key)
            and (now_timestamp - cached_state.get(assumed_value_timestamp_key))
            < assumed_state_validity_duration
        ):
            return cached_state.get(assumed_value_key)

        return cached_state.get(api_value_key)

    def __save_assumed_value(self, vehicle_id, key, value, timestamp=None):
        cached_state = self.__get_cached_state(vehicle_id)

        timestamp_value = (
            timestamp if timestamp is not None else datetime.datetime.now(datetime.UTC)
        )

        cached_state["assumed_" + key] = value
        cached_state["assumed_" + key + "_timestamp"] = timestamp_value

    def __save_api_value(self, vehicle_id, key, value, timestamp=None):
        cached_state = self.__get_cached_state(vehicle_id)

        timestamp_value = (
            timestamp if timestamp is not None else datetime.datetime.now(datetime.UTC)
        )

        cached_state["api_" + key] = value
        cached_state["api_" + key + "_timestamp"] = timestamp_value

    def clear_assumed_values(self, vehicle_id):
        """Drop every assumed value for a vehicle so its API values show again.

        Called when Mazda reports a remote command failed. The car did not act
        on it, so the value assumed when the command was accepted is wrong.
        """
        cached_state = self.__get_cached_state(vehicle_id)
        for key in [k for k in cached_state if k.startswith("assumed_")]:
            del cached_state[key]

    def __get_cached_state(self, vehicle_id):
        if vehicle_id not in self._cached_state:
            self._cached_state[vehicle_id] = {}

        return self._cached_state[vehicle_id]
