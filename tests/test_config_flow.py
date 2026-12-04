"""Tests for the Mazda config flow: reauth region handling and manual sign-in."""

import time
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import aiohttp_client, config_entry_oauth2_flow
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yarl import URL

from custom_components.mazda_cs import async_setup_entry
from custom_components.mazda_cs.const import (
    DOMAIN,
    MOBILE_REDIRECT_URI,
    OAUTH2_AUTH,
    OAUTH2_HOSTS,
)
from custom_components.mazda_cs.locales import resolve_locale
from custom_components.mazda_cs.oauth import MazdaOAuth2Implementation
from custom_components.mazda_cs.pymazda.connection import REGION_CONFIG
from custom_components.mazda_cs.pymazda.exceptions import (
    MazdaConnectionException,
    MazdaTermsNotAcceptedException,
)

TOKEN = {
    "access_token": "access",
    "refresh_token": "refresh",
    "expires_at": 9999999999,
    "expires_in": 3600,
}


def _entry(region: str, **extra_data: str) -> MockConfigEntry:
    """A current entry; it stores the region's default country and language."""
    language, country = REGION_CONFIG[region]["locale"].split("-")
    data = {
        "auth_implementation": DOMAIN,
        "region": region,
        "country": country,
        "language": language,
        "token": dict(TOKEN),
        **extra_data,
    }
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"sub-{region}",
        data=data,
        version=2,
        minor_version=6,
    )


async def _start_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )


@pytest.mark.parametrize("region", ["MNAO", "MCI", "MME", "MJO", "MA"])
async def test_reauth_authorizes_against_entry_region(
    hass: HomeAssistant, region: str
) -> None:
    """Reauth must use the entry's own region, never a hardcoded MNAO default."""
    entry = _entry(region)
    entry.add_to_hass(hass)

    result = await _start_reauth(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth"}
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    url = result["url"]
    assert OAUTH2_HOSTS[region] in url
    assert OAUTH2_AUTH[region]["tenant_id"] in url
    assert OAUTH2_AUTH[region]["client_id"] in url


@pytest.mark.parametrize(
    ("stored", "ui_locales", "country"),
    [
        # The entry's chosen country and language win over hass.config.
        ({"country": "AT", "language": "de"}, "de-AT", "AT"),
        # hass.config (en, DE) is never consulted once a choice is stored.
        ({"country": "IE", "language": "en"}, "en-IE", "IE"),
    ],
)
async def test_reauth_signs_in_with_entry_locale(
    hass: HomeAssistant, stored: dict, ui_locales: str, country: str
) -> None:
    """Reauth sends the entry's stored country and language to B2C."""
    hass.config.language = "en"
    hass.config.country = "DE"
    entry = _entry("MME", **stored)
    entry.add_to_hass(hass)

    result = await _start_reauth(hass, entry)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth"}
    )

    query = URL(result["url"]).query
    assert query["ui_locales"] == ui_locales
    assert query["country"] == country


async def test_setup_ignores_other_entry_implementation(hass: HomeAssistant) -> None:
    """An entry authenticates against its own region's B2C tenant.

    Implementations all register under the same key, so the registry only holds
    the last entry set up. Two entries in different regions is an unlikely setup,
    but the implementation should still follow the entry rather than the registry.
    """
    entry = _entry("MME")
    entry.add_to_hass(hass)

    # An MNAO entry loaded afterwards leaves its implementation in the registry.
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        MazdaOAuth2Implementation(hass, "MNAO", resolve_locale("MNAO", "en", "US")),
    )

    session = AsyncMock()
    session.async_ensure_token_valid.side_effect = TimeoutError
    with patch(
        "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session",
        return_value=session,
    ) as mock_session:
        with pytest.raises(Exception):  # noqa: B017 - ConfigEntryNotReady
            await async_setup_entry(hass, entry)

    implementation = mock_session.call_args[0][2]
    assert OAUTH2_HOSTS["MME"] in implementation.token_url


# ---------------------------------------------------------------------------
# Manual sign-in — the user pastes the msauth:// redirect from the console.
# ---------------------------------------------------------------------------

