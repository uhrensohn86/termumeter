# TermuMeter hardware test matrix

This document tracks electricity meters and optical read heads that have been tested with real hardware during TermuMeter development.

The matrix is intentionally conservative: a successful test applies to the tested hardware, firmware, utility configuration and optical interface. It does not guarantee identical behavior for every unit of the same model or family.

## Summary

- 19 tested meter models/families
- 12 with successful IEC 62056-21 communication
- 10 with successful SML communication
- 3 tested successfully with both protocols
- FTDI-based USB infrared read head tested successfully

## Electricity meters

| Manufacturer | Meter / family | IEC 62056-21 | SML | Validation / notes |
|---|---|:---:|:---:|---|
| ZPA | ZE311 | Yes | — | Tested with real hardware |
| ABB | A1500 | Yes | — | Tested with real hardware |
| ZPA | GS303 | Yes | Yes | Both protocols tested; recent IEC fallback/BCC/save regression passed |
| EFR | SGM-DD | Yes | Yes | Both protocols tested; three-phase meter; observed IEC STX-less variant supported |
| EMH | eBZ D-W2E8 | — | Yes | Tested with real hardware |
| Sagemcom | SMARTY BZ-PLUS family* | Yes | Yes | Reduced and extended data observed |
| Iskraemeco | MT173 | Yes | — | Tested with real hardware |
| EasyMeter | Q3MA3170 | — | Yes | Tested with real hardware |
| Iskraemeco | MT175 | — | Yes | Tested with real hardware |
| EMH | DMTZ-XC | Yes | — | Tested with real hardware |
| Iskraemeco | MT371 | Yes | — | Factory-number identity handling validated for the tested unit |
| Iskraemeco | MT174 | Yes | — | Tested with real hardware |
| DZG | DWSB20.2H | — | Yes | Tested with real hardware |
| EMH | mMe4.0 | — | Yes | Tested with real hardware |
| ZPA | ZE111 | Yes | — | Tested with real hardware |
| Iskraemeco | ME172 | Yes | — | Tested with real hardware |
| DZG | WS7412.2.G2 | — | Yes | Tested with real hardware |
| EFR | SGM-C6 | — | Yes | Single-phase meter; recent SML regression passed |
| eBZ | DD3-ODZ1 | Yes | — | Passive Mode D, 9600 baud / 7E1; three data sets tested |

\* The exact Sagemcom model designation of the tested unit has not been independently confirmed; the family assignment is intentionally marked as approximate.

## Current regression coverage

The compatibility list above records successful real-hardware tests over the course of development. It should not be read as meaning that every meter was re-tested for every TermuMeter release.

The most recently documented protocol regressions are:

| Meter | Regression coverage | Result |
|---|---|---|
| EFR SGM-C6 | Passive SML reception, multi-frame parsing and normal save path | Passed |
| ZPA GS303 | Automatic SML-to-IEC fallback, IEC Mode C path, BCC validation and save path | Passed |
| eBZ DD3-ODZ1 | 2026-12-18: beta.5 + DD3 extension; automatic passive Mode D detection, INFO reduced/extended and upper optical interface | Passed |

For the other listed meters, compatibility was confirmed in earlier real-hardware testing, but a current-release regression date/version is not separately recorded yet.

## Feature-specific observations

These are only observations that have been explicitly validated or documented. Blank areas should not be interpreted as unsupported; they simply have not been separately tracked in the matrix yet.

| Meter / family | Identity handling | Historical/monthly values | Multi-tariff | Special protocol behavior |
|---|---|---|---|---|
| ZPA GS303 | Tested | Not separately tracked | Not separately tracked | IEC and SML both tested; IEC fallback regression passed |
| EFR SGM-DD | Tested | Not separately tracked | Not separately tracked | Observed IEC STX-less variant supported |
| Sagemcom SMARTY BZ-PLUS family* | Tested | Not separately tracked | Not separately tracked | Reduced and extended data observed |
| Iskraemeco MT371 | Factory number used for stable identity on tested unit | Not separately tracked | Not separately tracked | Observed `0.0.0` value is not unique on tested unit |
| EFR SGM-C6 | Tested | Not separately tracked | Not separately tracked | SML; single-phase meter; recent SML regression passed |
| eBZ DD3-ODZ1 | `96.1.0` | Not separately tracked | Not separately tracked | Mode D; parity checked, BCC not detected |

As feature-specific validation grows, this table should be expanded instead of inferring support from the general protocol result.

## eBZ DD3-ODZ1: interface-specific observations (2026-12-18)

Real-hardware readouts with TermuMeter 0.1.0-beta.5 plus the DD3 Mode D
extension; FTDI optical USB head, Android/Termux. Automatic mode succeeded;
passive IEC 62056-21 Mode D at 9600 baud, 7E1 (captured as 8N1 and decoded
with even parity). The initial active IEC request at 300 baud did not succeed.
The tested DD3-specific parser accepts complete blocks ending in `!`, checks
parity, and uses `96.1.0` as the technical meter identity. BCC was not detected
in the observed capture; parity is not a BCC or CRC check.

| Interface / data set | OBIS fields observed | Energy import | Instantaneous power | Phase voltages | Result |
|---|---:|---|---|---|---|
| INFO, reduced | 5 | `1.8.0` (integer kWh) | Not present | Not present | Passed |
| INFO, extended | 9 | `1.8.0` (higher resolution) | `16.7.0`, `36.7.0`, `56.7.0`, `76.7.0` | Not present | Passed |
| Upper optical interface | 12 | `1.8.0` (higher resolution) | `16.7.0`, `36.7.0`, `56.7.0`, `76.7.0` | `32.7.0`, `52.7.0`, `72.7.0` | Passed |

A missing instantaneous value must not be interpreted as measured zero.
Different energy register resolutions must not be treated as a consumption
increase. Power under load, export direction, tariff/history registers, other
DD3 variants and generic Mode D support have not been independently validated.
The dedicated diagnostic-report path and explicit IEC-only mode are not covered
by this DD3 test; use automatic mode. The local web interface was also used for
readouts, but is not part of this repository update. No raw telegrams, serial
numbers or measured register values are published.

## Optical read heads

### Tested successfully

| Device | VID:PID | Status |
|---|---|---|
| FTDI-based `USB Infrarot-Adapter` | `0403:6001` | Successful meter communication |

### Recognized but not yet supported successfully

| Device | VID:PID | Status |
|---|---|---|
| Diehl Metering GmbH `USB-IrDA-Optokopf` | `0403:6001` | Recognized during testing; successful meter communication not yet supported |

USB serial numbers are intentionally not published.

TermuMeter currently expects exactly one relevant USB device to be connected. Selection between multiple USB devices is not yet implemented.

## How to add a new test result

For a new meter or a regression re-test, record only non-private information:

- manufacturer and exact model/family
- protocol used: IEC 62056-21 and/or SML
- TermuMeter version or commit
- whether automatic protocol detection/fallback was involved
- meter identity behavior if relevant
- historical/monthly and tariff registers if explicitly tested
- optical read-head model/type
- pass/fail result and a short compatibility note

Do not publish raw meter telegrams, meter serial numbers, measurement values, USB serial numbers or other user-specific data merely to document compatibility.
