"""Feed definitions and realtime fetchers.

Each feed has a GTFS schedule zip and a live vehicle-positions endpoint whose
trip_id values match the schedule's trips.txt.
"""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterator, NamedTuple

USER_AGENT = "ghost-buses-lisboa/0.1"


class Vehicle(NamedTuple):
    trip_id: str
    route_id: str
    vehicle_id: str
    ts: int  # unix seconds of the position report
    lat: float
    lon: float
    stop_id: str = ""   # the stop the vehicle is at or heading to
    stopped: bool = False


def http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _stop(stop_id) -> str:
    stop_id = str(stop_id or "")
    return "" if stop_id.startswith("UNAVAILABLE") else stop_id


def _carris_metropolitana(url: str) -> Iterator[Vehicle]:
    for v in json.loads(http_get(url)):
        if not v.get("trip_id") or not v.get("timestamp"):
            continue
        yield Vehicle(
            v["trip_id"], v.get("route_id") or "", str(v.get("id") or ""),
            int(v["timestamp"] / 1000), float(v.get("lat") or 0), float(v.get("lon") or 0),
            _stop(v.get("stop_id")), v.get("current_status") == "STOPPED_AT",
        )


def _gtfs_rt(url: str) -> Iterator[Vehicle]:
    from google.transit import gtfs_realtime_pb2

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(http_get(url))
    for e in feed.entity:
        v = e.vehicle
        if not v.trip.trip_id or not v.timestamp:
            continue
        yield Vehicle(
            v.trip.trip_id, v.trip.route_id, v.vehicle.id or e.id,
            int(v.timestamp), v.position.latitude, v.position.longitude,
            v.stop_id, v.current_status == gtfs_realtime_pb2.VehiclePosition.STOPPED_AT,
        )


@dataclass(frozen=True)
class Feed:
    key: str
    name: str
    gtfs_url: str
    vehicles_url: str
    fetch: Callable[[str], Iterator[Vehicle]]
    # What a vehicle's stop_id means, measured against stop coordinates: the stop
    # ahead of it (True) or the stop it has just passed (False).
    stop_is_next: bool = True
    # The operator's own published count of scheduled vs. run trips per line and day.
    official_url: str = ""

    def official(self) -> list[tuple[str, str, int, int]]:
        """(service_date, line, scheduled trips, trips the operator counts as run)."""
        if not self.official_url:
            return []
        return [(str(r["operational_date"]), r["route_short_name"],
                 int(r["total_trip_count"]), int(r["pass_trip_count"]))
                for r in json.loads(http_get(self.official_url))["data"]]

    def vehicles(self) -> list[Vehicle]:
        return list(self.fetch(self.vehicles_url))


FEEDS: dict[str, Feed] = {
    f.key: f
    for f in [
        Feed(
            "cm", "Carris Metropolitana",
            "https://api.carrismetropolitana.pt/v2/gtfs",
            "https://api.carrismetropolitana.pt/v2/vehicles",
            _carris_metropolitana,
            official_url="https://api.carrismetropolitana.pt/v2/metrics/service/all",
        ),
        Feed(
            "carris", "Carris",
            "https://gateway.carris.pt/gateway/gtfs/api/v2.11/GTFS",
            "https://gateway.carris.pt/gateway/gtfs/api/v2.11/GTFS/realtime/vehiclepositions",
            _gtfs_rt,
            stop_is_next=False,
        ),
    ]
}
