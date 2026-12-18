# TermuMeter

**IEC 62056-21 & SML electricity meter reader for Android/Termux**

<p align="center">
  <img src="docs/images/termumeter-hero.png"
       alt="TermuMeter reading an electricity meter via an optical USB reader"
       width="700">
</p>

TermuMeter reads compatible electricity meters directly on an Android device using
Termux, USB OTG and an optical infrared read head. It supports automatic protocol
detection, local storage of readings, history and analysis functions, CSV export,
measurement series and privacy-conscious diagnostic reports.

> **Beta software:** TermuMeter has been tested with a growing selection of real
> meters and optical heads, but electricity meters differ considerably between
> manufacturers and firmware versions. New hardware should therefore be treated
> as unverified until tested.

## Features

- local web UI for USB reads, history and meter management
- dated electricity tariffs with prorated monthly fees
- optional manual and scheduled HeimEnergie sync to Home Assistant

- IEC 62056-21 meter reading
- SML meter reading
- automatic passive SML / eBZ DD3 Mode D detection, then active IEC 62056-21 fallback
- eBZ DD3-ODZ1 passive Mode D (9600 baud, 7E1) in automatic mode; see [hardware test matrix](TESTED_METERS.md) for verified scope and limitations
- FTDI-based optical USB read heads via Android USB OTG
- local SQLite storage
- multiple meters with stable meter identities
- reading history and compact analysis
- IEC historical/monthly register display where supported
- measurement series
- CSV export
- diagnostic/support report without raw telegrams or measurement values
- command-line operation in addition to the interactive menu
- locally compiled USB readers from included C source code
- safe Git-based updater for future installations

TermuMeter works locally. No cloud service or account is required for meter
reading or storage.

## Requirements

Hardware:

- Android device with USB OTG support
- compatible optical infrared read head
- compatible electricity meter

Software:

- Termux
- the matching Android **Termux:API app**
- official Termux packages:
  - `python`
  - `clang`
  - `libusb`
  - `pkg-config`
  - `termux-api`
  - `git`

The separate Android Termux:API app is required for `termux-usb`. Installing
only the `termux-api` package inside Termux is not sufficient.

Tested development environment includes Android 16 / SDK 36 on aarch64,
Python 3.14.6, clang 21.1.8, libusb 1.0.30 and Termux:API 0.59.1.
These are tested versions, **not declared minimum versions**.

## Installation

Install the required packages from the official Termux repositories:

```sh
pkg install python clang libusb pkg-config termux-api git
```

Clone the repository and run the installer:

```sh
git clone https://github.com/uhrensohn86/termumeter.git
cd termumeter
./install.sh
```

`install.sh` checks the local prerequisites, validates the Python sources and
builds the native USB tools from the included source code. It does not install
unknown third-party software and does not replace an existing TermuMeter
database or settings file.

If you want to use exports or diagnostic reports in Android's shared Download
directory, grant Termux shared-storage access once:

```sh
termux-setup-storage
```

Start TermuMeter with:

```sh
python meter.py
```

Android may ask for permission to access the connected USB read head.

## Local web interface

After installation, run the following commands in the project directory.

```sh
bash web-service.sh start
bash web-service.sh status
```

