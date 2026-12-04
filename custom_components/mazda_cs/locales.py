"""Locale resolution for Mazda Connected Services.

Azure AD B2C's sign-in journey consumes locale and country as input claims on the
authorize request. The MyMazda app derives them from the country/language pair the
user picks on first launch, which it resolves against a table bundled in the APK
(``assets/appdata/getCountryAndLocale.json``). Two distinct values come out of that
table and they are *not* interchangeable:

``locale``
    Mechanically ``<language>-<SELECTED COUNTRY>`` (``en-DE`` for an English-speaking
    user in Germany). Source of the ``country`` authorize param and of the ``locale``
    and ``language`` API headers.

``isoLocale``
    The canonical content tag for that language in that market — ``en-IE`` in most of
    Europe but ``en-GB`` in the UK, ``de-DE``/``de-CH``/``de-AT`` for German. Sent as
    ``ui_locales``.

The app asks for country and language on first launch, and the vehicle's VIN has to
come from the selected country of residence. Regions offering a choice (Europe and
Canada) therefore ask the user, using the options below. ``hass.config`` only seeds
the suggested defaults. Whatever the input, the resolver falls back to the region
default in ``REGION_CONFIG`` whenever it does not yield a combination Mazda actually
offers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_COUNTRY, CONF_LANGUAGE, CONF_REGION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .pymazda.connection import REGION_CONFIG

# Repairs issue asking an entry created before the choice existed to confirm the
# country and language stored for it.
# Chore:remove confirm-locale repair in June 2027 or later:
# this constant and the confirm-locale helpers below; see repairs.py for the plan.
ISSUE_CONFIRM_LOCALE = "confirm_locale"

# MME markets and their display names, in the app's order, from
# assets/appdata/getCountryAndLocale.json (identical in MyMazda 9.5.0 and 10.1.0).
MME_COUNTRY_NAMES = {
    "BE": "België / Belgique",
    "BA": "Bosna i Hercegovina",
    "BG": "България",
    "MK": "Северна Македонија",
    "CZ": "Česká republika",
    "ME": "Crna Gora",
    "CY": "Cyprus/Κύπρος",
    "DK": "Danmark",
    "DE": "Deutschland",
    "EE": "Eesti",
    "GR": "Ελλάδα",
    "ES": "España",
    "FR": "France",
    "LI": "Fürstentum Liechtenstein",
    "FO": "Føroyar",
    "HR": "Hrvatska",
    "IE": "Ireland",
    "IS": "Ísland",
    "IT": "Italia",
    "XK": "Kosova",
    "LV": "Latvija",
    "LT": "Lietuva",
    "LU": "Luxembourg",
    "HU": "Magyarország",
    "MT": "Malta",
    "NL": "Nederland",
    "NO": "Norge",
    "AT": "Österreich",
    "PL": "Polska",
    "PT": "Portugal",
    "AD": "Principat d'Andorra",
    "MC": "Principauté de Monaco",
    "SM": "Repubblica di San Marino",
    "MD": "Republica Moldova",
    "RO": "România",
    "AL": "Shqipëri",
    "SI": "Slovenija",
    "SK": "Slovensko",
    "RS": "Srbija",
    "CH": "Suisse / Schweiz / Svizzera",
    "FI": "Suomi",
    "SE": "Sverige",
    "GB": "United Kingdom",
}
MME_COUNTRIES = frozenset(MME_COUNTRY_NAMES)

# Display names of the single-country regions, from the same table.
SINGLE_COUNTRY_NAMES = {
    "MNAO": "United States",
    "MCI": "Canada",
    "MJO": "日本",
    "MA": "Australia",
}

# Language subtag -> isoLocale used in most MME markets.
MME_ISO_LOCALES = {
    "bg": "bg-BG",
    "cs": "cs-CZ",
    "da": "da-DK",
    "de": "de-DE",
    "el": "el-GR",
    "en": "en-IE",
    "es": "es-ES",
    "et": "et-EE",
    "fi": "fi-FI",
    "fr": "fr-FR",
    "hr": "hr-HR",
    "hu": "hu-HU",
    "it": "it-IT",
    "lt": "lt-LT",
    "lv": "lv-LV",
    "nb": "nb-NO",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "pt": "pt-PT",
    "ro": "ro-RO",
    "sk": "sk-SK",
    "sl": "sl-SI",
    "sr": "sr-RS",
    "sv": "sv-SE",
}

# The markets Mazda serves German through its "DM" distributor take de-CH, not de-DE.
_DE_CH_MARKETS = (
    "AL", "BA", "BG", "CH", "CY", "FO", "GR", "LI", "MD", "ME", "MK", "MT", "RS", "XK",
)  # fmt: skip

# (language, country) pairs where the market overrides the canonical isoLocale.
MME_ISO_OVERRIDES = {
    **{("de", country): "de-CH" for country in _DE_CH_MARKETS},
    ("de", "AT"): "de-AT",
    ("en", "GB"): "en-GB",
    ("fr", "BE"): "fr-BE",
    ("fr", "LU"): "fr-BE",
    ("fr", "CH"): "fr-CH",
    ("it", "CH"): "it-CH",
    ("nl", "BE"): "nl-BE",
    ("sr", "ME"): "sr-ME",
}

# Language display names, in the app's order. Every MME market offers all of them.
LANGUAGE_NAMES = {
    "bg": "български",
    "cs": "Čeština",
    "da": "Dansk",
    "de": "Deutsch",
    "et": "Eesti",
    "el": "Ελληνικά",
    "en": "English",
    "es": "Español",
    "fr": "Français",
    "hr": "Hrvatski",
    "it": "Italiano",
    "lv": "Latviešu valoda",
    "lt": "Lietuvių kalba",
    "hu": "Magyar",
    "nl": "Nederlands",
    "nb": "Norsk bokmål",
    "pl": "Polski",
    "pt": "Português",
    "ro": "Română",
    "sk": "Slovenčina",
    "sl": "Slovenščina",
    "sr": "Srpski jezik",
    "fi": "Suomi",
    "sv": "Svenska",
    "ja": "日本語",
}
# The app labels Dutch "Vlaams" for Belgium only.
LANGUAGE_NAME_OVERRIDES = {("nl", "BE"): "Vlaams"}

# Regions whose users choose a country and/or language. Every other region offers a
# single country with a single language.
CHOICE_REGIONS = frozenset({"MME", "MCI"})
MCI_LANGUAGES = ("en", "fr")

# ui_locales only — B2C wants the script-qualified Serbian forms (AuthParams.b()).
UI_LOCALE_ALIASES = {"sr-RS": "sr-Latn-RS", "sr-ME": "sr-Latn-ME"}


@dataclass(frozen=True)
class ResolvedLocale:
    """The locale values one config entry sends to Mazda."""

    locale: str
    """``<language>-<COUNTRY>`` — API ``locale`` header and Conductor ``locale``."""

    ui_locale: str
    """Canonical market tag, Serbian script-qualified — ``ui_locales`` and the attach
    body's ``locale`` (the app sends the same aliased isoLocale to both)."""

    @property
    def country(self) -> str:
        """ISO country — authorize ``country`` and ``default_international_phone_code``,
        and the attach body's ``country``."""
        return self.locale.split("-")[1]

    @property
    def region_header(self) -> str:
        """API ``region`` header — the app sends the selected country, lower-cased."""
        return self.country.lower()

    @property
    def language(self) -> str:
        """Language subtag — Conductor ``language`` (ConductorConfig.t() in the APK
        derives it the same way, from the first subtag of ``locale``)."""
        return self.locale.split("-")[0]


