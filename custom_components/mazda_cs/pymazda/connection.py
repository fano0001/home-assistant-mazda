import asyncio  # noqa: D100
import base64
import hashlib
import json
import logging
import ssl
import time
import uuid
from urllib.parse import urlencode

import aiohttp

from .const import APP_PACKAGE_ID, APP_VERSION, USER_AGENT_BASE_API
from .crypto_utils import (
    decrypt_aes128cbc_buffer_to_str,
    encrypt_aes128cbc_buffer_to_base64_str,
)
from .exceptions import (
    MazdaAPIEncryptionException,
    MazdaConfigException,
    MazdaConnectionException,
    MazdaException,
    MazdaInvalidInputException,
    MazdaRateLimitException,
    MazdaRequestInProgressException,
    MazdaSessionExpiredException,
    MazdaTermsNotAcceptedException,
    MazdaTokenExpiredException,
)
from .sensordata.sensor_data_builder import SensorDataBuilder
from .ssl_context_configurator.ssl_context_configurator import SSLContextConfigurator

ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ssl_context.load_default_certs()
ssl_context.set_ciphers(
    "TLS_AES_128_GCM_SHA256:TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-RSA-CHACHA20-POLY1305:ECDHE-RSA-AES128-SHA:ECDHE-RSA-AES256-SHA:AES128-GCM-SHA256:AES256-GCM-SHA384:AES128-SHA:AES256-SHA"
)

SSL_SIGNATURE_ALGORITHMS = [
    "ecdsa_secp256r1_sha256",
    "rsa_pss_rsae_sha256",
    "rsa_pkcs1_sha256",
    "ecdsa_secp384r1_sha384",
    "rsa_pss_rsae_sha384",
    "rsa_pkcs1_sha384",
    "rsa_pss_rsae_sha512",
    "rsa_pkcs1_sha512",
    "rsa_pkcs1_sha1",
]
with SSLContextConfigurator(
    ssl_context, libssl_path="libssl.so.3"
) as ssl_context_configurator:
    ssl_context_configurator.configure_signature_algorithms(
        ":".join(SSL_SIGNATURE_ALGORITHMS)
    )

# --- Android app constants (confirmed from com.interrait.mymazda 9.0.8 APK) ---
IV = "0102030405060708"
# SHA256_CERT_SIG: SHA256 of same APK signing cert — used in new MC API (j.f11208e) sign derivation
SHA256_CERT_SIG = "C022C9EE778CF903838F8B9C4B9FF0036A5C516CEFAAD6DC710B717CF97DCFCA"
# SIGNATURE_MD5: MD5 of the APK signing cert — used by the legacy Kintaro API (MD5 sign type).
# Confirmed by live checkVersion test 2026-10-30 for all LEGACY_REGION_CONFIG entries
# (SHA256_CERT_SIG against the same host is rejected with 400007).
SIGNATURE_MD5 = "C383D8C4D279B78130AD52DC71D95CAA"
# SIGN_PACKAGE_ID: Android package name used in key derivation (NOT SDMConfigDataUtil.getSignCode())
# SDMConfigDataUtil.getSignCode() = "202406061255295340265" is used elsewhere, not here
SIGN_PACKAGE_ID = "com.interrait.mymazda"

