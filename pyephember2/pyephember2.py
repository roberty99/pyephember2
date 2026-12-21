"""
PyEphEmber interface implementation for https://ember.ephcontrols.com/
"""
# pylint: disable=consider-using-f-string

import base64
import datetime
import json
import logging
import threading
import time
import collections

from enum import Enum
from typing import OrderedDict

import requests
import paho.mqtt.client as mqtt

_LOGGER = logging.getLogger(__name__)


class EphEmberError(RuntimeError):
    """
    Raised when the Ember cloud cannot be reached or returns an error.
    Subclasses RuntimeError so existing callers keep working.
    """


class ZoneMode(Enum):
    """
    Modes that a zone can be set too
    """

    # pylint: disable=invalid-name
    AUTO = 0
    ALL_DAY = 1
    ON = 2
    OFF = 3


def GetPointIndex(zone, pointIndex) -> int:
    assert isinstance(pointIndex, PointIndex)
    system_indexes = _SYSTEM_POINT_INDEXES.get(zone.get("systemType"))
    if system_indexes is not None and pointIndex in system_indexes:
        index = system_indexes[pointIndex]
        return index(zone) if callable(index) else index
    match pointIndex:
        case PointIndex.ADVANCE_ACTIVE:
            return 4
        case PointIndex.CURRENT_TEMP:
            return 5
        case PointIndex.TARGET_TEMP:
            match zone["deviceType"]:
                case 773:
                    return 12
                case _:
                    return 6
        case PointIndex.MODE:
            match zone['deviceType']:
                case 514 | 773:
                    return 11
                case 2 | 4:
                    return 7
                case _:
                    return 7
        case PointIndex.BOOST_HOURS:
            match zone["deviceType"]:
                case 514 | 773:
                    # Returns 0 if boost is OFF and 1 if ON
                    return 13
                case _:
                    return 8
        case PointIndex.BOOST_TIME:
            return 9
        case PointIndex.BOILER_STATE:
            return 10
        case PointIndex.BOOST_TEMP:
            return 14
        case PointIndex.CTR_15_ABAB:
            return 15
        case PointIndex.XXX_16_0000:
            return 16
        case PointIndex.CTR_17_ABAB:
            return 17
        case PointIndex.CTR_18_0AB7:
            return 18
        case _:
            raise ValueError('Unknown PointIndex: {}'.format(pointIndex))


class PointIndex(Enum):
    """
    Point indices for pointData returned by API
    """

    ADVANCE_ACTIVE = 4
    CURRENT_TEMP = 5
    TARGET_TEMP = 6
    MODE = 7
    BOOST_HOURS = 8
    BOOST_TIME = 9
    BOILER_STATE = 10
    BOOST_TEMP = 14
    CTR_15_ABAB = 15
    XXX_16_0000 = 16
    CTR_17_ABAB = 17
    CTR_18_0AB7 = 18
    # set to 1 when the target temperature was changed in AUTO mode
    AUTO_OVERRIDE = 16


def _raw_point_value(zone, index):
    """
    Value of a point by its index, without any mapping
    """
    for datum in zone.get('pointDataList', []):
        if datum['pointIndex'] == index:
            return int(datum['value'])
    return None


def _overridable_target_index(zone):
    """
    Target temperature point on EMBER-TS1, EMBER-TS2 and EMBER-PS2
    (PS2 has never been seen with the override set):
    in AUTO mode 6 follows the schedule and 17 holds a changed target
    (while the override point 16 is 1); the other modes use 12.
    """
    if _raw_point_value(zone, 11) == 0:
        return 17 if _raw_point_value(zone, 16) == 1 else 6
    return 12


# Point indexes and mode values that differ by system type (the zone's
# "systemType"). Systems not listed here, such as EMBER-PS, use the
# indexes in GetPointIndex and the modes in zone_mode.
# Based on the maps by UtzR (https://github.com/UtzR/pyephember2),
# worked out with owners of these systems.
_OVERRIDABLE_SYSTEM_INDEXES = {
    PointIndex.ADVANCE_ACTIVE: 4,
    PointIndex.CURRENT_TEMP: 5,
    PointIndex.TARGET_TEMP: _overridable_target_index,
    PointIndex.MODE: 11,
    PointIndex.BOOST_HOURS: 13,
    PointIndex.BOOST_TEMP: 14,
    PointIndex.BOOST_TIME: 15,
    PointIndex.AUTO_OVERRIDE: 16,
    PointIndex.BOILER_STATE: 18,
}

# EMBER-PS2 reports the zone's own heat demand in point 32. On room
# thermostats it matches point 18, but the hot water zone has shown
# 18 = 2 while Off (twice), with 32 = 1 (roberty99/pyephember2#3).
_PS2_INDEXES = {
    **_OVERRIDABLE_SYSTEM_INDEXES,
    PointIndex.BOILER_STATE: 32,
}

_SYSTEM_POINT_INDEXES = {
    # some EMBER-TS1 kits (CP4i: RFRP-OT with GW03) report "EMBER-TS"
    "EMBER-TS": _OVERRIDABLE_SYSTEM_INDEXES,
    "EMBER-TS1": _OVERRIDABLE_SYSTEM_INDEXES,
    "EMBER-TS2": _OVERRIDABLE_SYSTEM_INDEXES,
    "EMBER-PS2": _PS2_INDEXES,
    "EMBER-RS": {
        PointIndex.ADVANCE_ACTIVE: 4,
        PointIndex.CURRENT_TEMP: 5,
        PointIndex.TARGET_TEMP: 12,
        PointIndex.MODE: 11,
        PointIndex.BOOST_HOURS: 13,
        PointIndex.BOOST_TEMP: 14,
        PointIndex.BOOST_TIME: 15,
        PointIndex.BOILER_STATE: 18,
    },
}

# Systems where point 13 only says boost on/off and the boost timestamp
# is when the boost ends
_END_TIME_BOOST_SYSTEMS = tuple(_SYSTEM_POINT_INDEXES)

# End-time systems seen running boosts longer than an hour: an EMBER-PS2
# app boost of 3 hours set 13 = 1 and the end time 3 hours ahead
# (roberty99/pyephember2#3). The others stay capped at an hour.
_LONG_BOOST_SYSTEMS = ("EMBER-PS2",)

# Systems where changing the target in AUTO mode sets an override
_OVERRIDE_SYSTEMS = ("EMBER-TS", "EMBER-TS1", "EMBER-TS2")

_ON_OFF_MODES = {ZoneMode.AUTO: 0, ZoneMode.ON: 1, ZoneMode.OFF: 4}

_SYSTEM_MODES = {
    "EMBER-TS": _ON_OFF_MODES,
    "EMBER-TS1": _ON_OFF_MODES,
    "EMBER-TS2": _ON_OFF_MODES,
    "EMBER-RS": _ON_OFF_MODES,
    "EMBER-PS2": {
        ZoneMode.AUTO: 0,
        ZoneMode.ALL_DAY: 9,
        ZoneMode.ON: 10,
        ZoneMode.OFF: 4,
    },
}


# """
# Named tuple to hold a command to write data to a zone
# """
ZoneCommand = collections.namedtuple(
    'ZoneCommand', ['name', 'value', 'index'], defaults=[None]
)


_COMMAND_TYPE_DATA = {
    'SMALL_INT': {'id': 1, 'byte_len': 1},
    'TEMP_RO': {'id': 2, 'byte_len': 2},
    'TEMP_RW': {'id': 4, 'byte_len': 2},
    'TIMESTAMP': {'id': 5, 'byte_len': 4}
}

