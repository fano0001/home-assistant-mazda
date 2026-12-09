"""Tests for the country and language tables in ``locales``.

Azure AD B2C's sign-in journey feeds ``ui_locales`` and ``country`` into the
``OtpFunc-SendCode`` claims exchange, so a value Mazda does not recognise surfaces as
an opaque ``InternalServerError`` on the verification-code page rather than as a
validation error. The expectations below are transcribed from
``assets/appdata/getCountryAndLocale.json`` (identical in MyMazda 9.5.0 and
10.1.0): every ``locale`` this module can emit has to be a pair the app offers.

Note the two values are distinct in Europe — an English-speaking user in Germany gets
``ui_locales=en-IE`` (the market's canonical English tag) but ``country=DE``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.mazda_cs.locales import (
    CHOICE_REGIONS,
    MME_COUNTRY_NAMES,
    MME_ISO_LOCALES,
    MME_ISO_OVERRIDES,
    UI_LOCALE_ALIASES,
    configured_locale,
    country_options,
    language_options,
    resolve_locale,
    suggested_locale,
)
from custom_components.mazda_cs.oauth import MazdaOAuth2Implementation
from custom_components.mazda_cs.pymazda.client import Client
from custom_components.mazda_cs.pymazda.connection import REGION_CONFIG, Connection

# (region, language, country, ui_locales, locale)
RESOLUTIONS = [
    # Single-country regions
    ("MNAO", "en", "US", "en-US", "en-US"),
    ("MJO", "ja", "JP", "ja-JP", "ja-JP"),
    ("MA", "en", "AU", "en-AU", "en-AU"),
    # Canada: English or French
    ("MCI", "en", "CA", "en-CA", "en-CA"),
    ("MCI", "fr", "CA", "fr-CA", "fr-CA"),
    # Europe: ui_locales is the market's canonical tag, country is where you are.
    ("MME", "de", "DE", "de-DE", "de-DE"),
    ("MME", "en", "DE", "en-IE", "en-DE"),
    ("MME", "nl", "NL", "nl-NL", "nl-NL"),
    ("MME", "en", "GB", "en-GB", "en-GB"),
    ("MME", "de", "GB", "de-DE", "de-GB"),
    # ...including the market overrides and the Serbian script forms.
    ("MME", "de", "CH", "de-CH", "de-CH"),
    ("MME", "de", "AT", "de-AT", "de-AT"),
    ("MME", "de", "RS", "de-CH", "de-RS"),
    ("MME", "fr", "BE", "fr-BE", "fr-BE"),
    ("MME", "fr", "LU", "fr-BE", "fr-LU"),
    ("MME", "fr", "CH", "fr-CH", "fr-CH"),
    ("MME", "fr", "FR", "fr-FR", "fr-FR"),
    ("MME", "it", "CH", "it-CH", "it-CH"),
    ("MME", "nl", "BE", "nl-BE", "nl-BE"),
    ("MME", "sr", "RS", "sr-Latn-RS", "sr-RS"),
    ("MME", "sr", "ME", "sr-Latn-ME", "sr-ME"),
]


@pytest.mark.parametrize(
    ("region", "language", "country", "ui_locale", "locale"), RESOLUTIONS
)
def test_resolve_locale(region, language, country, ui_locale, locale):
    """Each offered (region, language, country) resolves to the app's tags."""
    resolved = resolve_locale(region, language, country)

    assert resolved.ui_locale == ui_locale
    assert resolved.country == country
    assert resolved.locale == locale


@pytest.mark.parametrize(
    ("region", "language", "country"),
    [
        ("MNAO", "de", "US"),  # language the region does not offer
        ("MNAO", "en", "CA"),  # country the region does not serve
        ("MCI", "de", "CA"),
        ("MME", "ja", "DE"),
        ("MME", "de", "US"),
        ("MME", "pt-BR", "PT"),  # a full tag is not a picker value
        ("MME", "de", "de"),
    ],
)
def test_resolve_locale_rejects_pairs_not_offered(region, language, country):
    """Only the picker's values resolve; anything else is a bug, not a default."""
    with pytest.raises(ValueError, match="does not offer"):
        resolve_locale(region, language, country)


def _hass(language: str | None, country: str | None) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(language=language, country=country))


