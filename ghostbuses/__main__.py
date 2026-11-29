from __future__ import annotations

import argparse

from . import archive, collect, db, report, schedule
from .feeds import FEEDS


def main() -> None:
    p = argparse.ArgumentParser(prog="ghostbuses")
    p.add_argument("--db", default="data/ghostbuses.sqlite")
    p.add_argument("--feeds", default=",".join(FEEDS), help="comma-separated: " + ", ".join(FEEDS))
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="poll live vehicle positions")
    c.add_argument("--loop", type=int, metavar="SECONDS", help="poll repeatedly at this interval")
    c.add_argument("--duration", type=int, metavar="SECONDS", help="with --loop, stop after this long")

    s = sub.add_parser("schedule", help="snapshot today's (and tomorrow's) scheduled trips")
    s.add_argument("--dates", help="comma-separated YYYYMMDD (default: today,tomorrow in Lisbon)")

    r = sub.add_parser("report", help="compare scheduled vs. observed trips")
    r.add_argument("--from", dest="start", help="YYYYMMDD service date (default: all)")
    r.add_argument("--to", dest="end", help="YYYYMMDD service date (default: all)")
    r.add_argument("--max-gap", type=int, default=300,
                   help="seconds without a successful poll that make a trip not evaluable")
    r.add_argument("--out", default="out", help="output directory for report.json / index.html")

    e = sub.add_parser("export", help="write this database to the flat-file archive")
    e.add_argument("--archive", required=True)
    e.add_argument("--run", default="local", help="unique id for this collector run")

    b = sub.add_parser("build", help="load the flat-file archive into the database")
    b.add_argument("--archive", required=True)
    b.add_argument("--since", help="YYYYMMDD: skip older archive days")

    a = p.parse_args()
    con = db.connect(a.db)
    feeds = a.feeds.split(",")
    if a.cmd == "collect":
        collect.run(con, feeds, a.loop, a.duration)
    elif a.cmd == "schedule":
        schedule.run(con, feeds, a.dates.split(",") if a.dates else None)
    elif a.cmd == "export":
        archive.export(con, a.archive, a.run)
    elif a.cmd == "build":
        archive.build(con, a.archive, a.since)
    else:
        report.run(con, feeds, a.start, a.end, a.max_gap, a.out)


if __name__ == "__main__":
    main()
