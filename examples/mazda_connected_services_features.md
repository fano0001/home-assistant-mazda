# Mazda Connected Services Features

Which Connected Services features each vehicle supports in the US, based on Mazda's availability chart (updated February 19, 2026) with corrections from owners. Other regions may differ.

The integration uses the same services as the MyMazda app: if your vehicle or plan doesn't offer a feature in the app, it won't work in Home Assistant either.

## Features by vehicle

For the entities each feature creates in Home Assistant, see the [entities list](mazda_cs_entities_list.md).

| Feature | Mazda3<br>2019–25 | CX-30<br>2020–25 | CX-5<br>2021–25 | CX-5<br>2026 | CX-50<br>2023–25 | CX-70<br>2025 | CX-90<br>2024–25 | MX-5<br>2024–25 |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| Remote lock / unlock | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Remote engine start / stop¹ | ✓ | ✓ | ✓ | ✓ | ✓ | MHEV | MHEV | ✓ |
| Remote charge start / stop, remote climate | ✗ | ✗ | ✗ | ✗ | ✗ | PHEV | PHEV | ✗ |
| Vehicle status | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Vehicle finder | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Send-to-car navigation | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Vehicle health report | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Notifications and alerts | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Guest driver alert | ✓² | ✗ | ✗ | ✓ | ✗ | ✓ | ✓ | ✗ |
| Remote security alert | ✗ | ✗ | ✗ | ✗ | ✗ | ✓ | ✓ | ✗ |
| Private eCall, stolen vehicle assistance | ✗ | ✗ | ✗ | ✓ | ✗ | ✗ | ✗ | ✗ |
| Google built-in | ✗ | ✗ | ✗ | ✓³ | ✗ | ✗ | ✗ | ✗ |

MHEV / PHEV: only that powertrain has the feature. PHEVs have remote charge start / stop instead of remote engine start / stop.

1. Automatic transmission only.
2. Mazda's chart marks guest driver alert unavailable on the Mazda3, but a 2024 Mazda3 supports it, and Mazda's own plan description includes it in Preferred. The ✗ for other models may be wrong too.
3. Premium plan only.

## Plans

| Plan | Includes | Price |
|---|---|---|
| Basic (2026 CX-5 only) | Vehicle health report | Up to 9 years free after the trial |
| Preferred | Everything except Google built-in | $10 / month |
| Premium (2026 CX-5 only) | Preferred + Google built-in | $15 / month |

New vehicles come with a free Preferred trial: 3 years for model years 2019–2024 and the 2025 CX-70, 1 year for later models. The 2026 CX-5 gets 1 year of Premium instead, then Basic.