# (region, hass.config.language, hass.config.country, ui_locales, country)
SUGGESTIONS = [
    # A usable hass.config is taken as is.
    ("MME", "de", "AT", "de-AT", "AT"),
    ("MCI", "fr", "CA", "fr-CA", "CA"),
    # HA's language tags count by their first subtag, in any case.
    ("MCI", "fr-CA", "CA", "fr-CA", "CA"),
    ("MME", "pt-BR", "PT", "pt-PT", "PT"),
    ("MME", "sr-Latn", "RS", "sr-Latn-RS", "RS"),
    ("MME", "DE", "de", "de-DE", "DE"),
    # Nothing configured at all — HA can report either field as None.
    ("MME", None, None, "en-IE", "IE"),
    ("MME", "de", None, "de-DE", "DE"),
    ("MME", None, "DE", "en-IE", "DE"),
    ("MME", "", "", "en-IE", "IE"),
    ("MCI", None, None, "en-CA", "CA"),
    ("MNAO", None, None, "en-US", "US"),
    # An unusable country falls back to the language's canonical market, not to the
    # region default — an Italian with no HA country is suggested IT.
    ("MME", "it", None, "it-IT", "IT"),
    ("MME", "fr", None, "fr-FR", "FR"),
    ("MME", "nl", None, "nl-NL", "NL"),
    # A country or language the region does not offer falls back on its own.
    ("MME", "de", "US", "de-DE", "DE"),
    ("MME", "ja", "DE", "en-IE", "DE"),
    ("MME", "ja", "US", "en-IE", "IE"),
    ("MCI", "de", "CA", "en-CA", "CA"),
    ("MNAO", "de", "DE", "en-US", "US"),
]


@pytest.mark.parametrize(
    ("region", "language", "country", "ui_locale", "expected_country"), SUGGESTIONS
)
def test_suggested_locale(region, language, country, ui_locale, expected_country):
    """hass.config is turned into a pair the region offers."""
    resolved = suggested_locale(_hass(language, country), region)

    assert resolved.ui_locale == ui_locale
    assert resolved.country == expected_country


@pytest.mark.parametrize("region", sorted(REGION_CONFIG))
def test_every_region_suggests_without_hass_config(region):
    """No region may raise when hass.config carries neither language nor country."""
    resolved = suggested_locale(_hass(None, None), region)

    assert resolved.locale == REGION_CONFIG[region]["locale"]
    assert resolved.ui_locale == REGION_CONFIG[region]["locale"]


def test_mme_overrides_stay_within_the_known_tables():
    """Guard the hand-transcribed MME tables against typos."""
    for language, country in MME_ISO_OVERRIDES:
        assert language in MME_ISO_LOCALES
        assert country in MME_COUNTRY_NAMES


def test_mme_covers_every_language_and_market():
    """No MME language/market pair is rejected or resolves outside the known tags."""
    known = set(MME_ISO_LOCALES.values()) | set(MME_ISO_OVERRIDES.values())
    known |= set(UI_LOCALE_ALIASES.values())

    for language in MME_ISO_LOCALES:
        for country in MME_COUNTRY_NAMES:
            resolved = resolve_locale("MME", language, country)

            assert resolved.locale == f"{language}-{country}"
            assert resolved.ui_locale in known


def test_options_offer_exactly_the_apps_pairs():
    """The pickers offer the app's 1037 pairs, and each resolves to itself.

    1032 MME pairs (43 markets x 24 languages), two for Canada, one each elsewhere.
    """
    pairs = 0
    for region in REGION_CONFIG:
        for country in country_options(region):
            for language in language_options(region, country):
                resolved = resolve_locale(region, language, country)

                assert resolved.locale == f"{language}-{country}"
                pairs += 1

    assert pairs == 1037


@pytest.mark.parametrize("region", sorted(REGION_CONFIG))
def test_only_choice_regions_offer_a_choice(region):
    """Regions outside CHOICE_REGIONS offer a single country and language."""
    pairs = sum(
        len(language_options(region, country)) for country in country_options(region)
    )

    assert (pairs > 1) == (region in CHOICE_REGIONS)