_RESOLVE_EXTERNAL_DATA = (
    "custom_components.mazda_cs.oauth.MazdaOAuth2Implementation"
    ".async_resolve_external_data"
)
_SUB = "sub-mnao"


def _token() -> dict:
    """Return a token as the B2C exchange would, with a JWT carrying ``sub``."""
    return {
        "access_token": jwt.encode(
            {"sub": _SUB}, "test-signing-key-" * 2, algorithm="HS256"
        ),
        "refresh_token": "refresh",
        "expires_in": 3600,
        "expires_at": time.time() + 3600,
    }


def _callback_url(authorize_url: str, **params: str) -> str:
    """Build the msauth:// redirect B2C sends after sign-in."""
    state = URL(authorize_url).query["state"]
    return str(URL(MOBILE_REDIRECT_URI).with_query({"state": state, **params}))


@pytest.fixture
def mock_client():
    """Stub the account lookups made while creating the entry."""
    with patch("custom_components.mazda_cs.config_flow.MazdaAPI") as client_cls:
        client = client_cls.return_value
        client.get_user_info = AsyncMock(
            return_value={"userInfo": {"contactMailAddress": "driver@example.com"}}
        )
        client.close = AsyncMock()
        yield client


@pytest.fixture
def mock_setup_entry():
    """Keep the created entry from setting up against Mazda."""
    with patch(
        "custom_components.mazda_cs.async_setup_entry", return_value=True
    ) as setup:
        yield setup


async def _start_manual(
    hass: HomeAssistant, region: str = "MNAO", locale: dict | None = None
) -> dict:
    """Start a user flow and pick the manual sign-in from the menu.

    ``locale`` answers the country and language step Europe and Canada show;
    without it the step's suggested defaults are accepted.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"region": region}
    )
    if result.get("step_id") == "locale":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], locale or {}
        )
    else:
        assert locale is None
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["auth", "auth_manual"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth_manual"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "auth_manual"
    return result


async def test_manual_paste_creates_entry(
    hass: HomeAssistant, mock_client, mock_setup_entry
) -> None:
    """Pasting the msauth:// redirect completes a fresh setup."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]
    assert OAUTH2_HOSTS["MNAO"] in authorize_url

    with patch(_RESOLVE_EXTERNAL_DATA, return_value=_token()) as mock_resolve:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Mazda (dr•••@ex•••.com)"
    assert result["result"].unique_id == _SUB
    assert result["data"]["region"] == "MNAO"
    # A single-country region skips the locale step and stores its only pair
    assert result["data"]["country"] == "US"
    assert result["data"]["language"] == "en"
    # Push is on by default for a new entry
    assert result["result"].options == {"enable_push_notifications": True}
    # Same shape the OAuth callback view would have handed the flow
    external_data = mock_resolve.call_args.args[0]
    assert external_data["code"] == "auth-code"
    assert external_data["state"]["redirect_uri"] == MOBILE_REDIRECT_URI


def _schema_defaults(result: dict) -> dict:
    """Return ``{field: default}`` of a form's schema."""
    return {
        str(key): key.default() for key in result["data_schema"].schema
    }  # fmt: skip


@pytest.mark.parametrize(
    ("region", "suggested"),
    [
        # Europe asks for both, pre-selected from hass.config
        ("MME", {"country": "AT", "language": "de"}),
        # Canada has one country: the language only (de is not offered: en)
        ("MCI", {"language": "en"}),
    ],
)
async def test_locale_step_suggests_hass_config(
    hass: HomeAssistant, region: str, suggested: dict
) -> None:
    """Europe and Canada ask for the app's country and language, pre-filled."""
    hass.config.language = "de"
    hass.config.country = "AT"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"region": region}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "locale"
    assert _schema_defaults(result) == suggested