_WRITABLE_COMMAND_TYPES = {
    'ADVANCE_ACTIVE': 'SMALL_INT',
    'TARGET_TEMP': 'TEMP_RW',
    'MODE': 'SMALL_INT',
    'BOOST_HOURS': 'SMALL_INT',
    'BOOST_TIME': 'TIMESTAMP',
    'BOOST_TEMP': 'TEMP_RW',
    'AUTO_OVERRIDE': 'SMALL_INT'
}


def zone_command_point(zone, command):
    """
    Return (command_type, point_index, raw_value) for a ZoneCommand:
    the point it writes and the integer value as the API stores it.
    """
    if command.name not in _WRITABLE_COMMAND_TYPES:
        raise ValueError(
            "Cannot write to read-only value "
            "{}".format(command.name)
        )

    command_type = _WRITABLE_COMMAND_TYPES[command.name]

    if command.index is not None:
        command_index = command.index
    else:
        command_index = GetPointIndex(zone, PointIndex[command.name])

    send_value = command.value
    if command_type == 'TEMP_RW':
        # The thermostat uses tenths of a degree;
        # send_value is given in degrees, so we convert.
        send_value = int(round(10 * send_value))
    elif command_type == 'TIMESTAMP':
        # send_value can be either an int representing a Unix timestamp,
        # or a datetime. Convert if a datetime.
        if isinstance(command.value, datetime.datetime):
            send_value = int(command.value.timestamp())
    else:
        send_value = int(send_value)

    return command_type, command_index, send_value


def zone_command_to_ints(zone, command):
    """
    Convert a ZoneCommand to an array of integers to send
    """
    command_type, command_index, send_value = zone_command_point(
        zone, command
    )
    type_data = _COMMAND_TYPE_DATA[command_type]

    # command header: [0, index, type_id]
    int_array = [0, command_index, type_data['id']]

    # now encode and append the value
    for byte_value in send_value.to_bytes(type_data['byte_len'], 'big'):
        int_array.append(int(byte_value))

    return int_array


def zone_apply_commands(zone, commands):
    """
    Update a zone's cached pointDataList with the values of commands that
    have been sent, so the new state can be read straight away instead of
    after the Ember cloud has caught up.
    """
    if isinstance(commands, ZoneCommand):
        commands = [commands]
    zone_apply_points(
        zone, [zone_command_point(zone, command)[1:] for command in commands]
    )


def parse_point_data(point_data):
    """
    Decode base64 pointData (as sent in MQTT messages) into a list of
    (point_index, value) tuples. Each point is [0, index, type, value...],
    the value being 1, 2 or 4 bytes long depending on the type.
    """
    raw = base64.b64decode(point_data)
    points = []
    position = 0
    while position + 3 <= len(raw):
        index, type_id = raw[position + 1], raw[position + 2]
        size = _POINT_TYPE_SIZES.get(type_id)
        if size is None or position + 3 + size > len(raw):
            # unknown type: the remaining points cannot be located
            break
        value = int.from_bytes(raw[position + 3:position + 3 + size], 'big')
        points.append((index, value))
        position += 3 + size
    return points


_POINT_TYPE_SIZES = {1: 1, 2: 2, 4: 2, 5: 4}


def zone_apply_points(zone, points):
    """
    Store (point_index, value) tuples in a zone's pointDataList
    """
    data = zone.setdefault('pointDataList', [])
    for index, value in points:
        for datum in data:
            if datum['pointIndex'] == index:
                datum['value'] = str(value)
                break
        else:
            data.append({'pointIndex': index, 'value': str(value)})


def zone_is_active(zone):
    """
    Check if the zone is on.
    This is a bit of a hack as the new API doesn't have a currently
    active variable
    """
    if zone_is_scheduled_on(zone):
        return True
    # not sure how reliable the next tests are
    return zone_boost_hours(zone) > 0 or zone_advance_active(zone)


def zone_advance_active(zone):
    """
    Check if zone has advance active
    """
    if zone.get("systemType") in _SYSTEM_POINT_INDEXES:
        # Advance is only known to work on EMBER-PS
        return False
    match zone["deviceType"]:
        case 773:
            # Mode not supported
            return False
        case 514:
            # Need to fix, point index or value is not right
            return False
        case _:
            return zone_pointdata_value(zone, PointIndex.ADVANCE_ACTIVE) != 0


def boiler_state(zone):
    """
    Return the boiler state for a zone, as given by the API
    Probable interpretation:
    0 => FIXME, 1 => flame off, 2 => flame on
    """
    return zone_pointdata_value(zone, PointIndex.BOILER_STATE)

def lastKey(dict):
    return list(dict.keys())[-1]


def firstKey(dict):
    return list(dict.keys())[0]


def try_parse_int(value):
    try:
        return int(value), True
    except ValueError:
        return None, False

def scheduletime_to_time(dict, key_name):
    """
    Convert a schedule start/end time (an integer) to a Python time
    For example, x = 173 is converted to 17:30
    """
    if dict.get(key_name) is None:
        return None
    stime = dict[key_name]
    if stime is None:
        return None
    hours, tens_of_minutes = divmod(int(stime), 10)
    if hours >= 24:
        # 240 is the end of the day
        return datetime.time.max
    return datetime.time(hours, 10 * tens_of_minutes)

def build_zone_programs(zone):
    """
    Turn a zone's deviceDays into zone["days"]: dayType -> day with its
    "programs", each linked to the previous and next one.
    """
    # build programs
    zone["days"] = {}
    prevProgramm = None
    for day in sorted(
        zone["deviceDays"], key=lambda x: x["dayType"], reverse=False
    ):
        day["programs"] = {}
        keys = day.keys()
        for key in keys:
            if key.startswith("p"):
                tryGetId = try_parse_int(key[1:])
                if tryGetId[1]:
                    programm = day[key]
                    if programm is not None:
                        if prevProgramm is not None:
                            programm["Prev"] = prevProgramm
                        programm["Count"] = tryGetId[0]
                        prevProgramm = programm
                        day["programs"][tryGetId[0]] = programm
        zone["days"][day["dayType"]] = day
    # reverse loop to connect all Prev programs
    lastProgramm = None
    firstProgramm = None
    for day in OrderedDict(sorted(zone["days"].items(), reverse=True)):
        if lastProgramm is not None:
            firstProgramm = zone["days"][day]["programs"][
                lastKey(zone["days"][day]["programs"])
            ]
            lastProgramm["Prev"] = firstProgramm
        lastProgramm = zone["days"][day]["programs"][
            firstKey(zone["days"][day]["programs"])
        ]

    lastProgramm["Prev"] = firstProgramm

    firstDayPrograms = zone["days"][firstKey(zone["days"])]["programs"]
    firstProgram = firstDayPrograms[firstKey(firstDayPrograms)]
    nextProgram = firstProgram
    for day in OrderedDict(sorted(zone["days"].items(), reverse=True)):
        orderedProgs = OrderedDict(
            sorted(zone["days"][day]["programs"].items(), reverse=True)
        )
        for progNum in orderedProgs:
            program = zone["days"][day]["programs"][progNum]
            program["Next"] = nextProgram
            nextProgram = program