def test_option_labels_follow_the_app():
    """Display names come from the app's table, Belgium's "Vlaams" included."""
    assert country_options("MME")["AT"] == "Österreich"
    assert language_options("MME", "NL")["nl"] == "Nederlands"
    assert language_options("MME", "BE")["nl"] == "Vlaams"
    assert language_options("MCI") == {"en": "English", "fr": "Français"}
    assert country_options("MJO") == {"JP": "日本"}


@pytest.mark.parametrize(
    ("region", "language", "country", "header"),
    [
        ("MNAO", "en", "US", "us"),
        ("MCI", "fr", "CA", "ca"),
        ("MJO", "ja", "JP", "jp"),
        ("MA", "en", "AU", "au"),
        ("MME", "de", "AT", "at"),
        ("MME", "en", "GB", "gb"),
    ],
)
def test_region_header_is_the_selected_country(region, language, country, header):
    """The app sends the selected country, lower-cased, as the ``region`` header."""
    locale = resolve_locale(region, language, country).locale
    conn = Connection(
        "test-sub", region, AsyncMock(), websession=AsyncMock(), locale=locale
    )

    assert conn.region_header == header


@pytest.mark.parametrize("region", ["MNAO", "MCI", "MJO", "MA"])
def test_region_header_matches_current_non_eu_value(region):
    """Outside Europe the selected country equals the static fallback header."""
    locale = suggested_locale(_hass(None, None), region).locale
    conn = Connection(
        "test-sub", region, AsyncMock(), websession=AsyncMock(), locale=locale
    )

    assert conn.region_header == REGION_CONFIG[region]["region_header"]


# --- Where the chosen locale is sent -------------------------------------------------


def test_configured_locale_reads_the_stored_choice():
    """An entry's stored country and language are all that is used."""
    data = {"region": "MME", "country": "AT", "language": "de"}

    assert configured_locale("MME", data).locale == "de-AT"


@pytest.mark.parametrize("legacy", [False, True])
def test_connection_headers_follow_the_chosen_locale(legacy):
    """Both the MC and the Kintaro connection send the chosen locale, as the app does."""
    conn = Connection(
        "test-sub", "MME", AsyncMock(), websession=AsyncMock(), legacy=legacy,
        locale="de-AT",
    )  # fmt: skip

    assert (conn.region_header, conn.locale, conn.language) == ("at", "de-AT", "de")


@pytest.mark.parametrize("region", sorted(REGION_CONFIG))
def test_connection_headers_default_to_region_config(region):
    """Without a locale, the headers stay at their REGION_CONFIG values."""
    conn = Connection("test-sub", region, AsyncMock(), websession=AsyncMock())

    assert conn.region_header == REGION_CONFIG[region]["region_header"]
    assert conn.locale == REGION_CONFIG[region]["locale"]


@pytest.mark.parametrize(
    ("region", "locale", "iso_locale", "sent"),
    [
        # attach sends the market's isoLocale (Serbian script-qualified) and the
        # selected country.
        ("MME", "de-AT", "de-AT", ("de-AT", "AT")),
        ("MME", "en-DE", "en-IE", ("en-IE", "DE")),
        ("MME", "sr-ME", "sr-Latn-ME", ("sr-Latn-ME", "ME")),
        ("MCI", "fr-CA", "fr-CA", ("fr-CA", "CA")),
        ("MNAO", None, None, ("en-US", "US")),
    ],
)
async def test_attach_sends_the_chosen_locale(region, locale, iso_locale, sent):
    """attach carries the same locale and country the app sends."""
    client = Client(
        "test-sub", region, AsyncMock(), websession=AsyncMock(),
        locale=locale, iso_locale=iso_locale,
    )  # fmt: skip
    client.controller = AsyncMock()
    client.controller.attach.return_value = {}

    await client.attach()

    client.controller.attach.assert_awaited_once_with(*sent, fcm_token=None)


async def test_authorize_request_uses_the_chosen_locale(hass: HomeAssistant):
    """The sign-in request carries the chosen locale rather than hass.config's."""
    hass.config.language = "en"
    hass.config.country = "DE"
    chosen = resolve_locale("MME", "de", "AT")

    data = MazdaOAuth2Implementation(hass, "MME", chosen).extra_authorize_data

    assert (data["ui_locales"], data["country"]) == ("de-AT", "AT")