@pytest.mark.parametrize(
    ("region", "locale", "ui_locales", "country", "stored"),
    [
        (
            "MME",
            {"country": "BE", "language": "nl"},
            "nl-BE",
            "BE",
            {"country": "BE", "language": "nl"},
        ),
        # An English speaker in Germany: Europe's canonical English, German country
        (
            "MME",
            {"country": "DE", "language": "en"},
            "en-IE",
            "DE",
            {"country": "DE", "language": "en"},
        ),
        ("MCI", {"language": "fr"}, "fr-CA", "CA", {"country": "CA", "language": "fr"}),
    ],
)
async def test_locale_choice_signs_in_and_is_stored(
    hass: HomeAssistant,
    mock_client,
    mock_setup_entry,
    region: str,
    locale: dict,
    ui_locales: str,
    country: str,
    stored: dict,
) -> None:
    """The picked country and language reach B2C and are saved on the entry."""
    result = await _start_manual(hass, region, locale)
    authorize_url = result["description_placeholders"]["authorize_url"]
    query = URL(authorize_url).query
    assert (query["ui_locales"], query["country"]) == (ui_locales, country)

    with patch(_RESOLVE_EXTERNAL_DATA, return_value=_token()):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert {key: data[key] for key in stored} == stored


async def test_manual_reuses_authorize_url_after_error(hass: HomeAssistant) -> None:
    """A rejected paste re-shows the same authorize URL (same PKCE challenge)."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": "not a url"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_callback_url"}
    assert result["description_placeholders"]["authorize_url"] == authorize_url


async def test_manual_paste_rejects_authorization_error(hass: HomeAssistant) -> None:
    """B2C returning an error (e.g. cancelled sign-in) is reported on the form."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"callback_url": _callback_url(authorize_url, error="access_denied")},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "authorize_rejected"}


async def test_manual_paste_rejects_wrong_state(hass: HomeAssistant) -> None:
    """A URL from another sign-in attempt is rejected instead of exchanged."""
    result = await _start_manual(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "callback_url": str(
                URL(MOBILE_REDIRECT_URI).with_query(
                    {"state": "stale", "code": "auth-code"}
                )
            )
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "state_mismatch"}


async def test_manual_paste_rejects_missing_code(hass: HomeAssistant) -> None:
    """A URL without a code is rejected with a copy-the-address message."""
    result = await _start_manual(hass)
    authorize_url = result["description_placeholders"]["authorize_url"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback_url": _callback_url(authorize_url)}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_callback_url"}


