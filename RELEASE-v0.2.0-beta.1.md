# TermuMeter v0.2.0-beta.1

- Local browser UI with USB reads, history, meter labels, tariff history and costs.
- Optional HeimEnergie sync for one paired meter, with manual and scheduled transfers.
- Automatic passive eBZ DD3-ODZ1 Mode D support. Three real hardware profiles are documented in TESTED_METERS.md.
- The full data directory is ignored by Git. The web service initializes the database on first launch.

## Upgrade

Back up the complete data directory privately with the service stopped.
For a clean main checkout, use bash update.sh and restart the service.
For a modified development checkout, keep it intact and test a separate clone.
Do not start both services on port 8080. Keep the original data directory
and pairing key private. Never publish a backup.

## Validation scope

The DD3 hardware results predate this package. The isolated automated tests
cover parsing, browser requests, tariff calculations and a simulated receiver.
Repeat USB and real Home Assistant checks on Android before relying on this beta.