Open [localhost](http://localhost:8080/) or [IPv6 loopback](http://[::1]:8080/)
on the same Android device. The service listens on ::1 and has no user login.
Keep port 8080 private. Use the home page to start a USB read and grant the
Android USB prompt. Select a meter to inspect readings, edit its label or
review consumption. Under Electricity tariff, create a dated contract and
record new prices with their effective dates. The monthly fee is prorated.
A price change between two readings can leave the energy cost unknown.

Use `bash web-service.sh stop` before updating and `bash web-service.sh restart`
after a configuration change. Use `bash web-service.sh foreground` for direct
output. An optional launcher can use the start command followed by
`termux-open-url 'http://[::1]:8080/'`. No launcher changes are required.

## Updating

For a Git-based installation:

```sh
cd ~/termumeter
./update.sh
```

The updater is deliberately conservative. It aborts if the working tree contains
local changes or if the local and remote Git histories have diverged. It does
not use `git reset --hard` and does not automatically resolve merges.

After a successful fast-forward update, the installation checks and native build
are run again.

## User data and privacy

Program files and user data are deliberately separated.

Local readings and settings are stored below `data/`, including:

```text
data/meter-reader.db
data/settings.json
data/heimenergie-pairing.json
data/heimenergie-sync.json
data/web.log
```

These files are excluded from Git and are **not part of the public repository or
a normal TermuMeter installation**. A new user starts with an empty local
database.

The database filename retains the historical name `meter-reader.db` for
compatibility.

Diagnostic reports are designed for public support requests. They do not contain:

- raw meter telegrams
- measurement values
- USB serial numbers
- smartphone manufacturer or model

Detected meter IDs are represented only by a shortened SHA-256 pseudonym.
OBIS identifiers, units, Android version, Python version, USB VID:PID and
non-serial USB product information may be included because they are useful for
compatibility diagnosis.

## Protocols

### IEC 62056-21

TermuMeter supports the optical IEC 62056-21 communication used by several
tested meters, including Mode C baud-rate switching. Active IEC readings require a valid BCC.
For the eBZ DD3-ODZ1 select automatic mode. The passive Mode D path checks
even parity and block structure. No BCC was observed in the test capture.
The legacy database column bcc_valid represents validation for each protocol.

A compatibility path for an observed EFR STX-less telegram variant is also
included.

### SML

TermuMeter can passively receive SML telegrams at 9600 baud / 8N1 and validates
the SML frame CRC. The SML parser preserves protocol metadata and applies SML
scalers using decimal arithmetic.

Meter identification supports the standard `96.1.0` path and the observed
`0.0.9` fallback used by some tested meters.

## Tested electricity meters

TermuMeter has been tested with 19 electricity meter models/families using real hardware during development. The full compatibility list, protocol coverage, recent regression checks and optical read-head status are maintained in [TESTED_METERS.md](TESTED_METERS.md).

A listed model does not imply that every firmware version, utility configuration or optical interface variant will behave identically.

## Optical read heads

TermuMeter currently targets FTDI-style USB optical heads accessible through
Termux:API and libusb.

Tested successfully:

- FTDI-based `USB Infrarot-Adapter` (VID:PID `0403:6001`)

Recognized during testing but currently not supported for successful meter
communication:

- Diehl Metering GmbH `USB-IrDA-Optokopf` (VID:PID `0403:6001`)

USB serial numbers are intentionally not published.

At present TermuMeter expects exactly one relevant USB device to be connected.
Selection between multiple USB devices is not yet implemented.

## Meter identity

TermuMeter separates the stable internal meter identity from the number shown to
the user.

Where available, a protocol-provided technical identifier is preferred. Some
meters require model-specific handling; for example, the tested MT371 uses its
factory number because an observed `0.0.0` value is not unique.

If no unique technical ID can be determined, TermuMeter provides a manual
typeplate fallback. Raw telegram contents are not rewritten to manufacture an
identity.

The manual fallback is implemented but has not yet been validated against real
hardware that genuinely lacks a usable automatic identifier.

## Historical values

IEC meters can expose historical or billing-period registers using OBIS
selectors such as `*01`, `*02`, etc. TermuMeter preserves the complete original
OBIS identifiers when storing readings.

Observed `&NN` historical entries are intentionally kept distinct from `*NN`
entries. They are preserved in storage but are not currently merged into the
normal monthly-value display because their reset semantics differ.

## Command line

In addition to the interactive menu, TermuMeter supports command-line actions
including:

```text
--read
--read --all
--last
--last --all
--history
--history --meter ID
--meters
--select-ha
--file FILE
```

`--file` is intended for parsing IEC test data and does not store the parsed
telegram in SQLite.

Run:

```sh
python meter.py --help
```

for the options provided by the installed version.

## Known limitations

This beta intentionally favors predictable behavior over broad automatic
guessing.

- only one connected USB device is currently supported
- compatibility is verified only for the hardware listed above
- the exact tested Sagemcom model designation is not confirmed
- the manual meter-ID fallback still needs real unsupported-ID hardware testing
- `&NN` historical/reset entries are stored but not shown as normal monthly values
- `--file` currently targets IEC parsing
- USB read heads using transports other than the currently supported FTDI path
  may require additional implementation

## Home Assistant and HeimEnergie

Sync is optional. It requires a compatible TermuMeter receiver in Home Assistant,
installed separately. First save a reading with total import (1.8.0), then run

```sh
python ha_sync.py setup
```

Select the household meter by its local ID and enter the Home Assistant base
URL including scheme and port. Use HTTPS with a trusted certificate. Plain
HTTP exposes the webhook key and readings to anyone observing the connection.
Enter the displayed key in the receiver. Keep the key and data directory private.
Running setup again displays the existing key. This pairing is separate from
the terminal menu's HA meter flag.

```sh
bash web-service.sh restart
python ha_sync.py send
```

The home page now offers **Jetzt abgleichen** and an optional automatic
interval from 30 seconds to 30 days. Automatic sync runs while the web service
is active and skips unchanged data. Each transfer sends validated import
history and available monthly points for the paired meter, with local record
IDs, timestamps and the latest available delta. The receiver must confirm the
reading ID and both batch counts. Changing meter resolution may distort deltas.
To disable sync, stop the service and move both HeimEnergie JSON files (if
present) to private storage outside the checkout before restarting.

## Tests

Run `python -m unittest discover -s tests -v` from the repository root.
Tests use synthetic data, temporary SQLite storage and loopback HTTP.
They do not require a USB reader or a live Home Assistant instance.

## Support and diagnostics

From TermuMeter's settings menu, create a diagnostic/support report and attach
that report to a bug report when possible.

Before sharing any diagnostic file, you should still review its contents
yourself. The diagnostic generator is intentionally designed to omit raw
telegrams, readings, USB serial numbers and phone model information.

For a new meter or read head, useful non-private information includes:

- exact manufacturer and model
- protocol if known
- optical read-head manufacturer/model
- TermuMeter version
- diagnostic result/error code

## License

TermuMeter is released under the MIT License.

Copyright (c) 2026 uhrensohn86

See [LICENSE](LICENSE) for the full license text.
