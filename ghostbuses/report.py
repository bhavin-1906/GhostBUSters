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

from . import punctuality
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
    return {"scheduled": 0, "ran": 0, "stationary": 0, "ghost": 0,
            "checkpoints": 0, "early": 0, "ontime": 0, "late": 0}


def _finish(bucket: dict, delays: list[int] | None = None) -> None:
    bucket["grade"] = punctuality.grade(bucket["ontime"], bucket["checkpoints"])
    if delays:
        bucket["median_delay_s"] = sorted(delays)[len(delays) // 2]


def analyse(con: sqlite3.Connection, feed: str, start: str | None, end: str | None, max_gap: int) -> dict:
    polls = [r[0] for r in con.execute("SELECT ts FROM polls WHERE feed=? ORDER BY ts", (feed,))]
    segs = covered_segments(polls, max_gap)
    seg_starts = [s for s, _ in segs]

    seen: dict[str, list[tuple]] = defaultdict(list)
    for tid, a, b, disp, o1, o2, o3 in con.execute(
        "SELECT trip_id, first_seen, last_seen, max_disp_m, obs_first, obs_mid, obs_last "
        "FROM sightings WHERE feed=?", (feed,)
    ):
        seen[tid].append((a, b, disp, o1, o2, o3))

    lines: dict[str, dict] = {}
    trips: list[tuple[str, int, str, str, list[int]]] = []
    line_delays: dict[str, list[int]] = defaultdict(list)
    not_evaluable = 0
    q = "SELECT service_date, trip_id, line, line_name, start_ts, end_ts, mid_ts FROM scheduled WHERE feed=?"
    args: list = [feed]
    if start:
        q, args = q + " AND service_date>=?", args + [start]
    if end:
        q, args = q + " AND service_date<=?", args + [end]
    for date, tid, line, name, s, e, mid in con.execute(q, args):
        i = bisect.bisect_right(seg_starts, s) - 1
        if i < 0 or e > segs[i][1]:
            not_evaluable += 1
            continue
        runs = [r for r in seen.get(tid, ()) if r[0] <= e + LATE_S and r[1] >= s - EARLY_S]
        status = "ghost" if not runs else "ran" if max(r[2] for r in runs) >= MOVED_M else "stationary"
        ln = lines.setdefault(line, {"line": line, "name": name, **_blank()})
        ln["scheduled"] += 1
        ln[status] += 1
        # Punctuality: observed minus scheduled time at each checkpoint we caught.
        delays = []
        if status == "ran":
            for due, i in ((s, 3), (mid, 4), (e, 5)):
                obs = next((r[i] for r in runs if r[i]), None)
                if obs and due and punctuality.classify(obs - due):
                    delays.append(obs - due)
        line_delays[line] += delays
        trips.append((line, datetime.fromtimestamp(s, TZ).hour, date, status, delays))

    # A line on which no vehicle was ever seen moving (on any trip, checked or
    # not) is not being tracked at all
    # (e.g. Carris' funiculars and the Santa Justa lift). Calling its whole
    # timetable "ghost" would be wrong, so it is listed separately and left out
    # of every total.
    moving = {line for (line,) in con.execute(
        "SELECT DISTINCT s.line FROM sightings g JOIN scheduled s "
        "ON s.feed=g.feed AND s.trip_id=g.trip_id WHERE g.feed=? AND g.max_disp_m>=?",
        (feed, MOVED_M))}
    for ln in lines.values():
        ln["untracked"] = ln["line"] not in moving
    totals, hours, days = _blank(), defaultdict(_blank), defaultdict(_blank)
    all_delays: list[int] = []
    weekdays = [_blank() for _ in range(7)]  # Monday first, by service date
    weekday_delays: list[list[int]] = [[] for _ in range(7)]
    for line, hour, date, status, delays in trips:
        tracked = not lines[line]["untracked"]
        dow = datetime.strptime(date, "%Y%m%d").weekday()
        for bucket in (lines[line], *((totals, hours[hour], days[date], weekdays[dow]) if tracked else ())):
            if bucket is not lines[line]:
                bucket["scheduled"] += 1
                bucket[status] += 1
            for d in delays:
                bucket["checkpoints"] += 1
                bucket[punctuality.classify(d)] += 1
        if tracked:
            all_delays += delays
            weekday_delays[dow] += delays
    for ln in lines.values():
        _finish(ln, line_delays[ln["line"]])
    _finish(totals, all_delays)
    for b, d in zip(weekdays, weekday_delays):
        _finish(b, d)
    for b in (*hours.values(), *days.values()):
        _finish(b)

    return {
        "name": FEEDS[feed].name,
        "polls": len(polls),
        "covered": [{"from": a, "to": b} for a, b in segs],
        "not_evaluable": not_evaluable,
        "totals": totals,
        "lines": sorted(lines.values(), key=lambda l: l["line"]),
        "hours": [{"hour": h, **v} for h, v in sorted(hours.items())],
        "weekdays": [{"weekday": i, **v} for i, v in enumerate(weekdays)],
        "days": [{"date": d, **v} for d, v in sorted(days.items())],
    }


def run(con: sqlite3.Connection, feeds: list[str], start: str | None, end: str | None,
        max_gap: int, out_dir: str) -> None:
    if con.execute("SELECT 1 FROM visits LIMIT 1").fetchone():  # a collector's own database
        punctuality.fill_observations(con, punctuality.checkpoints_from_db(con))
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
        ot = 100 * t["ontime"] / t["checkpoints"] if t["checkpoints"] else 0
        print(f"{d['name']}: {t['scheduled']} evaluable trips, {t['ran']} ran, "
              f"{t['stationary']} stationary, {t['ghost']} ghost ({pct:.1f}%); "
              f"{d['not_evaluable']} not evaluable; on time at {t['ontime']}/{t['checkpoints']} "
              f"checkpoints ({ot:.1f}%)")
    print(f"wrote {out/'report.json'} and {out/'index.html'}")
