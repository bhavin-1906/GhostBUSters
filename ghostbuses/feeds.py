"""Feed definitions and realtime fetchers.

Each feed has a GTFS schedule zip and a live vehicle-positions endpoint whose
trip_id values match the schedule's trips.txt.
"""
from __future__ import annotations

import hashlib
import json
import re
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

    # True when the timetable writes trips after midnight as 00:xx on the same
    # service day (really the end of that day's service, i.e. the next calendar
    # day) instead of the standard 24:xx. Checked against live sightings.
    after_midnight_as_early: bool = False
    # Lines left out of the report (regex on the public line number), and why.
    exclude_lines: str = ""
    exclude_reason: str = ""
    alerts_url: str = ""   # service alerts, GTFS-RT style JSON
    demand_url: str = ""   # passengers (ticket validations) per line per day

    def alerts(self) -> list[tuple]:
        """(id, start, end, cause, effect, header, lines) for each published alert."""
        if not self.alerts_url:
            return []
        out = []
        for a in json.loads(http_get(self.alerts_url)):
            text = lambda k: next((t["text"] for t in (a.get(k) or {}).get("translation", [])), "")
            # route_id looks like "[LA77N]1528_0"; the public line number is 1528
            lines = sorted({m.group(1) for e in a.get("informed_entity", [])
                            if (m := re.search(r"([^\]\[]+?)_\d+$", e.get("route_id") or ""))})
            for p in a.get("active_period") or [{}]:
                key = f"{text('header_text')}|{p.get('start')}|{' '.join(lines)}"
                out.append((hashlib.sha1(key.encode()).hexdigest()[:12], p.get("start"), p.get("end"),
                            a.get("cause", ""), a.get("effect", ""), text("header_text"), " ".join(lines)))
        return out

    def demand(self, days: int = 35) -> list[tuple[str, str, int]]:
        """(service_date, line, passengers) for the most recent days."""
        if not self.demand_url:
            return []
        items = json.loads(http_get(self.demand_url, timeout=600))
        recent = set(sorted({day for item in items for day in item["data"]})[-days:])
        return [(day.replace("-", ""), item["properties"]["line_id"], int(item["data"][day]["qty"] or 0))
                for item in items for day in item["data"] if day in recent]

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
            alerts_url="https://api.carrismetropolitana.pt/v2/alerts",
            demand_url="https://api.carrismetropolitana.pt/v2/metrics/demand/by_line",
        ),
        Feed(
            "carris", "Carris",
            "https://gateway.carris.pt/gateway/gtfs/api/v2.11/GTFS",
            "https://gateway.carris.pt/gateway/gtfs/api/v2.11/GTFS/realtime/vehiclepositions",
            _gtfs_rt,
            stop_is_next=False,
            after_midnight_as_early=True,
            # Carris labels every route as a bus in its timetable; its trams (12E, 15E,
            # 18E, 24E, 25E, 28E) and funiculars and lift (51E-55E) all end in "E".
            exclude_lines=r"E$",
            exclude_reason="elétricos, ascensores e Elevador de Santa Justa",
        ),
    ]
}
