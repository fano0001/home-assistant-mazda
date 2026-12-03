"""Tests for ``locales.resolve_locale``.

Azure AD B2C's sign-in journey feeds ``ui_locales`` and ``country`` into the
``OtpFunc-SendCode`` claims exchange, so a value Mazda does not recognise surfaces as
an opaque ``InternalServerError`` on the verification-code page rather than as a
validation error. The expectations below are transcribed from
``assets/appdata/getCountryAndLocale.json`` (identical in MyMazda 9.5.0 and 10.1.0): every ``locale`` this
resolver can emit has to be a pair the app itself offers.

Note the two values are distinct in Europe — an English-speaking user in Germany gets
``ui_locales=en-IE`` (the market's canonical English tag) but ``country=DE``.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.mazda_cs.locales import (
    CHOICE_REGIONS,
    MME_COUNTRIES,
    MME_ISO_LOCALES,
    MME_ISO_OVERRIDES,
    UI_LOCALE_ALIASES,
    configured_locale,
    country_options,
    language_options,
    resolve_locale,
)
from custom_components.mazda_cs.oauth import MazdaOAuth2Implementation
from custom_components.mazda_cs.pymazda.client import Client
from custom_components.mazda_cs.pymazda.connection import REGION_CONFIG, Connection

# (region, hass.config.language, hass.config.country, ui_locales, country, locale)
RESOLUTIONS = [
    # Single-country regions: no user input can move them off the default.
    ("MNAO", "en", "US", "en-US", "US", "en-US"),
    ("MNAO", "de", "DE", "en-US", "US", "en-US"),
    ("MJO", "ja", "JP", "ja-JP", "JP", "ja-JP"),
    ("MA", "en", "AU", "en-AU", "AU", "en-AU"),
    # Canada: French is the only departure from the en-CA default.
    ("MCI", "fr", "CA", "fr-CA", "CA", "fr-CA"),
    ("MCI", "fr-CA", "CA", "fr-CA", "CA", "fr-CA"),
    ("MCI", "en", "CA", "en-CA", "CA", "en-CA"),
    ("MCI", "de", "CA", "en-CA", "CA", "en-CA"),
    # Europe: ui_locales is the market's canonical tag, country is where you are.
    ("MME", "de", "DE", "de-DE", "DE", "de-DE"),
    ("MME", "en", "DE", "en-IE", "DE", "en-DE"),
    ("MME", "nl", "NL", "nl-NL", "NL", "nl-NL"),
    ("MME", "en", "GB", "en-GB", "GB", "en-GB"),
    ("MME", "de", "GB", "de-DE", "GB", "de-GB"),
    # ...including the market overrides.
    ("MME", "de", "CH", "de-CH", "CH", "de-CH"),
    ("MME", "de", "AT", "de-AT", "AT", "de-AT"),
    ("MME", "de", "RS", "de-CH", "RS", "de-RS"),
    ("MME", "fr", "BE", "fr-BE", "BE", "fr-BE"),
    ("MME", "fr", "LU", "fr-BE", "LU", "fr-LU"),
    ("MME", "fr", "CH", "fr-CH", "CH", "fr-CH"),
    ("MME", "fr", "FR", "fr-FR", "FR", "fr-FR"),
    ("MME", "it", "CH", "it-CH", "CH", "it-CH"),
    ("MME", "nl", "BE", "nl-BE", "BE", "nl-BE"),
    # A language HA carries a region or script on still resolves by its subtag.
    ("MME", "pt-BR", "PT", "pt-PT", "PT", "pt-PT"),
    ("MME", "sr-Latn", "RS", "sr-Latn-RS", "RS", "sr-RS"),
    ("MME", "sr", "ME", "sr-Latn-ME", "ME", "sr-ME"),
    ("MME", "DE", "de", "de-DE", "DE", "de-DE"),
]


@pytest.mark.parametrize(
    ("region", "language", "country", "ui_locale", "expected_country", "locale"),
    RESOLUTIONS,
)
def test_resolve_locale(region, language, country, ui_locale, expected_country, locale):
    """Each (region, language, country) resolves to the tags the app would send."""
    resolved = resolve_locale(region, language, country)

    assert resolved.ui_locale == ui_locale
    assert resolved.country == expected_country
    assert resolved.locale == locale


# (region, hass.config.language, hass.config.country, ui_locales, country)
FALLBACKS = [
    # Nothing configured at all — HA can report either field as None.
    ("MME", None, None, "en-IE", "IE"),
    ("MME", "de", None, "de-DE", "DE"),
    ("MME", None, "DE", "en-IE", "DE"),
    ("MME", "", "", "en-IE", "IE"),
    # An unusable country falls back to the language's canonical market, not to the
    # region default — an Italian with no HA country still gets country=IT.
    ("MME", "it", None, "it-IT", "IT"),
    ("MME", "fr", None, "fr-FR", "FR"),
    ("MME", "nl", None, "nl-NL", "NL"),
    # A country Mazda does not serve from this region, and a language it does not
    # offer, each fall back independently rather than composing a bogus pair.
    ("MME", "de", "US", "de-DE", "DE"),
    ("MME", "ja", "DE", "en-IE", "DE"),
    ("MME", "ja", "US", "en-IE", "IE"),
    ("MCI", None, None, "en-CA", "CA"),
    ("MNAO", None, None, "en-US", "US"),
]


@pytest.mark.parametrize(
    ("region", "language", "country", "ui_locale", "expected_country"), FALLBACKS
)
def test_resolve_locale_falls_back(
    region, language, country, ui_locale, expected_country
):
    """Missing or unsupported input falls back to the region default per field."""
    resolved = resolve_locale(region, language, country)

    assert resolved.ui_locale == ui_locale
    assert resolved.country == expected_country


@pytest.mark.parametrize("region", sorted(REGION_CONFIG))
def test_every_region_resolves_without_hass_config(region):
    """No region may raise when hass.config carries neither language nor country."""
    resolved = resolve_locale(region)

    assert resolved.locale == REGION_CONFIG[region]["locale"]
    assert resolved.ui_locale == REGION_CONFIG[region]["locale"]


def test_mme_overrides_stay_within_the_known_tables():
    """Guard the hand-transcribed MME tables against typos."""
    for language, country in MME_ISO_OVERRIDES:
        assert language in MME_ISO_LOCALES
        assert country in MME_COUNTRIES


def test_mme_covers_every_language_and_market():
    """No MME language/market pair is rejected or resolves outside the known tags."""
    known = set(MME_ISO_LOCALES.values()) | set(MME_ISO_OVERRIDES.values())
    known |= set(UI_LOCALE_ALIASES.values())

    for language in MME_ISO_LOCALES:
        for country in MME_COUNTRIES:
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
        ("MNAO", None, None, "us"),
        ("MCI", "fr", "CA", "ca"),
        ("MJO", None, None, "jp"),
        ("MA", None, None, "au"),
        ("MME", "de", "AT", "at"),
        ("MME", "en", "GB", "gb"),
    ],
)
def test_region_header_is_the_selected_country(region, language, country, header):
    """The app sends the selected country, lower-cased, as the ``region`` header."""
    assert resolve_locale(region, language, country).region_header == header


@pytest.mark.parametrize("region", ["MNAO", "MCI", "MJO", "MA"])
def test_region_header_matches_current_non_eu_value(region):
    """Outside Europe the selected country equals today's static header."""
    assert (
        resolve_locale(region).region_header == REGION_CONFIG[region]["region_header"]
    )


# --- Where the chosen locale is sent -------------------------------------------------

HASS_CONFIG = SimpleNamespace(config=SimpleNamespace(language="en", country="DE"))


@pytest.mark.parametrize(
    ("data", "locale"),
    [
        ({"country": "AT", "language": "de"}, "de-AT"),
        # Entries created before the choice existed infer from hass.config.
        ({}, "en-DE"),
        ({"country": "", "language": ""}, "en-DE"),
    ],
)
def test_configured_locale_prefers_the_stored_choice(data, locale):
    """A stored country and language win; without one, hass.config is used."""
    assert configured_locale(HASS_CONFIG, "MME", data).locale == locale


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
    inferred = MazdaOAuth2Implementation(hass, "MME").extra_authorize_data

    assert (data["ui_locales"], data["country"]) == ("de-AT", "AT")
    assert (inferred["ui_locales"], inferred["country"]) == ("en-IE", "DE")
