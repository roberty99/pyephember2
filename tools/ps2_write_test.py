#!/usr/bin/env python3
"""
Check that an EMBER-PS2 accepts the changes pyephember2 sends.

This CHANGES one zone, then puts it back:

  1. raises the target by 0.5 °C, shows what the system reports,
     then sets the old target again;
  2. starts a 2-hour boost at 1 °C above the target, shows what the
     system reports, then cancels the boost.

It asks before each step, and you can stop at any time with Ctrl+C.
Only point numbers, temperatures and on/off states are printed, so the
output is safe to post in roberty99/pyephember2#3.

Install the test branch first:

    pip install "git+https://github.com/roberty99/pyephember2@ps2-report2"
    python3 ps2_write_test.py

It asks for your EMBER app email and password (not shown as you type).
"""

import getpass
import time

from pyephember2.pyephember2 import (
    EphEmber, zone_current_temperature, zone_is_active,
    zone_is_boost_active, zone_mode, zone_target_temperature,
)

POINTS = (6, 11, 12, 13, 14, 15, 16, 17, 18, 32)
WAIT = 20  # seconds for the change to reach the cloud


def points(zone):
    """The points that matter here, as {index: value}."""
    values = {}
    for point in zone.get("pointDataList", []):
        index = int(point["pointIndex"])
        if index in POINTS:
            values[index] = point["value"]
    return dict(sorted(values.items()))


def show(ember, zoneid, label):
    """Read the zone fresh from the cloud and print it."""
    ember.NextHomeUpdateDaytime = None  # skip the cache, ask the cloud
    zone = ember.get_zone(zoneid)
    print(f"\n[{label}]")
    print(f"  mode {zone_mode(zone).name}, current "
          f"{zone_current_temperature(zone)}, target "
          f"{zone_target_temperature(zone)}, boost "
          f"{zone_is_boost_active(zone)}, heating {zone_is_active(zone)}")
    print(f"  points {points(zone)}")
    return zone


def ask(question):
    """Return True if the user answers y."""
    return input(f"\n{question} [y/N] ").strip().lower() == "y"


def main():
    """Run the two write tests on one zone."""
    ember = EphEmber(input("EMBER email: "), getpass.getpass("Password: "))
    zones = [z for home in ember.get_zones() for z in home["zones"]]
    for number, zone in enumerate(zones, 1):
        print(f"{number}: {zone['name']} ({zone.get('systemType')}, "
              f"deviceType {zone['deviceType']})")
    zone = zones[int(input("Zone number to test (a room, not hot water): "))
                 - 1]
    zoneid = zone["zoneid"]

    zone = show(ember, zoneid, "before")
    target = zone_target_temperature(zone)

    if ask(f"Step 1: set the target to {target + 0.5}, then back to "
           f"{target}?"):
        print("  sent:", ember.set_zone_target_temperature(
            zoneid, target + 0.5))
        time.sleep(WAIT)
        show(ember, zoneid, f"target set to {target + 0.5}")
        print("  sent:", ember.set_zone_target_temperature(zoneid, target))
        time.sleep(WAIT)
        show(ember, zoneid, f"target set back to {target}")

    if ask(f"Step 2: boost for 2 hours at {target + 1.0}, then cancel?"):
        print("  sent:", ember.activate_zone_boost(
            zoneid, boost_temperature=target + 1.0, num_hours=2))
        time.sleep(WAIT)
        show(ember, zoneid, "boost on (2 hours)")
        input("\nCheck the thermostat or app shows the boost and its end "
              "time, then press Enter to cancel it.")
        print("  sent:", ember.deactivate_zone_boost(zoneid))
        time.sleep(WAIT)
        show(ember, zoneid, "boost cancelled")

    print("\nDone. Please post everything above from [before] onwards, "
          "and say whether the thermostat/app agreed at each step.")


if __name__ == "__main__":
    main()