# REGION_CONFIG app_codes sourced from assets/config/*_core_config.json MC_APP_CODE fields.
# cert_sig: new MC API (j.f11208e / hgs2ivna.mazda.com) uses SHA256 path; old API uses MD5 path
REGION_CONFIG = {
    "MNAO": {
        "app_code": "498345786246797888995",  # MC_APP_CODE from MNAO_core_config.json
        "base_url": "https://hgs2ivna.mazda.com/",
        "region_header": "us",
        "locale": "en-US",
    },
    "MCI": {
        "app_code": "498345786246797888995",  # MC_APP_CODE from MCI_core_config.json (same as MNAO)
        "base_url": "https://hgs2ivna.mazda.com/",  # Canada shares MNAO infrastructure
        "region_header": "ca",
        "locale": "en-CA",
    },
    "MME": {
        "app_code": "365747628595648782737",  # MC_APP_CODE from MME_core_config.json
        "base_url": "https://hgs2iveu.mazda.com/",
        # Fallback only: the app sends the selected country (Connection ``locale``).
        "region_header": "eu",
        "locale": "en-IE",
    },
    "MJO": {
        "app_code": "438849393836584965983",  # MC_APP_CODE from MJO_core_config.json
        "base_url": "https://hgs2ivap.mazda.com/",
        "region_header": "jp",
        "locale": "ja-JP",
    },
    "MA": {
        "app_code": "438849393836584965983",  # MC_APP_CODE from MA_core_config.json (same as MJO)
        "base_url": "https://hgs2ivap.mazda.com/",  # Australia shares MJO API infrastructure
        "region_header": "au",
        "locale": "en-AU",
    },
}

# LEGACY_REGION_CONFIG: Kintaro hosts, sourced from assets/config/*_core_config.json BASE_URL /
# APP_CODE fields (APK 10.0.0). The app routes legacyAPIEndpoints prefixes (/junction, /content,
# /vehicle, /poi, /service, ...) here instead of the MC host.
LEGACY_REGION_CONFIG = {
    "MNAO": {
        "app_code": "202007270941270111799",
        "base_url": "https://0cxo7m58.mazda.com/prod/",
    },
    "MCI": {
        "app_code": "202108180707513003276",
        "base_url": "https://0cxo7m58.mazda.com/prod/",
    },
    "MME": {
        "app_code": "202008100250281064816",
        "base_url": "https://e9stj7g7.mazda.com/prod/",
    },
    "MJO": {
        "app_code": "202009170613074283422",
        "base_url": "https://wcs9p6wj.mazda.com/prod/",
    },
    "MA": {
        "app_code": "202311290843442783708",
        "base_url": "https://wcs9p6wj.mazda.com/prod/",
    },
}
APP_OS = "ANDROID"

# Per request: HA's shared aiohttp session carries no ClientTimeout, so without
# this a hung endpoint holds a remote command, attach, or config-flow call for
# aiohttp's 5-minute default. The coordinator's own with_timeout() is also 30 s.
REQUEST_TIMEOUT_SECONDS = 30
_TIMEOUT = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)

# Retries after the first send. Two covers a 600100 re-attach followed by a
# 600002 token refresh on the same request; a lasting error then costs at most
# three sends instead of five.
MAX_RETRIES = 2

# MSG400101 ("another remote command is still running") gets one re-send after
# this wait, outside the MAX_RETRIES budget. A responsive car answers in a few
# seconds, so a command stacked right behind another still runs, only late; an
# unresponsive one keeps Mazda busy for ~2 minutes, so the re-send fails fast.
REQUEST_IN_PROGRESS_RETRY_SECONDS = 15

_LOG_REDACT_KEYS = {
    "vin",
    "internalVin",
    "imei",
    "iccId",
    "Longitude",
    "Latitude",
    "visitNo",
    # Account identifiers: attach session, getUserInfo, getCvUserIds.
    "sessionId",
    "contactMailAddress",
    "custId",
    "usherId",
    "firstName",
    "familyName",
    # getUserInfo: almost all contact details, so everything inside is masked.
    "userInfo",
}

# Account IDs shown only by their tail. getCvUserIds repeats custId and usherId
# as rucId and rccId; attach returns mazdaId.
_LOG_TAIL_KEYS = {"rucId", "rccId", "internalUserId", "mazdaId"}