async def test_reauth_manual_paste(hass: HomeAssistant, mock_setup_entry) -> None:
    """Reauth offers the same menu and completes through the manual path."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=_SUB,
        data={
            "auth_implementation": DOMAIN,
            "region": "MME",
            "country": "IE",
            "language": "en",
            "token": dict(TOKEN),
        },
        version=2,
        minor_version=6,
    )
    entry.add_to_hass(hass)

    result = await _start_reauth(hass, entry)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth_manual"}
    )
    authorize_url = result["description_placeholders"]["authorize_url"]
    assert OAUTH2_HOSTS["MME"] in authorize_url

    token = _token()
    with patch(_RESOLVE_EXTERNAL_DATA, return_value=token):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["token"]["access_token"] == token["access_token"]


async def test_reauth_with_other_account_aborts(
    hass: HomeAssistant, mock_setup_entry
) -> None:
    """Signing in as a different account during reauth leaves the entry untouched."""
    entry = _entry("MNAO")  # unique_id "sub-MNAO", not the token's sub
    entry.add_to_hass(hass)

    result = await _start_reauth(hass, entry)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth_manual"}
    )
    authorize_url = result["description_placeholders"]["authorize_url"]

    with patch(_RESOLVE_EXTERNAL_DATA, return_value=_token()):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert await _abort_text(hass, result)
    assert entry.unique_id == "sub-MNAO"
    assert entry.data["token"] == TOKEN
    mock_setup_entry.assert_not_called()


async def _finish_manual(
    hass: HomeAssistant, region: str = "MNAO", token: dict | None = None
) -> dict:
    """Run the manual sign-in through to the account lookups."""
    result = await _start_manual(hass, region)
    authorize_url = result["description_placeholders"]["authorize_url"]
    with patch(_RESOLVE_EXTERNAL_DATA, return_value=token or _token()):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"callback_url": _callback_url(authorize_url, code="auth-code")},
        )


async def test_same_account_twice_aborts(
    hass: HomeAssistant, mock_client, mock_setup_entry
) -> None:
    """A second setup of an account that already has an entry is refused."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=_SUB,
        data={"auth_implementation": DOMAIN, "region": "MNAO", "token": dict(TOKEN)},
        version=2,
        minor_version=5,
    ).add_to_hass(hass)

    result = await _finish_manual(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert await _abort_text(hass, result)
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    # Refused before any Mazda lookup
    mock_client.get_user_info.assert_not_awaited()


@pytest.mark.parametrize(
    "access_token",
    [
        pytest.param("not-a-jwt", id="undecodable"),
        pytest.param(
            jwt.encode({"name": "x"}, "test-signing-key-" * 2, algorithm="HS256"),
            id="no-sub",
        ),
        pytest.param(None, id="missing"),
    ],
)
async def test_token_without_account_id_aborts(
    hass: HomeAssistant, mock_client, mock_setup_entry, access_token
) -> None:
    """A token that does not name the account (JWT sub) aborts with oauth_error."""
    token = _token()
    if access_token is None:
        del token["access_token"]
    else:
        token["access_token"] = access_token

    result = await _finish_manual(hass, token=token)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_error"
    assert await _abort_text(hass, result)
    assert not hass.config_entries.async_entries(DOMAIN)
    mock_client.get_user_info.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (MazdaConnectionException("timeout"), "cannot_connect"),
        (Exception("unexpected"), "cannot_connect"),
        (MazdaTermsNotAcceptedException("400C01"), "terms_not_accepted"),
    ],
)
async def test_account_lookup_failure_aborts(
    hass: HomeAssistant, mock_client, mock_setup_entry, error, reason
) -> None:
    """A failed getUserInfo aborts instead of creating a title-only entry."""
    mock_client.get_user_info.side_effect = error

    result = await _finish_manual(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_account_lookups_share_one_client_on_ha_session(
    hass: HomeAssistant, mock_setup_entry
) -> None:
    """Outside NA both lookups use one client on HA's session, which stays open."""
    with patch("custom_components.mazda_cs.config_flow.MazdaAPI") as client_cls:
        client = client_cls.return_value
        client.get_user_info = AsyncMock(
            return_value={"userInfo": {}, "custId": "cust-1", "usherId": "usher-1"}
        )
        client.get_cv_user_ids = AsyncMock(
            return_value={"data": {"customerInfo": {"internalUserId": 42}}}
        )
        client.close = AsyncMock()

        result = await _finish_manual(hass, "MME")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Mazda ({_SUB[:8]})"
    assert result["data"]["conductor_customer_id"] == "cust-1"
    assert result["data"]["conductor_usher_id"] == "usher-1"
    assert result["data"]["conductor_internal_id"] == "42"
    client_cls.assert_called_once()
    assert client_cls.call_args.kwargs["websession"] is (
        aiohttp_client.async_get_clientsession(hass)
    )
    client.get_cv_user_ids.assert_awaited_once()
    client.close.assert_not_awaited()


async def test_title_falls_back_when_contact_address_is_not_an_email(
    hass: HomeAssistant, mock_client, mock_setup_entry
) -> None:
    """A contact address that cannot be masked never reaches the title."""
    mock_client.get_user_info = AsyncMock(
        return_value={"userInfo": {"contactMailAddress": "not-an-email"}}
    )

    result = await _finish_manual(hass)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Mazda ({_SUB[:8]})"


async def test_internal_id_failure_does_not_block_setup(
    hass: HomeAssistant, mock_client, mock_setup_entry
) -> None:
    """getCvUserIds is only needed for push, so its failure still creates the entry."""
    mock_client.get_cv_user_ids = AsyncMock(side_effect=MazdaConnectionException("x"))

    result = await _finish_manual(hass, "MME")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Mazda (dr•••@ex•••.com)"
    assert "conductor_internal_id" not in result["data"]


# ---------------------------------------------------------------------------
# Abort texts — a reason without a string shows up as its raw key.
# ---------------------------------------------------------------------------


async def _abort_text(hass: HomeAssistant, result: dict) -> str | None:
    """Return this integration's English text for an abort result."""
    strings = await async_get_translations(hass, "en", "config", {DOMAIN})
    return strings.get(f"component.{DOMAIN}.config.abort.{result['reason']}")


async def test_reconfigure_abort_has_a_text(
    hass: HomeAssistant, mock_setup_entry
) -> None:
    """Saving the push setting ends in a translated abort."""
    entry = _entry("MNAO")
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"enable_push_notifications": True}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert await _abort_text(hass, result) == "Reconfiguration was successful"