def _language_subtag(language: str | None) -> str | None:
    """Return the first subtag of a language code ("pt-BR" -> "pt")."""
    return language.split("-")[0].lower() if language else None


def resolve_locale(
    region: str,
    language: str | None = None,
    country: str | None = None,
) -> ResolvedLocale:
    """Resolve the locale for a region, falling back to the region default.

    ``language`` and ``country`` are the user's choice, or ``hass.config`` values when
    suggesting defaults; any language tag resolves by its first subtag.
    """
    default = REGION_CONFIG[region]["locale"]
    language = _language_subtag(language)

    if region == "MME":
        if language not in MME_ISO_LOCALES:
            language = default.split("-")[0]
        country = (country or "").upper()
        if country not in MME_COUNTRIES:
            # No usable country: fall back to the canonical market for the language
            # (it -> IT, fr -> FR) rather than defaulting to IE.
            country = MME_ISO_LOCALES[language].split("-")[1]
        locale = f"{language}-{country}"
        iso_locale = MME_ISO_OVERRIDES.get(
            (language, country), MME_ISO_LOCALES[language]
        )
    elif region == "MCI" and language == "fr":
        # Canada's only departure from the en-CA default; locale == isoLocale there.
        locale = iso_locale = "fr-CA"
    else:
        # MNAO / MJO / MA each offer a single country with a single language.
        locale = iso_locale = default

    return ResolvedLocale(locale, UI_LOCALE_ALIASES.get(iso_locale, iso_locale))