def getZoneTime(zone):
    """
    Return [time, dayType] of the zone's data timestamp in the home's
    local time, because schedules are stored in local time.
    dayType 0 is Sunday.

    The Ember API does not report the home's time zone, so this uses
    zone["tzinfo"] (set from EphEmber's tz argument) or, if that is
    missing, the local time zone of this computer.
    """
    seconds = zone["timestamp"] / 1000
    tzinfo = zone.get("tzinfo")
    if tzinfo is None:
        local = datetime.datetime.fromtimestamp(seconds)
    else:
        local = datetime.datetime.fromtimestamp(seconds, tzinfo)
    ts_time = datetime.time(local.hour, local.minute)
    # weekday(): Monday is 0; Ember dayType: Sunday is 0
    ts_wday = (local.weekday() + 1) % 7
    return [ts_time, ts_wday]


def zone_get_running_day(zone):
    todaysDay = zone["days"][getZoneTime(zone)[1]]
    return todaysDay

def zone_get_running_program(zone):
    mode = zone_mode(zone)
    ts_time = getZoneTime(zone)[0]

    todaysDay = zone_get_running_day(zone)
    if todaysDay is None:
        return None

    if mode == ZoneMode.AUTO:
        for key in todaysDay["programs"]:
            program = todaysDay["programs"][key]
            start_time = scheduletime_to_time(program, "startTime")
            end_time = scheduletime_to_time(program, "endTime")
            p_time = scheduletime_to_time(program, "time")
            if (
                start_time is not None
                and end_time is not None
                and start_time <= ts_time <= end_time
            ):
                return program
            elif p_time is not None and p_time >= ts_time:
                # some devices using different programm logic
                # P1 contains only activation time and target temp, need to find currently running program by searching previous programm.
                # Ex: Today is Day 2 9:00am, P1 in that day starts at 10am, current programm is last P from Day 1
                runningProgram = program["Prev"]
                return [runningProgram, program]
        # program not found in that day
        # last program active
        lastProg = todaysDay["programs"][lastKey(todaysDay["programs"])]

        if lastProg.get("time") is None:
            return lastProg
        else:
            return [lastProg, lastProg["Next"]]

    elif mode == ZoneMode.ALL_DAY:
        startProgram = todaysDay["programs"][firstKey(todaysDay["programs"])]
        endProgram = todaysDay["programs"][lastKey(todaysDay["programs"])]
        return [startProgram, endProgram]

    return None

def zone_is_scheduled_on(zone):
    """
    Check if zone is scheduled to be on
    """
    mode = zone_mode(zone)
    if mode == ZoneMode.OFF:
        return False

    if mode == ZoneMode.ON:
        return True

    ts_time = getZoneTime(zone)[0]

    if mode == ZoneMode.AUTO:
        runningPrograms = zone_get_running_program(zone)
        if runningPrograms is None:
            return False
        elif type(runningPrograms) is list:
            # some devices using different programm logic
            # P1 contains only activation time and target temp, need to find currently running program by searching previous programm.
            # Ex: Today is Day 2 9:00am, P1 in that day starts at 10am, current programm is last P from Day 1
            currentTemp = zone_current_temperature(zone)
            targetTemp = runningPrograms[0]["temperature"] / 10

            # Current program found, check if current temp ( minus offset 0.3->0.7 deg after temp was reached) < target temp
            # NB! Some devices like eTrv have settings to adjust turn on/off temperature offcet (not available in Ember app).
            if currentTemp + 0.3 < targetTemp:
                return True
            else:
                return False
        else:
            start_time = scheduletime_to_time(runningPrograms, "startTime")
            end_time = scheduletime_to_time(runningPrograms, "endTime")
            if (
                start_time is not None
                and end_time is not None
                and start_time <= ts_time <= end_time
            ):
                return True

    elif mode == ZoneMode.ALL_DAY:
        runningPrograms = zone_get_running_program(zone)
        first_start_time = scheduletime_to_time(runningPrograms[0], "startTime")
        last_end_time = scheduletime_to_time(runningPrograms[1], "endTime")
        if first_start_time is None or last_end_time is None:
            return False
        if first_start_time <= ts_time <= last_end_time:
            return True

    return False

# Hot water devices - no temperature control
HotWaterDevices = [4, 514, 516]

def _has_no_temperature(zone):
    """
    Zones without temperature control. deviceType 514 is a thermostat
    on EMBER-PS2, but has been reported as a programmer without one.
    """
    if zone["deviceType"] == 514:
        return zone.get("systemType") != "EMBER-PS2"
    return False


def zone_is_hotwater(zone):
    """
    Is this a hot water zone (or one without temperature control)?
    """
    if zone["deviceType"] == 514:
        return _has_no_temperature(zone)
    return zone["deviceType"] in HotWaterDevices

def zone_name(zone):
    """
    Get zone name
    """
    return zone["name"]


def zone_is_online(zone):
    """
    Is the zone's device connected to the Ember cloud?
    Zones without the isonline field are assumed to be online.
    """
    return zone.get("isonline") is not False


def zone_is_boost_active(zone):
    """
    Is the boost active for the zone
    """
    return (zone_boost_hours(zone) or 0) > 0


def zone_boost_hours(zone):
    """
    Return zone boost hours
    """
    return zone_pointdata_value(zone, PointIndex.BOOST_HOURS)


def zone_boost_timestamp(zone):
    """
    Return zone boost hours
    """
    return zone_pointdata_value(zone, PointIndex.BOOST_TIME)


def zone_temperature(zone, label):
    """
    Return temperature (float) from the PointIndex value for label (str)
    """
    if zone["deviceType"] == 773:
        # in auto mode need to find program target temp.
        if zone_mode(zone) == ZoneMode.AUTO and label == PointIndex.TARGET_TEMP:
            programs = zone_get_running_program(zone)
            if programs is not None:
                return programs[0]["temperature"] / 10
            else:
                return None
    value = zone_pointdata_value(zone, PointIndex(label))
    if value is None:
        return None
    return value / 10

def zone_target_temperature(zone):
    """
    Get target temperature for this zone.
    While a boost is on, this is the boost temperature, which is what the
    thermostat aims for: EMBER-PS keeps its usual target in point 6 during
    a boost, and EMBER-PS2 in OFF mode reads point 12.
    """
    if _has_no_temperature(zone):
        return None
    if zone_is_boost_active(zone):
        boost_temperature = zone_boost_temperature(zone)
        if boost_temperature:
            return boost_temperature
    return zone_temperature(zone, PointIndex.TARGET_TEMP)

def zone_boost_temperature(zone):
    """
    Get boost temperature for this zone
    """
    return zone_temperature(zone, PointIndex.BOOST_TEMP)


def zone_current_temperature(zone):
    """
    Get current temperature for this zone
    """
    if _has_no_temperature(zone):
        return None
    return zone_temperature(zone, PointIndex.CURRENT_TEMP)


def zone_pointdata_value(zone, pointIndex):
    """
    Get value of given index for this zone, as an integer
    index can be either an integer index, or a string label
    from the PointIndex enum: 'ADVANCE_ACTIVE', 'CURRENT_TEMP', etc
    """
    # pylint: disable=unsubscriptable-object
    index = GetPointIndex(zone, pointIndex)

    for datum in zone['pointDataList']:
        if datum['pointIndex'] == index:
            return int(datum['value'])

    return None


