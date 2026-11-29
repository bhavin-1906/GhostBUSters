"""Compare scheduled trips with what the live feeds showed.

A scheduled trip is *evaluable* only if the collector was polling for its whole
scheduled span (no gap longer than --max-gap). Each evaluable trip is then:
  ran         its trip_id appeared in the live feed and the vehicle moved
  stationary  its trip_id appeared but the vehicle never moved >= 200 m
  ghost       its trip_id never appeared
Lines where no trip was ever seen moving are reported as untracked instead.
"""
from __future__ import annotations

import bisect
import json
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from .feeds import FEEDS
from .schedule import TZ

EARLY_S, LATE_S = 30 * 60, 60 * 60  # how far outside its scheduled span a trip may be seen
MOVED_M = 200


def covered_segments(polls: list[int], max_gap: int) -> list[tuple[int, int]]:
    segs: list[tuple[int, int]] = []
    for t in polls:
        if segs and t - segs[-1][1] <= max_gap:
            segs[-1] = (segs[-1][0], t)
        else:
            segs.append((t, t))
    return segs


def _blank() -> dict:
    return {"scheduled": 0, "ran": 0, "stationary": 0, "ghost": 0}


def analyse(con: sqlite3.Connection, feed: str, start: str | None, end: str | None, max_gap: int) -> dict:
    polls = [r[0] for r in con.execute("SELECT ts FROM polls WHERE feed=? ORDER BY ts", (feed,))]
    segs = covered_segments(polls, max_gap)
    seg_starts = [s for s, _ in segs]

    seen: dict[str, list[tuple[int, int, float]]] = defaultdict(list)
    for tid, a, b, disp in con.execute(
        "SELECT trip_id, first_seen, last_seen, max_disp_m FROM sightings WHERE feed=?", (feed,)
    ):
        seen[tid].append((a, b, disp))

    lines: dict[str, dict] = {}
    trips: list[tuple[str, int, str, str]] = []
    not_evaluable = 0
    q = "SELECT service_date, trip_id, line, line_name, start_ts, end_ts FROM scheduled WHERE feed=?"
    args: list = [feed]
    if start:
        q, args = q + " AND service_date>=?", args + [start]
    if end:
        q, args = q + " AND service_date<=?", args + [end]
    for date, tid, line, name, s, e in con.execute(q, args):
        i = bisect.bisect_right(seg_starts, s) - 1
        if i < 0 or e > segs[i][1]:
            not_evaluable += 1
            continue
        runs = [r for r in seen.get(tid, ()) if r[0] <= e + LATE_S and r[1] >= s - EARLY_S]
        status = "ghost" if not runs else "ran" if max(r[2] for r in runs) >= MOVED_M else "stationary"
        ln = lines.setdefault(line, {"line": line, "name": name, **_blank()})
        ln["scheduled"] += 1
        ln[status] += 1
        trips.append((line, datetime.fromtimestamp(s, TZ).hour, date, status))

    # A line on which no trip was ever seen moving is not being tracked at all
    # (e.g. Carris' funiculars and the Santa Justa lift). Calling its whole
    # timetable "ghost" would be wrong, so it is listed separately and left out
    # of every total.
    for ln in lines.values():
        ln["untracked"] = ln["ran"] == 0
    totals, hours, days = _blank(), defaultdict(_blank), defaultdict(_blank)
    for line, hour, date, status in trips:
        if lines[line]["untracked"]:
            continue
        for bucket in (totals, hours[hour], days[date]):
            bucket["scheduled"] += 1
            bucket[status] += 1

    return {
        "name": FEEDS[feed].name,
        "polls": len(polls),
        "covered": [{"from": a, "to": b} for a, b in segs],
        "not_evaluable": not_evaluable,
        "totals": totals,
        "lines": sorted(lines.values(), key=lambda l: l["line"]),
        "hours": [{"hour": h, **v} for h, v in sorted(hours.items())],
        "days": [{"date": d, **v} for d, v in sorted(days.items())],
    }


def run(con: sqlite3.Connection, feeds: list[str], start: str | None, end: str | None,
        max_gap: int, out_dir: str) -> None:
    data = {
        "generated": int(time.time()),
        "max_gap_s": max_gap,
        "feeds": {f: analyse(con, f, start, end, max_gap) for f in feeds},
    }
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    (out / "report.json").write_text(payload, encoding="utf-8")
    template = (Path(__file__).parent / "report_template.html").read_text(encoding="utf-8")
    (out / "index.html").write_text(
        "<!doctype html>\n<html lang=\"en\">\n" + template.replace("/*__DATA__*/null", payload.replace("</", "<\\/")), encoding="utf-8"
    )
    for f, d in data["feeds"].items():
        t = d["totals"]
        pct = 100 * t["ghost"] / t["scheduled"] if t["scheduled"] else 0
        print(f"{d['name']}: {t['scheduled']} evaluable trips, {t['ran']} ran, "
              f"{t['stationary']} stationary, {t['ghost']} ghost ({pct:.1f}%); "
              f"{d['not_evaluable']} not evaluable")
    print(f"wrote {out/'report.json'} and {out/'index.html'}")
