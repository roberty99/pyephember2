# Changelog

## Unreleased

- EMBER-PS2: the boiler state comes from point 32, the zone's own heat
  demand. It matches point 18 on room thermostats, but the hot water
  zone reported 18 = 2 while Off in both reports (point 32 = 1).
- EMBER-PS2: a target change writes point 12 in every mode, the way the
  Ember app does. PS2 never used the AUTO override points 16/17 that
  EMBER-TS1/TS2 use; the second EMBER-PS2 report
  (roberty99/pyephember2#3) shows the app's Auto, On and All Day
  changes all landing in point 12.
- EMBER-PS2: boosts can last up to 3 hours. Point 13 is only on/off and
  point 15 is the end time; a 3-hour app boost in the third report set
  13 = 1 and the end time 3 hours ahead. Other end-time systems stay
  capped at an hour.
- Tests from the second and third EMBER-PS2 reports (third report also
  confirms hot water point 32 = 2 while heating).

## 0.5.3

- While a boost is on, the target temperature is the boost temperature,
  which is what the thermostat aims for. Before this, EMBER-PS showed
  the usual target during a boost (point 6 doesn't change), and
  EMBER-PS2 zones in OFF mode showed the usual target from point 12.
  Seen on an EMBER-PS boost and on the first EMBER-PS2 report
  (roberty99/pyephember2#3).
- A zone without a boost point no longer raises an error when checking
  for an active boost.
- EMBER-PS2 tests built from that report.
- Boosts sent with `activate_zone_boost` and `deactivate_zone_boost`
  were tested live on an EMBER-PS through a local broker: the programmer
  showed the one-hour boost, the boiler fired, and cancelling stopped
  it. On EMBER-PS the boost aims for the target the zone has when it
  starts, a target change during a boost changes the boost temperature,
  and the usual target comes back when the boost ends.

## 0.5.2

- Homes that report systemType `EMBER-TS` are handled like EMBER-TS1.
  Some CP4i kits (RFRP-OT with a GW3 gateway) report it, and it has the
  same points (roberty99/pyephember2#3). Before this, their mode read as
  unknown, the boiler always showed off, and target changes in AUTO mode
  were ignored.

## 0.5.1

- Support for EMBER-TS1, EMBER-TS2, EMBER-PS2 and EMBER-RS systems:
  point indexes and mode values now follow the zone's `systemType`,
  using the maps worked out by UtzR (https://github.com/UtzR/pyephember2)
  with owners of these systems. Thank you! On these systems:
  - modes are AUTO 0, ON 1, OFF 4 (EMBER-PS2: AUTO 0, ALL_DAY 9, ON 10,
    OFF 4), read from point 11; boiler state is point 18; boost uses
    points 13 (on), 14 (temperature) and 15 (end time), for at most an
    hour
  - changing the target temperature in AUTO mode sets the override
    (point 16) and writes point 17, as the EMBER app does
  - deviceType 514 is a thermostat on EMBER-PS2, and deviceType 516 is
    hot water
- EMBER-TS1 confirmed by aircooled602 (home-assistant/core#196476):
  setting the target in AUTO mode now works, and the boiler state
  (point 18) shows when it is heating.
- EMBER-PS and systems without a known `systemType` work as before.
- `tools/ember_report.py`: a read-only script that prints what a system
  reports, without personal details, to help add support for it.

## 0.5.0

- `EphEmberLocal`: cloud-free mode. It needs no Ember account: zones,
  readings and schedules come from the gateway's own reports on a local
  broker, and commands go straight to it. Each command waits for the
  gateway to report the change (about 0.3 s) and returns False if it
  doesn't within `confirm_timeout` (3 s), e.g. while the gateway is not
  connected, so a change is never lost silently. It has the same methods as `EphEmber`. See
  docs/local-broker.md.
- `tools/ember_state_keeper.py` keeps the gateway's latest reports as
  retained messages, so `EphEmberLocal` gets the zone list and schedules
  at once (the gateway only sends them when it connects).
  It merges point reports per zone, because the gateway often reports
  only the points that changed.
- The code that links a zone's schedule slots is now
  `build_zone_programs(zone)`, shared by both modes.

## 0.4.16

- Optional local control: `EphEmber(..., local_broker={...})` sends commands
  and receives live updates through an MQTT broker on your network that the
  gateway connects to, instead of the Ember cloud. The cloud is still used to
  log in and list the zones. See README and docs/local-broker.md.

## 0.4.15

- A failed user lookup (`user/selectUser`) after a successful login now
  raises `EphEmberError`, like other cloud failures, instead of a plain
  `RuntimeError`, so callers don't mistake it for a rejected password.
  `EphEmberError` subclasses `RuntimeError`, so existing handlers still
  catch it.

## 0.4.14

- Live updates: `EphEmber.start_listening(callback)` keeps an MQTT
  connection open and listens to the reports the gateway sends whenever
  something changes (from this library, the Ember app or the thermostat).
  Each report updates the cached zone and calls `callback(zone)` from a
  background thread. It reconnects with a fresh token if the connection
  drops. `stop_listening()` and `is_listening()` go with it, plus
  `parse_point_data()` to decode MQTT point data.
- Commands are sent like the Ember app sends them: a serial number that
  changes with every message (it was always 7870, so the gateway could drop
  repeated commands as duplicates), the user ID, and MQTT QoS 1 so the
  broker acknowledges each command.
- Commands (set temperature, mode, boost, advance) now wait for the Ember
  MQTT broker to accept the connection before sending, and always
  disconnect afterwards. Before, every command left an open TLS connection
  behind, and a rejected token failed silently. Connection failures and
  refusals raise `EphEmberError`.
- After a command is sent, the cached zone is updated with the new values
  and the cache is kept for `command_settle_seconds` (default 30), so
  callers see the change at once instead of the old values the Ember cloud
  keeps reporting for several seconds.
- Schedules are compared with the time in the home's time zone instead of
  UTC (they were an hour out during summer time). Pass `tz=` to `EphEmber`
  (e.g. `zoneinfo.ZoneInfo("Europe/Dublin")`); by default the computer's
  local time zone is used.
- New `zone_is_online(zone)` / `EphEmber.is_zone_online(zoneid)`, from the
  zone's `isonline` field.
- Temperatures are rounded to the nearest tenth before sending (20.1 was
  sent as 20.0).
- `boost_timestamp()` and `is_target_temperature_reached()` return `None`
  instead of raising when the values are missing.

## 0.4.13

- Fix boost, boost temperature and advance commands failing with
  "missing 1 required positional argument: 'index'" (thanks @UtzR, #2).
  `ZoneCommand`'s `index` is now optional.
- Fix crash reading schedules with slots at midnight or before 01:00,
  e.g. unused slots returned as `startTime: 0` (thanks @mchugh19, #1).
- Network failures now raise `EphEmberError` (a `RuntimeError`) instead of
  raw `requests` exceptions, so callers that catch `RuntimeError` handle
  the Ember cloud being unreachable.
- Log in again automatically when the refresh token is rejected, instead
  of failing with "Unable to login" until restarted.
- Missing temperature points return `None` instead of raising `TypeError`.
- `get_zone_names()` returns zone names (it previously failed).
- Unknown point indices raise `ValueError` instead of silently returning `None`.
- Replace deprecated `datetime.utcnow()`.
- Add tests (recorded EMBER-PS data) and run them on GitHub Actions.