def zone_mode(zone):
    """
    Get mode for this zone
    Default settings based on next known devices
    deviceTypes 2 | 4:
    AUTO = 0
    ALL_DAY = 1
    ON = 2
    OFF = 3

    deviceTypes 773:
    AUTO = 0
    ON/Manual = 1
    BOOST = 0 ? Could be another point index
    OFF = 4

    deviceTypes 514:
    AUTO = 0
    ADVANCE = 0 ? Could be another point index
    ALL_DAY = 9
    ON/Manual = 10
    BOOST = 0 ? Could be another point index
    OFF = 4
    """

    modeValue = zone_pointdata_value(zone, PointIndex.MODE)
    system_modes = _SYSTEM_MODES.get(zone.get("systemType"))
    if system_modes is not None:
        for mode, value in system_modes.items():
            if value == modeValue:
                return mode
        return None
    match modeValue:
        case 0:
            return ZoneMode.AUTO
        case 1 | 9:
            match zone["deviceType"]:
                case 773:
                    return ZoneMode.ON
                case _:
                    return ZoneMode.ALL_DAY
        case 2 | 10:
            return ZoneMode.ON
        case 3 | 4:
            return ZoneMode.OFF

def get_zone_mode_value(zone, mode) -> int:
    system_modes = _SYSTEM_MODES.get(zone.get("systemType"))
    if system_modes is not None:
        if mode not in system_modes:
            raise ValueError("{} does not support {}".format(
                zone.get("systemType"), mode.name))
        return system_modes[mode]

    if mode == ZoneMode.AUTO:
        return 0

    match zone['deviceType']:
        case 773:
            match mode:
                case ZoneMode.ON:
                    return 1
                case ZoneMode.OFF:
                    return 4
        case 514:
            match mode:
                case ZoneMode.ALL_DAY:
                    return 9
                case ZoneMode.ON:
                    return 10
                case ZoneMode.OFF:
                    return 4
        case _:
            match mode:
                case ZoneMode.ALL_DAY:
                    return 1
                case ZoneMode.ON:
                    return 2
                case ZoneMode.OFF:
                    return 3


