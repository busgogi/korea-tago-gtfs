"""
gtfsrt.py — dependency-free GTFS-realtime encoder (VehiclePositions only).

Hand-rolled protobuf so the project needs no protoc or third-party bindings.
Field numbers follow gtfs-realtime.proto:

  FeedMessage      header=1 entity=2
  FeedHeader       gtfs_realtime_version=1 incrementality=2 timestamp=3
  FeedEntity       id=1 vehicle=4
  VehiclePosition  trip=1 position=2 current_stop_sequence=3 current_status=4
                   timestamp=5 stop_id=7 vehicle=8
  TripDescriptor   trip_id=1 start_time=2 start_date=3 schedule_relationship=4
                   route_id=5 direction_id=6
  VehicleDescriptor id=1 label=2 license_plate=3
  Position         latitude=1 longitude=2 bearing=3
"""

import struct

# FeedHeader.Incrementality
FULL_DATASET = 0
# VehiclePosition.VehicleStopStatus
INCOMING_AT, STOPPED_AT, IN_TRANSIT_TO = 0, 1, 2
# TripDescriptor.ScheduleRelationship
SCHEDULED, ADDED, UNSCHEDULED, CANCELED = 0, 1, 2, 3


def _varint(value):
    value = int(value)
    if value < 0:
        raise ValueError("negative varint")
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _tag(number, wire_type):
    return _varint((number << 3) | wire_type)


def _uint(number, value):
    return _tag(number, 0) + _varint(value)


def _float(number, value):
    return _tag(number, 5) + struct.pack("<f", value)


def _bytes(number, data):
    return _tag(number, 2) + _varint(len(data)) + data


def _string(number, text):
    return _bytes(number, text.encode("utf-8"))


def vehicle_entity(
    entity_id,
    lat,
    lon,
    timestamp,
    vehicle_id,
    label="",
    license_plate="",
    route_id="",
    trip_id="",
    direction_id=None,
    start_date="",
    start_time="",
    schedule_relationship=None,
    stop_id="",
    stop_sequence=None,
    current_status=None,
    bearing=None,
):
    """One FeedEntity carrying a VehiclePosition. Empty/None fields are omitted."""
    position = _float(1, lat) + _float(2, lon)
    if bearing is not None:
        position += _float(3, bearing)

    trip = b""
    if trip_id:
        trip += _string(1, trip_id)
    if start_time:
        trip += _string(2, start_time)
    if start_date:
        trip += _string(3, start_date)
    if schedule_relationship is not None:
        trip += _uint(4, schedule_relationship)
    if route_id:
        trip += _string(5, route_id)
    if direction_id is not None:
        trip += _uint(6, direction_id)

    vehicle = _string(1, vehicle_id)
    if label:
        vehicle += _string(2, label)
    if license_plate:
        vehicle += _string(3, license_plate)

    body = b""
    if trip:
        body += _bytes(1, trip)
    body += _bytes(2, position)
    if stop_sequence is not None:
        body += _uint(3, stop_sequence)
    if current_status is not None:
        body += _uint(4, current_status)
    body += _uint(5, int(timestamp))
    if stop_id:
        body += _string(7, stop_id)
    body += _bytes(8, vehicle)
    return _string(1, entity_id) + _bytes(4, body)


def feed_message(entities, timestamp):
    """A complete FeedMessage: full-dataset header plus the given entities."""
    header = _string(1, "2.0") + _uint(2, FULL_DATASET) + _uint(3, int(timestamp))
    out = _bytes(1, header)
    for entity in entities:
        out += _bytes(2, entity)
    return out
