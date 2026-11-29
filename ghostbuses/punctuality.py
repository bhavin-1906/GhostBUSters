"""Turn the collector's stop visits into observed times at three checkpoints.

The live feeds attach a stop to every vehicle, and the moment that stop changes
is, to within one poll, the moment the vehicle reached a stop. Which stop
depends on the operator (Feed.stop_is_next):

  stop ahead (Carris Metropolitana): the vehicle reached S when it stopped
      reporting S; it left the first stop when it stopped reporting it.
  stop just passed (Carris): the vehicle reached S when it started reporting
      S. Leaving the first stop cannot be seen, so it is not timed.

For each trip we keep that moment for its first stop (departure), a middle
stop and its last stop, and later compare them with the timetable.
"""
from __future__ import annotations

import sqlite3

from .feeds import FEEDS

HALF_POLL_S = 30   # a target change is noticed up to one poll late; split the difference
MIN_STOPS_SEEN = 3  # stops a vehicle must report before "didn't finish" can be concluded
SETTLE_S = 120     # a visit still open this close to the end of collection is not trusted

EARLY_S, LATE_S = -60, 300          # on time: up to 1 min early, up to 5 min late
PLAUSIBLE = (-30 * 60, 90 * 60)     # anything outside is a mismatch, not a delay
PASS_SHARE = 0.70                   # on-time share that earns a 10
FIRM_CHECKPOINTS = 20               # below this a grade is shown but marked provisional


def classify(delay_s: int) -> str | None:
    if not PLAUSIBLE[0] <= delay_s <= PLAUSIBLE[1]:
        return None
    return "early" if delay_s < EARLY_S else "late" if delay_s > LATE_S else "ontime"


def grade(ontime: int, n: int) -> int | None:
    """Mark out of 20, as in Portuguese school exams: the on-time share scaled to 1-20.

    PASS_SHARE of timings on time earns the pass mark of 10; every timing on time earns 20.
    The scale is linear below the pass mark and linear above it.
    """
    if n < 1:
        return None
    share = ontime / n
    if share < PASS_SHARE:
        return max(1, min(9, round(10 * share / PASS_SHARE)))  # never rounds up to a pass
    else:
        mark = 10 + 10 * (share - PASS_SHARE) / (1 - PASS_SHARE)
    return max(1, round(mark))


def fill_observations(con: sqlite3.Connection,
                      checkpoints: dict[tuple[str, str], tuple]) -> int:
    """Set sightings.obs_* from the visits table. checkpoints: (feed, trip_id) -> stop ids."""
    end = dict(con.execute("SELECT feed, max(ts) FROM polls GROUP BY feed"))
    visits: dict[tuple, list] = {}
    for feed, trip, fs, stop, t_in, t_out, stopped in con.execute(
        "SELECT feed, trip_id, first_seen, stop_id, t_in, t_out, stopped_ts FROM visits "
        "ORDER BY feed, trip_id, first_seen, visit"
    ):
        visits.setdefault((feed, trip, fs), []).append((stop, t_out, stopped, t_in))

    updates = []
    for (feed, trip, fs), vs in visits.items():
        cp = checkpoints.get((feed, trip))
        if not cp:
            continue
        first, mid, last, tail = cp
        # Did the trip get near its end? Unknown while it may still be running.
        finished = None
        if tail:
            if any(v[0] in tail for v in vs):
                finished = 1
            elif len(vs) >= MIN_STOPS_SEEN and vs[-1][1] < end.get(feed, 0) - SETTLE_S:
                # Only when the vehicle's stop was visibly updating; some vehicles
                # report one stale stop for a whole trip, which proves nothing.
                finished = 0
        if not FEEDS[feed].stop_is_next:
            # Visit 0 began before we were watching, so it cannot be timed.
            at_mid = next((vs[i][3] - HALF_POLL_S for i in range(1, len(vs)) if vs[i][0] in mid), None)
            at_last = vs[-1][3] - HALF_POLL_S if len(vs) > 1 and vs[-1][0] in last else None
            updates.append((None, at_mid, at_last, finished, feed, trip, fs))
            continue
        horizon = end.get(feed, 0) - SETTLE_S

        def reached(i: int, by_target_change: bool) -> int | None:
            # Visit 0 is whatever the vehicle was doing when we first saw it (it may
            # have been parked at this stop for a long time), so it cannot be timed.
            if i == 0:
                return None
            stop, t_out, stopped, _ = vs[i]
            if stopped:
                return stopped
            closed = i < len(vs) - 1 or t_out < horizon
            return t_out + HALF_POLL_S if by_target_change and closed else None

        obs_first = obs_mid = obs_last = None
        # Departure: we must have watched the vehicle sit at the first stop and then leave it.
        if vs[0][0] in first and len(vs) > 1:
            obs_first = vs[0][1] + HALF_POLL_S
        for i in range(1, len(vs)):
            if vs[i][0] in mid:
                obs_mid = reached(i, True)
                break
        # Arrival at the last stop only counts when the feed reports the vehicle
        # stopped there: a finished vehicle can keep its trip and target for a
        # whole layover, so "target stopped changing" would read as very late.
        if vs[-1][0] in last:
            obs_last = reached(len(vs) - 1, False)
        updates.append((obs_first, obs_mid, obs_last, finished, feed, trip, fs))
    with con:
        con.executemany(
            "UPDATE sightings SET obs_first=?, obs_mid=?, obs_last=?, finished=? "
            "WHERE feed=? AND trip_id=? AND first_seen=?", updates)
    return len(updates)


def checkpoint(first: str, mid: str, last: str, stops_end: str | None) -> tuple:
    """Each stop is stored as "id|alias|..."; return a set of acceptable ids per checkpoint."""
    ids = lambda s: frozenset((s or "").split("|"))
    tail = frozenset(i for s in (stops_end or "").split() for i in s.split("|"))
    return (ids(first), ids(mid), ids(last), tail)


def checkpoints_from_db(con: sqlite3.Connection) -> dict[tuple[str, str], tuple]:
    return {
        (feed, trip): checkpoint(a, b, c, tail)
        for feed, trip, a, b, c, tail in con.execute(
            "SELECT feed, trip_id, stop_first, stop_mid, stop_last, stops_end FROM scheduled "
            "WHERE stop_first IS NOT NULL ORDER BY service_date")
    }