async def _start_reconfigure(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )


@pytest.mark.parametrize(
    ("region", "stored", "defaults"),
    [
        # Country and language rows come first, push last
        (
            "MME",
            {"country": "AT", "language": "de"},
            {"country": "AT", "language": "de", "enable_push_notifications": True},
        ),
        # Canada: the language only
        (
            "MCI",
            {"country": "CA", "language": "fr"},
            {"language": "fr", "enable_push_notifications": True},
        ),
        # No choice in the region: push only
        (
            "MNAO",
            {"country": "US", "language": "en"},
            {"enable_push_notifications": True},
        ),
    ],
)
async def test_reconfigure_shows_locale_above_push(
    hass: HomeAssistant, region: str, stored: dict, defaults: dict
) -> None:
    """Reconfigure offers the region's country and language rows above push."""
    hass.config.language = "en"
    hass.config.country = "DE"
    entry = _entry(region, **stored)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={"enable_push_notifications": True}
    )

    result = await _start_reconfigure(hass, entry)

    assert result["step_id"] == "reconfigure"
    defaults_shown = _schema_defaults(result)
    assert defaults_shown == defaults
    assert list(defaults_shown) == list(defaults)


async def test_reconfigure_offers_the_suggestion_for_an_invalid_stored_locale(
    hass: HomeAssistant,
) -> None:
    """Setup sends an invalid stored pair here, so the form opens on the suggestion."""
    hass.config.language = "de"
    hass.config.country = "AT"
    entry = _entry("MME", country="US", language="en")
    entry.add_to_hass(hass)

    result = await _start_reconfigure(hass, entry)

    assert result["step_id"] == "reconfigure"
    assert _schema_defaults(result) == {
        "country": "AT",
        "language": "de",
        "enable_push_notifications": False,
    }


async def test_reconfigure_repairs_a_single_country_region(
    hass: HomeAssistant, mock_setup_entry
) -> None:
    """Outside Europe and Canada, saving stores the region's only pair."""
    entry = _entry("MNAO", country="US", language="de")
    entry.add_to_hass(hass)

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"enable_push_notifications": True}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert (entry.data["country"], entry.data["language"]) == ("US", "en")


async def test_reconfigure_saves_locale_and_push(
    hass: HomeAssistant, mock_setup_entry
) -> None:
    """Saving stores the new country, language and push setting, then reloads."""
    entry = _entry("MME", country="AT", language="de")
    entry.add_to_hass(hass)

    result = await _start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"country": "BE", "language": "fr", "enable_push_notifications": False},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert (entry.data["country"], entry.data["language"]) == ("BE", "fr")
    assert entry.data["token"] == TOKEN
    assert entry.options == {"enable_push_notifications": False}
    mock_setup_entry.assert_called()


async def test_rejected_sign_in_abort_has_a_text(hass: HomeAssistant) -> None:
    """A sign-in error forwarded by the browser extension ends in a translated abort."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"region": "MNAO"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "auth"}
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP

    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"state": {}, "error": "access_denied"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "user_rejected_authorize"
    text = await _abort_text(hass, result)
    assert text.format(**result["description_placeholders"]) == (
        "Account linking rejected: access_denied"
    )