def _mask(data):
    """Mask every value that is not empty, keeping key names.

    Empty values stay visible: a log should still show what Mazda left blank.
    """
    if isinstance(data, dict):
        return {k: _mask(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_mask(item) for item in data]
    if data is None or data == "":
        return data
    # A coordinate's sign shows only the hemisphere, and can differ per frame.
    negative = isinstance(data, (int, float)) and data < 0
    return "-**REDACTED**" if negative else "**REDACTED**"


def _redact(data):
    """Recursively redact sensitive keys from a dict/list before logging."""
    if isinstance(data, dict):
        return {k: _redact_item(k, v) for k, v in data.items()}
    if isinstance(data, list):
        return [_redact(item) for item in data]
    return data


def _redact_item(key, value):
    """Redact one dict value according to its key."""
    if key in _LOG_REDACT_KEYS:
        return _mask(value)
    if key in _LOG_TAIL_KEYS:
        return tail(value)
    return _redact(value)


def tail(value, keep: int = 4) -> str:
    """Return the last ``keep`` characters of an identifier for logging.

    Debug logs end up pasted into bug reports, so identifiers (VIN, JWT sub,
    customer IDs, android_id) are shown only as "…1234": enough to tell two
    values apart, not enough to identify the account. Empty values become
    "(MISSING)" so a missing ID still stands out.
    """
    text = "" if value is None else str(value)
    if not text:
        return "(MISSING)"
    return "…" + text[-keep:]


def mask_email(email: str) -> str:
    """Mask an email address, leaving enough to tell two accounts apart.

    The local part shows its first 2 characters (none if it has only 1), and from
    9 characters also its last 2, for plus-addresses. The dots are always the
    same, so they do not reveal its length. The domain shows only its first 2
    characters and its ending: a personal domain can identify its owner. Returns
    "" for anything that is not an email address.
    """
    local, _, domain = email.strip().rpartition("@")
    name, _, ending = domain.rpartition(".")
    if not local or not name:
        return ""
    head = local[:2] if len(local) > 1 else ""
    end = local[-2:] if len(local) >= 9 else ""
    return f"{head}•••{end}@{name[:2]}•••.{ending}"


def _connection_error(ex: BaseException) -> MazdaConnectionException:
    """Translate an aiohttp/timeout failure into the integration's error type."""
    if isinstance(ex, TimeoutError):
        return MazdaConnectionException(
            f"Mazda API request timed out after {REQUEST_TIMEOUT_SECONDS} s"
        )
    return MazdaConnectionException(f"Cannot reach Mazda API: {ex}")


class Connection:
    """Main class for handling MyMazda API connection."""

    def __init__(
        self,
        user_sub,
        region,
        access_token_provider,
        session_refresh_provider=None,
        websession=None,
        legacy=False,
        locale=None,
    ):
        """``locale`` is the selected ``<language>-<COUNTRY>``. The app sends it as the
        ``locale`` header and the country, lower-cased, as the ``region`` header; when
        omitted, both come from REGION_CONFIG."""
        self.access_token_provider = access_token_provider
        self.session_refresh_provider = session_refresh_provider

        if region in REGION_CONFIG:
            region_config = REGION_CONFIG[region]
            self.app_code = region_config["app_code"]
            self.base_url = region_config["base_url"]
            if locale:
                self.locale = locale
                self.region_header = locale.split("-")[1].lower()
            else:
                self.locale = region_config["locale"]
                self.region_header = region_config["region_header"]
            # Language subtag of the locale, matching the app (LocaleUtils m.e()).
            self.language = self.locale.split("-")[0]
            self.cert_sig = SHA256_CERT_SIG
        else:
            raise MazdaConfigException("Invalid region")

        if legacy:
            # Kintaro client: own host, app code and keys; MD5 sign type. Never attaches,
            # so no X-device-session-id is sent (matches the app).
            legacy_config = LEGACY_REGION_CONFIG[region]
            self.app_code = legacy_config["app_code"]
            self.base_url = legacy_config["base_url"]
            self.cert_sig = SIGNATURE_MD5

        self.base_api_device_id = hashlib.sha1(user_sub.encode()).hexdigest()
        self.device_session_id = None  # Set to attach sessionId after successful attach

        self.enc_key = None
        self.sign_key = None

        self.access_token = None

        self.sensor_data_builder = SensorDataBuilder()

        if websession is None:
            self._session = aiohttp.ClientSession()
        else:
            self._session = websession

        self.logger = logging.getLogger(__name__)

    def __get_timestamp_str_ms(self):
        return str(int(round(time.time() * 1000)))

    def __derive_key_material(self, app_code):
        val1 = hashlib.md5((app_code + SIGN_PACKAGE_ID).encode()).hexdigest().upper()
        val2 = hashlib.md5((val1 + self.cert_sig).encode()).hexdigest().lower()
        self.logger.debug(
            "Key derivation: app_code=%s, pkg=%s, cert_sig=%s, val1=%s, val2=%s, dec_key=%s",
            app_code,
            SIGN_PACKAGE_ID,
            self.cert_sig[:8] + "...",
            val1,
            val2,
            val2[4:20],
        )
        return val2

    def __get_decryption_key_from_app_code(self, app_code=None):
        val2 = self.__derive_key_material(app_code or self.app_code)
        return val2[4:20]

    def __get_temporary_sign_key_from_app_code(self, app_code=None):
        val2 = self.__derive_key_material(app_code or self.app_code)
        return val2[20:32] + val2[0:10] + val2[4:6]

    def __get_sign_from_timestamp(self, timestamp, app_code=None):
        if timestamp is None or timestamp == "":
            return ""

        timestamp_extended = (timestamp + timestamp[6:] + timestamp[3:]).upper()

        temporary_sign_key = self.__get_temporary_sign_key_from_app_code(app_code)

        return self.__get_payload_sign(timestamp_extended, temporary_sign_key).upper()

    def __get_sign_from_payload_and_timestamp(self, payload, timestamp):
        if timestamp is None or timestamp == "":
            return ""
        if self.sign_key is None or self.sign_key == "":
            raise MazdaException("Missing sign key")

        return self.__get_payload_sign(
            self.__encrypt_payload_using_key(payload)
            + timestamp
            + timestamp[6:]
            + timestamp[3:],
            self.sign_key,
        )

    def __get_payload_sign(self, encrypted_payload_and_timestamp, sign_key):
        return (
            hashlib.sha256((encrypted_payload_and_timestamp + sign_key).encode())
            .hexdigest()
            .upper()
        )

    def __encrypt_payload_using_key(self, payload):
        if self.enc_key is None or self.enc_key == "":
            raise MazdaException("Missing encryption key")
        if payload is None or payload == "":
            return ""

        return encrypt_aes128cbc_buffer_to_base64_str(
            payload.encode("utf-8"), self.enc_key, IV
        )

    def __decrypt_payload_using_app_code(self, payload, app_code=None):
        key = self.__get_decryption_key_from_app_code(app_code)
        try:
            buf = base64.b64decode(payload)
            decrypted = decrypt_aes128cbc_buffer_to_str(buf, key, IV)
            return json.loads(decrypted)
        except ValueError as ex:
            # This key is derived deterministically from the app code and cert
            # signature, so failure here means wrong constant, not stale key.
            # Deliberately not MazdaAPIEncryptionException, which would start
            # a refresh-and-retry loop that cannot succeed.
            raise MazdaException(
                "checkVersion response could not be decrypted - derived key is "
                "wrong (check SHA256_CERT_SIG / app_code / SIGN_PACKAGE_ID)"
            ) from ex

    def __decrypt_payload_using_key(self, payload):
        if self.enc_key is None or self.enc_key == "":
            raise MazdaException("Missing encryption key")

        try:
            buf = base64.b64decode(payload)
            decrypted = decrypt_aes128cbc_buffer_to_str(buf, self.enc_key, IV)
            return json.loads(decrypted)
        except ValueError as ex:
            # The server accepted the request (state "S") but encrypted the
            # response under a key we do not hold - Mazda rotated keys while
            # a request is in flight. Same underlying condition as 600001,
            # so route into the refresh-keys-and-retry path.
            raise MazdaAPIEncryptionException(
                "Response payload could not be decrypted with the current key"
            ) from ex

    async def api_request(  # noqa: D102
        self,
        method,
        uri,
        query_dict={},
        body_dict={},
        needs_keys=True,
        needs_auth=False,
    ):
        return await self.__api_request_retry(
            method, uri, query_dict, body_dict, needs_keys, needs_auth, num_retries=0
        )

    async def __api_request_retry(
        self,
        method,
        uri,
        query_dict={},
        body_dict={},
        needs_keys=True,
        needs_auth=False,
        num_retries=0,
        in_progress_resent=False,
    ):
        if num_retries > MAX_RETRIES:
            raise MazdaException("Request exceeded max number of retries")

        if needs_keys:
            await self.__ensure_keys_present()
        if needs_auth:
            await self.__ensure_token_is_valid()

        retry_message = (
            (" - attempt #" + str(num_retries + 1)) if (num_retries > 0) else ""
        )
        self.logger.debug(
            f"Sending {method} request to {uri}{retry_message}"  # noqa: G004
        )  # noqa: G004

        try:
            return await self.__send_api_request(
                method, uri, query_dict, body_dict, needs_keys, needs_auth
            )
        except MazdaAPIEncryptionException as ex:
            if "checkVersion" in uri:
                raise MazdaException(
                    "checkVersion rejected by server (wrong SHA256_CERT_SIG or app_code). Cannot retrieve encryption keys."
                )
            self.logger.info("%s. Retrieving new encryption keys.", ex)
            await self.__retrieve_keys()
            return await self.__api_request_retry(
                method,
                uri,
                query_dict,
                body_dict,
                needs_keys,
                needs_auth,
                num_retries + 1,
                in_progress_resent=in_progress_resent,
            )
        except MazdaTokenExpiredException:
            self.logger.info(
                "Server reports access token was expired (600002). "
                "Fetching a fresh token and retrying."
            )
            return await self.__api_request_retry(
                method,
                uri,
                query_dict,
                body_dict,
                needs_keys,
                needs_auth,
                num_retries + 1,
                in_progress_resent=in_progress_resent,
            )
        except MazdaRequestInProgressException:
            # Only remote commands get this. The rejected send never reached
            # the car, so the re-send is its first delivery, not a repeat.
            if in_progress_resent:
                raise
            self.logger.info(
                "Another remote command is still running on the vehicle; "
                "re-sending once in %d s.",
                REQUEST_IN_PROGRESS_RETRY_SECONDS,
            )
            await asyncio.sleep(REQUEST_IN_PROGRESS_RETRY_SECONDS)
            return await self.__api_request_retry(
                method,
                uri,
                query_dict,
                body_dict,
                needs_keys,
                needs_auth,
                num_retries,
                in_progress_resent=True,
            )
        except MazdaSessionExpiredException as ex:
            # Legacy (Kintaro) connections never attach, so re-attaching and
            # retrying cannot help - surface the conflict instead. Nor can it
            # when attach itself is rejected: the refresh provider *is* attach,
            # so recovering here would recurse without bound.
            if self.session_refresh_provider is None or "/attach/" in uri:
                raise
            self.logger.warning(
                "Server reports session conflict (600100). Clearing session ID and re-attaching. Details: %s",
                ex,
            )
            self.device_session_id = None
            try:
                await self.session_refresh_provider()
            except Exception as attach_ex:
                self.logger.warning("Re-attach after 600100 failed: %s", attach_ex)
            return await self.__api_request_retry(
                method,
                uri,
                query_dict,
                body_dict,
                needs_keys,
                needs_auth,
                num_retries + 1,
                in_progress_resent=in_progress_resent,
            )

    async def __send_api_request(
        self,
        method,
        uri,
        query_dict={},
        body_dict={},
        needs_keys=True,
        needs_auth=False,
    ):
        timestamp = self.__get_timestamp_str_ms()
        self.logger.debug(
            "Request details - URI: %s, method: %s, timestamp: %s",
            uri,
            method,
            timestamp,
        )

        original_query_str = ""
        encrypted_query_dict = {}

        if query_dict:
            original_query_str = urlencode(query_dict)
            encrypted_query_dict["params"] = self.__encrypt_payload_using_key(
                original_query_str
            )

        original_body_str = ""
        encrypted_body_str = ""
        if body_dict:
            original_body_str = json.dumps(body_dict)
            encrypted_body_str = self.__encrypt_payload_using_key(original_body_str)

        headers = {
            "device-id": self.base_api_device_id,
            "app-code": self.app_code,
            "app-os": APP_OS,
            "user-agent": USER_AGENT_BASE_API,
            "app-version": APP_VERSION,
            "app-unique-id": APP_PACKAGE_ID,
            "X-acf-sensor-data": self.sensor_data_builder.generate_sensor_data(),
            "req-id": str(uuid.uuid4()).upper(),
            "timestamp": timestamp,
            "region": self.region_header,
            "locale": self.locale,
            "language": self.language,
            "Accept": "*/*",
        }

        if needs_auth and self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
            headers["access-token"] = self.access_token

        if self.device_session_id:
            headers["X-device-session-id"] = self.device_session_id

        if "checkVersion" in uri:
            headers["sign"] = self.__get_sign_from_timestamp(timestamp, self.app_code)
            self.logger.debug(
                "checkVersion sign: %s (timestamp: %s, device-id: %s, app_code: %s)",
                headers["sign"],
                timestamp,
                self.base_api_device_id,
                self.app_code,
            )
        elif method == "GET":
            headers["sign"] = self.__get_sign_from_payload_and_timestamp(
                original_query_str, timestamp
            )
        elif method == "POST":
            headers["sign"] = self.__get_sign_from_payload_and_timestamp(
                original_body_str, timestamp
            )

        try:
            response = await self._session.request(
                method,
                self.base_url + uri,
                headers=headers,
                data=encrypted_body_str,
                ssl=ssl_context,
                timeout=_TIMEOUT,
            )
        except (TimeoutError, aiohttp.ClientError) as ex:
            raise _connection_error(ex) from ex

        if response.status == 429:
            # Raising before the body is read would keep the pooled connection
            # checked out for as long as the exception lives (the coordinator
            # keeps it until the next refresh). Release it now.
            response.release()
            raise MazdaRateLimitException(
                "Rate limited by Mazda API (429) — will retry on next cycle"
            )

        try:
            response_json = await response.json()
        except (TimeoutError, aiohttp.ClientError) as ex:
            raise _connection_error(ex) from ex
        # saving body logger for future debug purposes, but typically just noise
        # self.logger.debug("Response status: %s, body: %s", response.status, response_json)
        self.logger.debug("Response status: %s", response.status)

        if response_json.get("state") == "S":
            if "checkVersion" in uri:
                return self.__decrypt_payload_using_app_code(
                    response_json["payload"], self.app_code
                )
            else:
                decrypted_payload = self.__decrypt_payload_using_key(
                    response_json["payload"]
                )
                self.logger.debug("Response payload: %s", _redact(decrypted_payload))
                return decrypted_payload
        elif response_json.get("errorCode") == 600001:
            raise MazdaAPIEncryptionException(
                "Server reports request was not encrypted properly"
            )
        elif response_json.get("errorCode") == 600002:
            raise MazdaTokenExpiredException("Token expired")
        elif response_json.get("errorCode") == 600100:
            raise MazdaSessionExpiredException(
                "Session conflict (600100): "
                + response_json.get("error", "multiple devices detected")
            )
        elif (
            response_json.get("errorCode") == 920000
            and response_json.get("extraCode") == "MSG400101"
        ):
            # Only remote commands get this: Mazda is still waiting (up to
            # about 2 minutes) for the vehicle to answer another command, and
            # this one was rejected without reaching the car. Re-sent once
            # (see REQUEST_IN_PROGRESS_RETRY_SECONDS); this message is shown
            # if that re-send is rejected too.
            raise MazdaRequestInProgressException(
                "Another remote command is still running on the vehicle. Mazda "
                "waits up to about 2 minutes for the vehicle to respond; try "
                "again after that."
            )
        elif (
            response_json.get("errorCode") == 920000
            and response_json.get("extraCode") == "400S11"
        ):
            raise MazdaException(
                "The engine can only be remotely started 2 consecutive times. Please drive the vehicle to reset the counter."
            )
        elif response_json.get("extraCode") == "400C01":
            raise MazdaTermsNotAcceptedException(
                "Please accept the terms of service in the MyMazda app and try again"
            )
        elif response_json.get("extraCode") == "400C04" or str(
            response_json.get("error", "")
        ).endswith("(400C04)"):
            # Seen live only as the "error" text; extraCode is checked too, as
            # for 400C01. Same message as the generic case below.
            raise MazdaInvalidInputException(
                "Request failed: " + str(response_json.get("error", "400C04"))
            )
        elif "error" in response_json:
            raise MazdaException("Request failed: " + response_json["error"])
        else:
            error_body = _redact(
                {k: v for k, v in response_json.items() if k != "payload"}
            )
            raise MazdaException(
                f"Request failed for an unknown reason (HTTP {response.status}, {uri}): {error_body}"
            )

    async def __ensure_keys_present(self):
        if self.enc_key is None or self.sign_key is None:
            await self.__retrieve_keys()

    async def __ensure_token_is_valid(self):
        # Ask the provider on every request: HA's OAuth2Session checks expiry
        # locally and refreshes only when needed, so a cached token would go
        # stale at each expiry and cost a 600002 round trip plus a retry.
        self.access_token = await self.access_token_provider()

    async def __retrieve_keys(self):
        self.logger.info("Retrieving encryption keys from %s", self.base_url)
        response = await self.__api_request_to_url(
            "POST", self.base_url + "service/checkVersion"
        )
        self.logger.info("Successfully retrieved encryption keys")

        self.enc_key = response["encKey"]
        self.sign_key = response["signKey"]

    async def __api_request_to_url(self, method, full_url, body_dict={}):
        """Send a request to an explicit URL (used for checkVersion)."""
        timestamp = self.__get_timestamp_str_ms()
        headers = {
            "device-id": self.base_api_device_id,
            "app-code": self.app_code,
            "app-os": APP_OS,
            "user-agent": USER_AGENT_BASE_API,
            "app-version": APP_VERSION,
            "app-unique-id": APP_PACKAGE_ID,
            "X-acf-sensor-data": self.sensor_data_builder.generate_sensor_data(),
            "req-id": str(uuid.uuid4()).upper(),
            "timestamp": timestamp,
            "region": self.region_header,
            "locale": self.locale,
            "language": self.language,
            "Accept": "*/*",
            "Content-Type": "text/plain",
            "sign": self.__get_sign_from_timestamp(timestamp, self.app_code),
        }
        self.logger.debug(
            "checkVersion to %s, app_code=%s, sign=%s",
            full_url,
            self.app_code,
            headers["sign"],
        )
        try:
            response = await self._session.request(
                method,
                full_url,
                headers=headers,
                data="",
                ssl=ssl_context,
                timeout=_TIMEOUT,
            )
            response_json = await response.json()
        except (TimeoutError, aiohttp.ClientError) as ex:
            raise _connection_error(ex) from ex
        # The payload decrypts to the API keys and is noise in a log: report
        # only the outcome fields.
        state = response_json.get("state")
        error_code = response_json.get("errorCode")
        self.logger.debug("checkVersion state=%s errorCode=%s", state, error_code)
        if state == "S":
            return self.__decrypt_payload_using_app_code(
                response_json["payload"], self.app_code
            )
        error = response_json.get("error")
        if error_code == 600001:
            raise MazdaException(
                "checkVersion rejected (wrong SHA256_CERT_SIG), "
                f"errorCode 600001: {error}"
            )
        raise MazdaException(
            f"checkVersion failed: state={state} errorCode={error_code} error={error}"
        )

    async def close(self):  # noqa: D102
        await self._session.close()