def suggested_locale(hass: HomeAssistant, region: str) -> ResolvedLocale:
    """Suggest a country and language from ``hass.config``, valid for the region.

    Only a default for the user to confirm: the setup form pre-selects it.
    """
    return resolve_locale(region, hass.config.language, hass.config.country)


def configured_locale(
    hass: HomeAssistant, region: str, data: Mapping[str, Any]
) -> ResolvedLocale:
    """Resolve the country and language stored in ``data`` (an entry's data).

    Entries created before the choice existed store neither; they keep the suggested
    values until the user confirms a choice.
    """
    if data.get(CONF_COUNTRY):
        return resolve_locale(region, data.get(CONF_LANGUAGE), data[CONF_COUNTRY])
    return suggested_locale(hass, region)


def country_options(region: str) -> dict[str, str]:
    """Return ``{country code: display name}`` for a region, in the app's order."""
    if region == "MME":
        return dict(MME_COUNTRY_NAMES)
    return {resolve_locale(region).country: SINGLE_COUNTRY_NAMES[region]}


def language_options(region: str, country: str | None = None) -> dict[str, str]:
    """Return ``{language subtag: display name}`` offered in a region's country."""
    if region == "MME":
        country = (country or "").upper()
        return {
            language: LANGUAGE_NAME_OVERRIDES.get((language, country), name)
            for language, name in LANGUAGE_NAMES.items()
            if language in MME_ISO_LOCALES
        }
    if region == "MCI":
        return {language: LANGUAGE_NAMES[language] for language in MCI_LANGUAGES}
    language = resolve_locale(region).language
    return {language: LANGUAGE_NAMES[language]}


def locale_placeholders(region: str, locale: ResolvedLocale) -> dict[str, str]:
    """Display names of a locale's country and language, as the app shows them."""
    return {
        CONF_COUNTRY: country_options(region)[locale.country],
        CONF_LANGUAGE: language_options(region, locale.country)[locale.language],
    }


def confirm_locale_issue_id(entry_id: str) -> str:
    """Issue id of an entry's confirm-locale repair."""
    return f"{ISSUE_CONFIRM_LOCALE}_{entry_id}"


def async_create_confirm_locale_issue(
    hass: HomeAssistant, entry: ConfigEntry, locale: ResolvedLocale
) -> None:
    """Ask the user to confirm the country and language stored for ``entry``.

    Persistent: it is raised once, by the migration, and must survive restarts
    until the user confirms a choice.
    """
    region = entry.data[CONF_REGION]
    ir.async_create_issue(
        hass,
        DOMAIN,
        confirm_locale_issue_id(entry.entry_id),
        data={"entry_id": entry.entry_id},
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_CONFIRM_LOCALE,
        translation_placeholders={
            "title": entry.title,
            **locale_placeholders(region, locale),
        },
    )


def async_delete_confirm_locale_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Resolve an entry's confirm-locale repair, if raised."""
    ir.async_delete_issue(hass, DOMAIN, confirm_locale_issue_id(entry_id))