class EphMessenger:
    """
    MQTT interface to the EphEmber API
    """

    def _next_serial(self, timestamp):
        """
        Message serial number. The Ember app uses the last six digits of
        the timestamp; a repeated serial looks like a duplicate message and
        can be ignored, so never reuse the previous one.
        """
        serial = timestamp % 1000000
        if serial == self._last_serial:
            serial = (serial + 1) % 1000000
        self._last_serial = serial
        return serial

    def _zone_command_b64(self, zone, cmd, stop_mqtt=True, timeout=5):
        """
        Send a base64-encoded MQTT command to a zone
        Returns true if the broker acknowledged the command within the timeout
        """
        product_id = zone["productId"]
        uid = zone["uid"]

        started_locally = False
        if not self.client or not self.client.is_connected():
            started_locally = True
            self.start(loop_start=True)

        try:
            if not self.wait_for_connection(self.connect_timeout):
                raise EphEmberError(
                    "Ember MQTT broker did not accept the connection: "
                    "{}".format(self._connect_result or "timed out")
                )

            timestamp = int(1000 * time.time())
            msg = json.dumps(
                {
                    "common": {
                        "serial": self._next_serial(timestamp),
                        "productId": product_id,
                        "uid": uid,
                        "timestamp": timestamp,
                        "userId": self.user_id
                    },
                    "data": {
                        "mac": zone['mac'],
                        "pointData": cmd
                    }
                }
            )

            # QoS 1 like the Ember app: the broker acknowledges the message
            pub = self.client.publish(
                "/".join([product_id, uid, "download/pointdata"]), msg, 1
            )
            pub.wait_for_publish(timeout=timeout)
            published = pub.is_published()
        finally:
            if started_locally and stop_mqtt:
                self.stop()

        return published

    def _on_connect(self, client, userdata, flags, reason_code,
                    properties=None):
        """
        Record the broker's answer to our connection request
        """
        # pylint: disable=unused-argument,too-many-arguments
        self._connect_result = reason_code
        if self._user_on_connect is not None:
            self._user_on_connect(
                client, userdata, flags, reason_code, properties
            )

    # Public interface

    def wait_for_connection(self, timeout=10):
        """
        Wait until the broker has accepted the connection started by
        start(loop_start=True). Returns False if it refused the
        connection (e.g. a rejected token) or did not answer in time.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.client.is_connected():
                return True
            result = self._connect_result
            if result is not None and getattr(result, 'is_failure', False):
                return False
            time.sleep(0.05)
        return self.client.is_connected()

    def start(self, callbacks=None, loop_start=False, connect_async=False):
        """
        Start MQTT client.

        Pass loop_start=True to run the network loop in a background
        thread; the connection is not usable until the broker has
        accepted it (see wait_for_connection).

        With connect_async=True the connection is made by the network loop,
        which keeps retrying until the broker can be reached.
        """
        local = self.parent.local_broker
        if local:
            # The gateway's own broker on the LAN: fixed login, no cloud
            self.user_id = self.parent.cached_user_id()
            self.client_id = 'pyephember2_{}'.format(int(1000*time.time()))
            host, port = local['host'], local['port']
        else:
            credentials = self.parent.messenging_credentials()
            self.user_id = credentials['user_id']
            self.client_id = '{}_{}'.format(
                credentials['user_id'], str(int(1000*time.time()))
            )
            host, port = self.api_url, self.api_port

        mclient = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, self.client_id)
        self.client = mclient
        self._connect_result = None
        self._user_on_connect = None

        if local:
            if local.get('tls'):
                mclient.tls_set()
            if local.get('username') is not None:
                mclient.username_pw_set(local['username'],
                                        local.get('password'))
        else:
            mclient.tls_set()
            token = credentials['token']
            mclient.username_pw_set("app/{}".format(token), token)

        if callbacks is not None:
            callbacks = dict(callbacks)
            self._user_on_connect = callbacks.pop('on_connect', None)
            for key in callbacks.keys():
                setattr(mclient, key, callbacks[key])
        mclient.on_connect = self._on_connect

        try:
            if connect_async:
                mclient.connect_async(host, port)
            else:
                mclient.connect(host, port)
        except (OSError, ValueError) as err:
            raise EphEmberError(
                "Cannot connect to Ember MQTT broker: {}".format(err)
            ) from err

        if loop_start:
            mclient.loop_start()

        return mclient

    def stop(self):
        """
        Disconnect the MQTT client and stop its network loop
        """
        if not self.client:
            return False
        client = self.client
        try:
            client.disconnect()
        finally:
            client.loop_stop()
            # without a running loop, disconnect() does not close the socket
            sock = client.socket()
            if sock is not None:
                sock.close()
        return True

    def send_zone_commands(self, zone, commands, stop_mqtt=True, timeout=5):
        """
        Bundles the given array of ZoneCommand objects
        to a single MQTT command and sends to the named zone.

        If a single ZoneCommand is given, send just that.

        Returns true if the broker acknowledged the command within the timeout.

        For example, to set target temperature to 19:

          send_zone_command("Zone_name", ZoneCommand('TARGET_TEMP', 19))

        """
        def ints_to_b64_cmd(int_array):
            """
            Convert an array of integers to a byte array and
            return its base64 string in ascii
            """
            return base64.b64encode(bytes(int_array)).decode("ascii")

        if isinstance(commands, ZoneCommand):
            commands = [commands]

        ints_cmd = [x for cmd in commands for x in zone_command_to_ints(zone, cmd)]

        return self._zone_command_b64(
            zone, ints_to_b64_cmd(ints_cmd), stop_mqtt, timeout
        )

    def __init__(self, parent):
        self.api_url = 'eu-base-mqtt.topband-cloud.com'
        self.api_port = 18883

        self.client = None
        self.client_id = None
        self.connect_timeout = 10
        self.user_id = None
        self._last_serial = None
        self._connect_result = None
        self._user_on_connect = None

        self.parent = parent


class EphEmber:
    """
    Interacts with a EphEmber thermostat via API.
    Example usage: t = EphEmber('me@somewhere.com', 'mypasswd')
                   t.get_zone_temperature('myzone') # Get temperature
    """

    # pylint: disable=too-many-public-methods

    def _http(self, endpoint, *, method=requests.post, headers=None,
              send_token=False, data=None, timeout=10):
        """
        Send a request to the http API endpoint
        method should be requests.get or requests.post
        """
        if not headers:
            headers = {}

        if send_token:
            if not self._do_auth():
                raise EphEmberError("Unable to login")
            headers["Authorization"] = self._login_data["data"]["token"]

        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"

        url = "{}{}".format(self.http_api_base, endpoint)

        if data and isinstance(data, dict):
            data = json.dumps(data)

        try:
            response = method(url, data=data, headers=headers, timeout=timeout)
        except requests.exceptions.RequestException as err:
            raise EphEmberError(
                "Cannot connect to Ember: {}".format(err)
            ) from err

        if response.status_code != 200:
            raise EphEmberError(
                "{} response code".format(response.status_code)
            )

        return response

    def _requires_refresh_token(self):
        """
        Check if a refresh of the token is needed
        """
        expires_on = self._login_data["last_refresh"] + \
            datetime.timedelta(seconds=self._refresh_token_validity_seconds)
        refresh = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30)
        return expires_on < refresh

    def _request_token(self, force=False):
        """
        Request a new auth token
        """
        if self._login_data is None:
            raise RuntimeError("Don't have a token to refresh")

        if not force:
            if not self._requires_refresh_token():
                # no need to refresh as token is valid
                return True

        response = self._http(
            "appLogin/refreshAccessToken",
            method=requests.get,
            headers={'Authorization':
                     self._login_data['data']['refresh_token']}
        )

        refresh_data = response.json()

        if 'token' not in (refresh_data.get('data') or {}):
            return False

        self._login_data['data'] = refresh_data['data']
        self._login_data['last_refresh'] = datetime.datetime.now(datetime.timezone.utc)

        return True

    def _login(self):
        """
        Login using username / password and get the first auth token
        """
        self._login_data = None

        response = self._http(
            "appLogin/login",
            data={
                'userName': self._user['username'],
                'password': self._user['password']
            }
        )

        self._login_data = response.json()
        if self._login_data['status'] != 0:
            self._login_data = None
            return False
        self._login_data["last_refresh"] = datetime.datetime.now(datetime.timezone.utc)

        if ('data' in self._login_data
                and 'token' in self._login_data['data']):
            return True

        self._login_data = None
        return False

    def _do_auth(self):
        """
        Do authentication to the system (if required)
        """
        # the live update listener refreshes the token from its own thread
        with self._auth_lock:
            if self._login_data is None:
                return self._login()

            if self._request_token():
                return True

            # refresh token rejected or expired: log in again from scratch
            return self._login()

    def _get_user_details(self):
        """
        Get user details [user/selectUser]
        """
        response = self._http(
            "user/selectUser", method=requests.get,
            send_token=True
        )
        user_details = response.json()
        if user_details['status'] != 0:
            return {}
        return user_details

    def _get_user_id(self, force=False):
        """
        Get user ID
        """
        if not force and self._user['user_id']:
            return self._user['user_id']

        user_details = self._get_user_details()
        data = user_details.get('data', {})
        if 'id' not in data:
            # the login worked, so this is the cloud failing, not the password
            raise EphEmberError("Cannot get user ID")
        self._user['user_id'] = str(data['id'])
        return self._user['user_id']

    def _get_first_gateway_id(self):
        """
        Get the first gatewayid associated with the account
        """
        if not self._homes:
            raise RuntimeError("Cannot get gateway id from list of homes.")
        return self._homes[0]['gatewayid']

    def _send_zone_commands(self, zone, commands):
        """
        Send commands to a zone. If they were sent, update the cached zone
        with the new values and keep serving the cache for a short while,
        because the Ember cloud takes some seconds to report the change
        and would otherwise return the old values.
        """
        if isinstance(commands, ZoneCommand):
            commands = [commands]
        sent = self.messenger.send_zone_commands(zone, commands)
        if sent:
            zone_apply_commands(zone, commands)
            hold_until = datetime.datetime.now() + datetime.timedelta(
                seconds=self.command_settle_seconds
            )
            if (self.NextHomeUpdateDaytime is None
                    or self.NextHomeUpdateDaytime < hold_until):
                self.NextHomeUpdateDaytime = hold_until
        return sent

    def _set_zone_target_temperature(self, zone, target_temperature):
        if zone.get("systemType") == "EMBER-PS2":
            return self._set_ps2_target_temperature(zone, target_temperature)
        if (zone.get("systemType") in _OVERRIDE_SYSTEMS
                and zone_mode(zone) == ZoneMode.AUTO):
            # AUTO keeps the schedule's target in point 6; a changed
            # target goes in point 17 and needs the override set
            return self._send_zone_commands(zone, [
                ZoneCommand('AUTO_OVERRIDE', 1),
                ZoneCommand('TARGET_TEMP', target_temperature, 17),
            ])
        return self._send_zone_commands(
            zone, ZoneCommand('TARGET_TEMP', target_temperature)
        )

    def _set_ps2_target_temperature(self, zone, target_temperature):
        """
        EMBER-PS2 has no AUTO override: the Ember app changes the zone's
        target (point 12) in every mode, and point 6 follows it while
        the schedule is in a comfort period. Outside one, point 6 keeps
        the setback temperature.
        """
        in_comfort = (zone_mode(zone) == ZoneMode.AUTO
                      and _raw_point_value(zone, 6)
                      == _raw_point_value(zone, 12))
        sent = self._send_zone_commands(
            zone, ZoneCommand('TARGET_TEMP', target_temperature, 12)
        )
        if sent and in_comfort:
            zone_apply_points(zone, [(6, int(round(10 * target_temperature)))])
        return sent

    def _set_zone_boost_temperature(self, zone, target_temperature):
        return self._send_zone_commands(
            zone, ZoneCommand('BOOST_TEMP', target_temperature)
        )

    def _set_zone_advance(self, zone, advance=True):
        if advance:
            advance = 1
        else:
            advance = 0
        return self._send_zone_commands(
            zone, ZoneCommand('ADVANCE_ACTIVE', advance)
        )

    def _set_zone_boost(self, zone, boost_temperature, num_hours, timestamp=0):
        """
        Internal method to set zone boost

        num_hours should be 0, 1, 2 or 3

        If boost_temperature is not None, send that

        If timestamp is 0 (or omitted), use current timestamp

        If timestamp is None, do not send timestamp at all.
        (maybe results in permanent boost?)

        On EMBER-TS1, EMBER-TS2, EMBER-PS2 and EMBER-RS the boost points
        are an on/off flag and the time the boost ends. EMBER-PS2 boosts
        for up to 3 hours; the others are capped at an hour.
        """
        system = zone.get("systemType")
        end_time_boost = system in _END_TIME_BOOST_SYSTEMS
        boost_flag = num_hours
        if end_time_boost:
            max_hours = 3 if system in _LONG_BOOST_SYSTEMS else 1
            num_hours = min(num_hours, max_hours)
            boost_flag = min(num_hours, 1)
        cmds = [ZoneCommand('BOOST_HOURS', boost_flag, None)]
        if boost_temperature is not None:
            cmds.append(ZoneCommand('BOOST_TEMP', boost_temperature, None))
        if timestamp is not None:
            if timestamp == 0:
                start = datetime.datetime.now()
                if end_time_boost:
                    start += datetime.timedelta(hours=num_hours)
                timestamp = int(start.timestamp())
            cmds.append(ZoneCommand('BOOST_TIME', timestamp, None))
        return self._send_zone_commands(zone, cmds)

    def _set_zone_mode(self, zone, mode_num, index):
        return self._send_zone_commands(
            zone, ZoneCommand('MODE', mode_num, index)
        )

    # Public interface

    def cached_user_id(self):
        """
        The Ember user ID for MQTT messages, without failing: a local broker
        must keep working while the cloud is down.
        """
        try:
            if self._do_auth():
                return self._get_user_id()
        except (EphEmberError, RuntimeError, OSError) as err:
            _LOGGER.debug("Cannot get Ember user ID: %s", err)
        return self._user['user_id']

    def messenging_credentials(self):
        """
        Credentials required by EphMessenger
        """
        if not self._do_auth():
            raise EphEmberError("Unable to login")

        return {
            'user_id': self._get_user_id(),
            'token': self._login_data["data"]["token"]
        }

    def list_homes(self):
        """
        List the homes available for this user
        """
        response = self._http(
            "homes/list", method=requests.get, send_token=True
        )
        homes = response.json()
        status = homes.get('status', 1)
        if status != 0:
            raise EphEmberError("Error getting home: {}".format(status))

        return homes.get("data", [])

    def get_home_details(self, gateway_id=None, force=False):
        """
        Get the details about a home (API call: homes/detail)
        If no gateway_id is passed, the first gateway found is used.
        """
        if self._home_details and not force:
            return self._home_details

        if gateway_id is None:
            if not self._homes:
                self._homes = self.list_homes()
            gateway_id = self._get_first_gateway_id()

        response = self._http(
            "homes/detail", send_token=True,
            data={"gateWayId": gateway_id}
        )

        home_details = response.json()

        status = home_details.get('status', 1)
        if status != 0:
            raise RuntimeError(
                "Error getting details from home: {}".format(status))

        if "data" not in home_details or "homes" not in home_details["data"]:
            raise RuntimeError(
                "Error getting details from home: no home data found")

        self._home_details = home_details['data']

        return home_details["data"]

    def get_homes(self):
        """
        Get the data about a home (API call: homesVT/zoneProgram).
        """

        if (
            self.NextHomeUpdateDaytime is None
            or datetime.datetime.now() > self.NextHomeUpdateDaytime
        ):
            self._homes = self.list_homes()
        else:
            return self._homes

        for home in self._homes:
            home["zones"] = []
            gateway_id = home["gatewayid"]

            response = self._http(
                "homesVT/zoneProgram", send_token=True, data={"gateWayId": gateway_id}
            )

            homezones = response.json()

            status = homezones.get("status", 1)
            if status != 0:
                raise EphEmberError("Error getting zones from home: {}".format(status))

            if "data" not in homezones:
                raise RuntimeError("Error getting zones from home: no data found")
            if "timestamp" not in homezones:
                raise RuntimeError("Error getting zones from home: no timestamp found")

            for zone in homezones["data"]:
                build_zone_programs(zone)
                zone["timestamp"] = homezones["timestamp"]
                zone["tzinfo"] = self.tz
                home["zones"].append(zone)

        self.NextHomeUpdateDaytime = datetime.datetime.now() + datetime.timedelta(
            seconds=10
        )
        return self._homes

    def get_zones(self):
        """
        Get all zones
        """
        home_data = self.get_homes()
        if not home_data:
            return []

        return home_data

    def get_zone_names(self):
        """
        Get the name of all zones
        """
        zone_names = []
        for home in self.get_zones():
            for zone in home['zones']:
                zone_names.append(zone['name'])

        return zone_names

    def get_zone(self, zoneid):
        """
        Get the information about a particular zone
        """
        for home in self.get_zones():
            for zone in home['zones']:
                if zoneid == zone['zoneid']:
                    return zone

        raise RuntimeError("Unknown zone: %s" % zoneid)

    def is_zone_active(self, zoneid):
        """
        Check if a zone is active
        """
        zone = self.get_zone(zoneid)
        return zone_is_active(zone)

    def is_zone_online(self, zoneid):
        """
        Check if a zone's device is connected to the Ember cloud
        """
        return zone_is_online(self.get_zone(zoneid))

    def is_zone_boiler_on(self, zoneid):
        """
        Check if the named zone's boiler is on and burning fuel (experimental)
        """
        zone = self.get_zone(zoneid)
        return boiler_state(zone) == 2

    def get_zone_temperature(self, zoneid):
        """
        Get the temperature for a zone
        """
        zone = self.get_zone(zoneid)
        return zone_current_temperature(zone)

    def get_zone_target_temperature(self, zoneid):
        """
        Get the temperature for a zone
        """
        zone = self.get_zone(zoneid)
        return zone_target_temperature(zone)

    def get_zone_boost_temperature(self, zoneid):
        """
        Get the boost target temperature for a zone
        """
        zone = self.get_zone(zoneid)
        return zone_boost_temperature(zone)

    def is_boost_active(self, zoneid):
        """
        Check if boost is active for a zone
        """
        zone = self.get_zone(zoneid)
        return zone_is_boost_active(zone)

    def boost_hours(self, zoneid):
        """
        Get the boost duration for a zone, in hours
        """
        zone = self.get_zone(zoneid)
        return zone_boost_hours(zone)

    def boost_timestamp(self, zoneid):
        """
        Get the timestamp recorded for the boost
        """
        zone = self.get_zone(zoneid)
        timestamp = zone_boost_timestamp(zone)
        if timestamp is None:
            return None
        return datetime.datetime.fromtimestamp(timestamp)

    def is_target_temperature_reached(self, zoneid):
        """
        Check if a zone temperature has reached the target temperature
        """
        zone = self.get_zone(zoneid)
        current = zone_current_temperature(zone)
        target = zone_target_temperature(zone)
        if current is None or target is None:
            return None
        return current >= target

    def set_zone_target_temperature(self, zoneid, target_temperature):
        """
        Set the target temperature for a named zone
        """
        zone = self.get_zone(zoneid)
        return self._set_zone_target_temperature(
            zone, target_temperature
        )

    def set_zone_boost_temperature(self, zoneid, target_temperature):
        """
        Set the boost target temperature for a named zone
        """
        zone = self.get_zone(zoneid)
        return self._set_zone_boost_temperature(
            zone, target_temperature
        )

    def set_zone_advance(self, zoneid, advance_state=True):
        """
        Set the advance state for a named zone
        """
        zone = self.get_zone(zoneid)
        return self._set_zone_advance(
            zone, advance_state
        )

    def activate_zone_boost(self, zoneid, boost_temperature=None,
                            num_hours=1, timestamp=0):
        """
        Turn on boost for a named zone

        If boost_temperature is not None, send that

        If timestamp is 0 (or omitted), use current timestamp

        If timestamp is None, do not send timestamp at all.
        (maybe results in permanent boost?)

        """
        return self._set_zone_boost(
            self.get_zone(zoneid), boost_temperature,
            num_hours, timestamp=timestamp
        )

    def deactivate_zone_boost(self, zone):
        """
        Turn off boost for a named zone
        """
        return self.activate_zone_boost(zone, num_hours=0, timestamp=None)

    def set_zone_mode(self, zoneid, mode):
        """
        Set the mode by using the name of the zone
        Supported zones are available in the enum ZoneMode
        """

        assert isinstance(mode, ZoneMode)

        zone = self.get_zone(zoneid)
        modevalue = get_zone_mode_value(zone, mode)
        modeindex = GetPointIndex(zone, PointIndex.MODE)

        return self._set_zone_mode(zone, modevalue, modeindex)

    def get_zone_mode(self, zoneid):
        """
        Get the mode for a zone
        """
        zone = self.get_zone(zoneid)
        return zone_mode(zone)

    def start_listening(self, callback):
        """
        Receive live updates. Keeps an MQTT connection open to the Ember
        cloud and listens to the reports from the gateway (new target
        temperature, current temperature, mode, boiler state...), whether
        they come from this library, the Ember app or the thermostat.

        Each report updates the cached zone (as returned by get_zones /
        get_zone) and then calls callback(zone) from a background thread.
        The connection is re-established, with a fresh token, if it drops.
        """
        self.stop_listening()
        homes = self.get_zones()
        topics = sorted({
            "{}/{}/upload/pointdata".format(zone['productId'], zone['uid'])
            for home in homes for zone in home['zones']
        })
        listener = EphMessenger(self)
        state = {'connected': False}

        def on_connect(client, userdata, flags, reason_code, properties=None):
            # pylint: disable=unused-argument,too-many-arguments
            if getattr(reason_code, 'is_failure', False):
                _LOGGER.debug("Ember live updates refused: %s", reason_code)
                return
            state['connected'] = True
            _LOGGER.debug("Ember live updates connected")
            for topic in topics:
                client.subscribe(topic, 1)

        def on_disconnect(client, userdata, flags, reason_code,
                          properties=None):
            # pylint: disable=unused-argument,too-many-arguments
            if self._listener is not listener:
                return  # stop_listening() was called
            # paho can report the same drop twice; log it once
            if state['connected']:
                state['connected'] = False
                _LOGGER.debug("Ember live updates disconnected: %s",
                              reason_code)
            if self.local_broker:
                return  # fixed login; paho reconnects by itself
            # the token may have expired; reconnect with a fresh one
            try:
                credentials = self.messenging_credentials()
            except RuntimeError as err:
                _LOGGER.debug("Cannot refresh Ember token: %s", err)
                return
            client.username_pw_set(
                "app/{}".format(credentials['token']), credentials['token']
            )

        def on_message(client, userdata, message):
            # pylint: disable=unused-argument
            try:
                zone = self._apply_report(message.payload)
            except (ValueError, KeyError, TypeError) as err:
                _LOGGER.debug("Ignoring Ember report %r: %s",
                              message.payload[:200], err)
                return
            if zone is not None:
                callback(zone)

        self._listener = listener
        client = listener.start(callbacks={
            'on_connect': on_connect,
            'on_disconnect': on_disconnect,
            'on_message': on_message,
        }, connect_async=True)
        client.reconnect_delay_set(min_delay=5, max_delay=300)
        client.loop_start()

    def stop_listening(self):
        """
        Stop receiving live updates
        """
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.stop()

    def is_listening(self):
        """
        Is the live update connection up?
        """
        listener = self._listener
        return bool(listener and listener.client
                    and listener.client.is_connected())

    def _apply_report(self, payload):
        """
        Apply an upload/pointdata report to the cached zone it is about.
        Returns the zone, or None if it is not a known zone.
        """
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', 'replace')
        # the JSON object can be followed by padding
        message, _ = json.JSONDecoder().raw_decode(payload)
        data = message['data']
        if not data.get('pointData'):
            return None
        for home in self._homes or []:
            for zone in home.get('zones', []):
                if zone.get('mac') == data.get('mac'):
                    zone_apply_points(zone, parse_point_data(data['pointData']))
                    return zone
        return None

    def reset_login(self):
        """
        reset the login data to force a re-login
        """
        self._login_data = None

    # Ctor
    def __init__(self, username, password, cache_home=False, tz=None,
                 local_broker=None):
        """
        Performs login and save session cookie.

        local_broker sends commands and receives live updates through an
        MQTT broker on the local network that the gateway is connected to,
        instead of the Ember cloud: a dict with 'host' and optionally
        'port' (default 11883), 'username', 'password' and 'tls'. The
        cloud is still used to log in and to list the homes and zones.

        tz is the home's time zone (a datetime.tzinfo such as
        zoneinfo.ZoneInfo("Europe/Dublin")), used to work out which
        schedule slot is running. If None, this computer's local time
        zone is used.
        """

        if cache_home:
            raise RuntimeError("cache_home not implemented")

        self._login_data = None
        self._auth_lock = threading.RLock()
        self._listener = None
        self._user = {
            'user_id': None,
            'username': username,
            'password': password
        }

        # This is the list of homes / gateways associated with the account.
        self._homes = None

        self._home_details = None

        self.NextHomeUpdateDaytime = None

        # After a command, serve cached (updated) zone data for this long
        self.command_settle_seconds = 30

        self.tz = tz

        self._refresh_token_validity_seconds = 1800

        self.http_api_base = 'https://eu-https.topband-cloud.com/ember-back/'

        self.local_broker = None
        if local_broker:
            self.local_broker = dict(local_broker)
            self.local_broker.setdefault('port', 11883)

        self.messenger = EphMessenger(self)

        if not self._login():
            raise RuntimeError("Unable to login.")


_LOCAL_ZONE_NAMES = {4: "Hot Water"}


class EphEmberLocal(EphEmber):
    """
    Cloud-free access to a gateway that is connected to an MQTT broker on
    the local network (see docs/local-broker.md). No Ember account is used:
    the zones, their readings and their schedules all come from the
    gateway's own reports, and commands go straight to it.

    The broker should keep the gateway's latest reports as retained
    messages under <productId>/<uid>/state/... (the gateway only sends its
    zone list and schedules when it connects); otherwise the zones appear
    the next time the gateway reconnects.

    Zone names are not known to the gateway. Pass names={mac: name} to set
    them; otherwise hot water zones are called "Hot Water" and others
    "Heating" (numbered if there are several). zoneid is the zone's mac,
    unless zone_ids={mac: zoneid} gives another (e.g. to keep the ids a
    cloud setup used).

    Commands wait up to confirm_timeout seconds (default 3) for the
    gateway to report the changed point, and return False if it doesn't
    (e.g. while it is not connected to the broker), so that a change is
    never lost silently.

    Call close() when done.
    """

    # pylint: disable=super-init-not-called
    def __init__(self, local_broker, names=None, tz=None, user_id=None,
                 wait=10, zone_ids=None):  # pylint: disable=too-many-arguments
        self._login_data = None
        self._auth_lock = threading.RLock()
        self._listener = None
        self._user = {'user_id': user_id, 'username': None, 'password': None}
        self._home_details = None
        self.NextHomeUpdateDaytime = None
        self.command_settle_seconds = 30
        self.tz = tz
        self.http_api_base = None
        self.local_broker = dict(local_broker)
        self.local_broker.setdefault('port', 11883)

        self._names = dict(names or {})
        self._zone_ids = dict(zone_ids or {})
        self.confirm_timeout = 3
        self._waiters = {}  # mac -> [(point indexes, threading.Event)]
        self._homes = []
        self._pending_points = {}
        self._pending_programmes = {}
        self._have_programme = set()
        self._lock = threading.RLock()
        self._callback = None
        self._ready = threading.Event()

        self.messenger = EphMessenger(self)
        self._connection = EphMessenger(self)
        client = self._connection.start(callbacks={
            'on_connect': self._on_connect,
            'on_message': self._on_message,
        }, connect_async=True)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.loop_start()
        if wait:
            self._ready.wait(wait)

    # MQTT

    def _on_connect(self, client, userdata, flags, reason_code,
                    properties=None):
        # pylint: disable=unused-argument,too-many-arguments
        if getattr(reason_code, 'is_failure', False):
            _LOGGER.debug("Ember local broker refused: %s", reason_code)
            return
        _LOGGER.debug("Ember local broker connected")
        client.subscribe("+/+/state/#", 1)
        client.subscribe("+/+/upload/#", 1)

    def _on_message(self, client, userdata, message):
        # pylint: disable=unused-argument
        parts = message.topic.split("/")
        if len(parts) < 4 or parts[2] not in ("upload", "state"):
            return
        try:
            payload = message.payload.decode('utf-8', 'replace')
            data = json.JSONDecoder().raw_decode(payload)[0]['data']
            changed = self._apply_local(parts[0], parts[1], parts[3], data)
        except (ValueError, KeyError, TypeError, IndexError) as err:
            _LOGGER.debug("Ignoring Ember report on %s: %s",
                          message.topic, err)
            return
        self._check_ready()
        callback = self._callback
        if callback is not None:
            for zone in changed:
                callback(zone)

    def _apply_local(self, product_id, uid, kind, data):
        """Apply one gateway report; return the zones it changed."""
        with self._lock:
            if kind == "zoneType":
                return [self._local_zone(product_id, uid, device)
                        for device in data["devices"]]
            if kind == "pointdata":
                points = parse_point_data(data["pointData"])
                zone = self._find_zone(data["mac"])
                if zone is None:
                    # not in the zone list yet; keep for when it arrives
                    self._pending_points.setdefault(
                        str(data["mac"]), []).extend(points)
                    return []
                zone_apply_points(zone, points)
                reported = {index for index, _ in points}
                for indexes, event in self._waiters.get(zone["mac"], []):
                    if indexes & reported:
                        event.set()
                return [zone]
            if kind == "programme":
                self._have_programme.add(str(data[0]))
                zone = self._find_zone(data[0])
                if zone is None:
                    self._pending_programmes[str(data[0])] = data[1]
                    return []
                zone["deviceDays"] = _local_device_days(data[1])
                build_zone_programs(zone)
                return [zone]
            if kind == "thermostat":
                zones = [self._find_zone(mac) for mac in data["mac"]]
                zones = [zone for zone in zones if zone is not None]
                for zone in zones:
                    zone["isonline"] = bool(data.get("online", 1))
                return zones
        return []

    def _check_ready(self):
        """Ready once every known zone has its readings and schedule."""
        with self._lock:
            zones = [zone for home in self._homes for zone in home["zones"]]
            if zones and all(zone["pointDataList"] and zone["mac"]
                             in self._have_programme for zone in zones):
                self._ready.set()

    def _find_zone(self, mac):
        for home in self._homes:
            for zone in home["zones"]:
                if zone["mac"] == str(mac):
                    return zone
        return None

    def _local_zone(self, product_id, uid, device):
        """Create or update a zone from a zoneType device entry."""
        mac = str(device["mac"])
        zone = self._find_zone(mac)
        if zone is None:
            home = next((home for home in self._homes
                         if home["gatewayid"] == uid), None)
            if home is None:
                home = {"gatewayid": uid, "name": "Home", "zones": []}
                self._homes.append(home)
            zone = {
                "zoneid": self._zone_ids.get(mac, mac),
                "mac": mac,
                "name": self._names.get(mac)
                or self._default_name(device.get("DType")),
                "deviceType": device.get("DType"),
                "productId": product_id,
                "uid": uid,
                "pointDataList": [],
                "deviceDays": _local_device_days(
                    self._pending_programmes.pop(mac, [])),
                "tzinfo": self.tz,
            }
            build_zone_programs(zone)
            home["zones"].append(zone)
            zone_apply_points(zone, self._pending_points.pop(mac, []))
        zone["deviceType"] = device.get("DType", zone["deviceType"])
        zone["isonline"] = bool(device.get("online", 1))
        return zone

    def _default_name(self, device_type):
        base = _LOCAL_ZONE_NAMES.get(device_type, "Heating")
        taken = {zone["name"] for home in self._homes
                 for zone in home["zones"]}
        name, number = base, 2
        while name in taken:
            name, number = "{} {}".format(base, number), number + 1
        return name

    # EphEmber interface

    def get_homes(self):
        """
        The homes and zones seen on the local broker
        """
        now = int(1000 * time.time())
        with self._lock:
            for home in self._homes:
                for zone in home["zones"]:
                    zone["timestamp"] = now
            return self._homes

    def list_homes(self):
        return [{"gatewayid": home["gatewayid"], "name": home["name"]}
                for home in self.get_homes()]

    def cached_user_id(self):
        return self._user['user_id']

    def messenging_credentials(self):
        raise EphEmberError("No Ember cloud login in local mode")

    def _send_zone_commands(self, zone, commands):
        """
        Send commands over the open connection and wait for the gateway to
        report the changed points. Returns False if it doesn't.
        """
        if isinstance(commands, ZoneCommand):
            commands = [commands]
        connection = self._connection.client
        if connection is None or not connection.is_connected():
            _LOGGER.warning("Not connected to the local broker; %s not "
                            "changed", zone.get("name"))
            return False
        indexes = {
            index for command in commands
            for index, _ in parse_point_data(base64.b64encode(
                bytes(zone_command_to_ints(zone, command))))
        }
        waiter = (indexes, threading.Event())
        mac = zone["mac"]
        with self._lock:
            self._waiters.setdefault(mac, []).append(waiter)
        try:
            self.messenger.client = connection
            self.messenger.user_id = self._user['user_id']
            sent = self.messenger.send_zone_commands(zone, commands)
            confirmed = sent and waiter[1].wait(self.confirm_timeout)
        finally:
            with self._lock:
                self._waiters[mac].remove(waiter)
                if not self._waiters[mac]:
                    del self._waiters[mac]
        if not confirmed:
            _LOGGER.warning("The Ember gateway did not confirm the change "
                            "to %s (is it connected to the broker?)",
                            zone.get("name"))
        # the gateway's report has already updated the cached zone
        return bool(confirmed)

    def start_listening(self, callback):
        """
        Call callback(zone) from a background thread for every report
        """
        self._callback = callback

    def stop_listening(self):
        self._callback = None

    def is_listening(self):
        client = self._connection.client
        return bool(self._callback is not None and client is not None
                    and client.is_connected())

    def close(self):
        """
        Disconnect from the local broker
        """
        self._callback = None
        self._connection.stop()


def _local_device_days(programme):
    """
    Convert the gateway's programme (7 days of [start, end] pairs, Sunday
    first) to the cloud's deviceDays format.
    """
    days = []
    for day_type in range(7):
        slots = programme[day_type] if day_type < len(programme) else []
        day = {"dayType": day_type}
        for number in range(3):
            start, end = slots[number] if number < len(slots) else (0, 0)
            day["p{}".format(number + 1)] = {
                "startTime": start, "endTime": end
            }
        days.append(day)
    return days
