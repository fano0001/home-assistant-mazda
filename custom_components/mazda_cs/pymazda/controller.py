import hashlib  # noqa: D100

from .connection import Connection
from .exceptions import MazdaException

_SUCCESS_CODES = {"200S00", "MSG200001"}


class Controller:  # noqa: D101
    def __init__(
        self,
        user_sub,
        region,
        access_token_provider,
        session_refresh_provider=None,
        websession=None,
        locale=None,
    ):  # noqa: D107
        self.region = region
        self.connection = Connection(
            user_sub,
            region,
            access_token_provider,
            session_refresh_provider,
            websession,
            locale=locale,
        )
        # Kintaro client for legacyAPIEndpoints prefixes (junction/, content/, ...).
        # Shares the token provider and HTTP session; never attaches.
        self.legacy_connection = Connection(
            user_sub,
            region,
            access_token_provider,
            None,
            self.connection._session,
            legacy=True,
            locale=locale,
        )

    async def attach(self, locale="en-US", country="US", fcm_token=None):  # noqa: D102
        """Register device session with Mazda backend. Must be called after login.

        fcm_token: Firebase Cloud Messaging registration token. When provided, it is
        sent as deviceToken so Mazda's backend can push notifications to this client.
        Falls back to the SHA1-derived device ID if not provided.
        """
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "serviceType": 0,  # 0=CV (Connected Vehicle services); -1=MyMazda (app features)
            "deviceInfo": {
                "deviceToken": fcm_token or self.connection.base_api_device_id,
                "deviceType": 1,
            },
            "locale": locale,
            "country": country,
        }
        return await self.connection.api_request(
            "POST",
            "remoteServices/attach/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

    async def detach(self, session_id):  # noqa: D102
        """Deregister device session from Mazda backend."""
        post_body = {"sessionId": session_id}
        return await self.connection.api_request(
            "POST",
            "remoteServices/detach/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

    async def get_language_pkg(self):  # noqa: D102
        postBody = {"platformType": "ANDROID", "region": self.region, "version": "2.0.4"}
        return await self.legacy_connection.api_request(
            "POST",
            "junction/getLanguagePkg/v4",
            body_dict=postBody,
            needs_keys=True,
            needs_auth=False,
        )

    async def get_home_bg_images(self, model_code):  # noqa: D102
        post_body = {
            "modelCode": model_code,
            "platformType": "ANDROID",
            "region": self.region,
        }
        return await self.legacy_connection.api_request(
            "POST",
            "junction/getHomeBgImages/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

    async def get_vec_base_infos(self):  # noqa: D102
        return await self.connection.api_request(
            "POST",
            "remoteServices/getVecBaseInfos/v4",
            body_dict={"internaluserid": "__INTERNAL_ID__"},
            needs_keys=True,
            needs_auth=True,
        )

    async def get_vehicle_status(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            "limit": 1,
            "offset": 0,
            "vecinfotype": "0",
        }
        response = await self.connection.api_request(
            "POST",
            "remoteServices/getVehicleStatus/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to get vehicle status")

        return response

    async def get_ev_vehicle_status(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            "limit": 1,
            "offset": 0,
            "vecinfotype": "0",
        }
        response = await self.connection.api_request(
            "POST",
            "remoteServices/getEVVehicleStatus/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to get EV vehicle status")

        return response

    async def get_health_report(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            "limit": 1,
            "offset": 0,
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/getHealthReport/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to get health report")

        return response

    async def door_unlock(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/doorUnlock/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to unlock door")

        return response

    async def door_lock(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/doorLock/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to lock door")

        return response

    async def light_on(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/lightOn/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to turn light on")

        return response

    async def flash_lights(self, internal_vin, car_finder_parameter=1):  # noqa: D102
        # car_finder_parameter: 0=2 flashes, 1=10 flashes, 2=30 flashes (from APK SDMHazard)
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            "commandinfo": {
                "Hazard": {
                    "HazardCommand": 2,
                    "CarFinderParameter": car_finder_parameter,
                }
            },
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/lightOn/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to flash lights")

        return response

    async def light_off(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/lightOff/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to turn light off")

        return response

    async def engine_start(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/engineStart/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to start engine")

        return response

    async def engine_stop(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/engineStop/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to stop engine")

        return response

    async def get_user_info(self):  # noqa: D102
        response = await self.connection.api_request(
            "POST",
            "remoteServices/getUserInfo/v4",
            body_dict={"internaluserid": "__INTERNAL_ID__"},
            needs_keys=True,
            needs_auth=True,
        )
        return response

    async def get_cv_user_ids(self):  # noqa: D102
        response = await self.connection.api_request(
            "POST",
            "remoteServices/getCvUserIds/v4",
            body_dict={"internaluserid": "__INTERNAL_ID__"},
            needs_keys=True,
            needs_auth=True,
        )
        return response

    async def get_nickname(self, vin):  # noqa: D102
        if len(vin) != 17:
            raise MazdaException("Invalid VIN")

        post_body = {"internaluserid": "__INTERNAL_ID__", "vin": vin}

        response = await self.connection.api_request(
            "POST",
            "remoteServices/getNickName/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to get vehicle nickname")

        return response["carlineDesc"]

    async def update_nickname(self, vin, new_nickname):  # noqa: D102
        if len(vin) != 17:
            raise MazdaException("Invalid VIN")
        if len(new_nickname) > 20:
            raise MazdaException("Nickname is too long")

        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "vin": vin,
            "vtitle": new_nickname,
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/updateNickName/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to update vehicle nickname")

    async def send_poi(self, internal_vin, latitude, longitude, name):  # noqa: D102
        # Calculate a POI ID that is unique to the name and location
        poi_id = hashlib.sha256(
            (str(name) + str(latitude) + str(longitude)).encode()
        ).hexdigest()[0:10]

        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            "placemarkinfos": [
                {
                    "Altitude": 0,
                    "Latitude": abs(latitude),
                    "LatitudeFlag": 0 if (latitude >= 0) else 1,
                    "Longitude": abs(longitude),
                    "LongitudeFlag": 0 if (longitude < 0) else 1,
                    "Name": name,
                    "OtherInformation": "{}",
                    "PoiId": poi_id,
                    "source": "google",
                }
            ],
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/sendPOI/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to send POI")

    async def charge_start(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/chargeStart/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to start charging")

        return response

    async def charge_stop(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/chargeStop/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to stop charging")

        return response

    async def get_hvac_setting(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/getHVACSetting/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to get HVAC setting")

        return response

    async def get_notify_setting(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/getNotifySetting/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to get notify setting")

        return response

    async def set_notify_setting(self, internal_vin, settings_dict):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            **settings_dict,
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/updateNotifySetting/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to set notify setting")

        return response

    async def set_hvac_setting(  # noqa: D102
        self,
        internal_vin,
        temperature,
        temperature_unit,
        front_defroster,
        rear_defroster,
    ):
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
            "hvacsettings": {
                "FrontDefroster": 1 if front_defroster else 0,
                "RearDefogger": 1 if rear_defroster else 0,
                "Temperature": temperature,
                "TemperatureType": 1 if temperature_unit.lower() == "c" else 2,
            },
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/updateHVACSetting/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to set HVAC setting")

        return response

    async def hvac_on(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/hvacOn/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to turn HVAC on")

        return response

    async def hvac_off(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/hvacOff/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to turn HVAC off")

        return response

    async def refresh_vehicle_status(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/activeRealTimeVehicleStatus/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        if response["resultCode"] not in _SUCCESS_CODES:
            raise MazdaException("Failed to refresh vehicle status")

        return response

    async def get_available_service(self, internal_vin):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internaluseridget": "__INTERNAL_ID__",
            "internalvin": str(internal_vin),
        }
        return await self.connection.api_request(
            "POST",
            "remoteServices/getAvailableService/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

    async def get_subscription_status(self):  # noqa: D102
        # Account-wide: the app (10.1.0) sends only internaluserid, no VIN.
        post_body = {"internaluserid": "__INTERNAL_ID__"}
        return await self.connection.api_request(
            "POST",
            "remoteServices/getSubscriptionStatus/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

    async def get_inbox_list(
        self,
        internal_vin_list,
        actiontype="001,021,031,033",
        status=0,
        limit=100,
        offset=0,
    ):  # noqa: D102
        post_body = {
            "internaluserid": "__INTERNAL_ID__",
            "internalvinlist": [{"internalVin": v} for v in internal_vin_list],
            "actiontype": actiontype,
            "status": status,
            "limit": limit,
            "offset": offset,
        }

        response = await self.connection.api_request(
            "POST",
            "remoteServices/getInboxList/v4",
            body_dict=post_body,
            needs_keys=True,
            needs_auth=True,
        )

        return response

    async def close(self):  # noqa: D102
        await self.connection.close()
