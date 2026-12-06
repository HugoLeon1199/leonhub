"""Remove quote rows dated on a Saturday or Sunday.

HOSE, HNX and UPCOM never trade on weekends, so a weekend-dated row is a copy
of Friday's board stamped with the run date. One such day (2026-12-06, from a
manual Sunday run) entered breadth as a session with 2 advancers and 0
decliners. The collectors now stamp the session date; this clears what the old
stamping left in the cached warehouse and is a no-op afterwards.
"""
from __future__ import annotations

import json

from pipeline.core import warehouse as wh


def run() -> dict:
    con = wh.connect()
    try:
        where = "dayofweek(as_of) IN (0, 6)"  # DuckDB: 0 = Sunday, 6 = Saturday
        found = con.execute(f"SELECT count(*), min(as_of), max(as_of) FROM eq_quote WHERE {where}").fetchone()
        if found[0]:
            con.execute(f"DELETE FROM eq_quote WHERE {where}")
        return {"deleted": found[0], "first": str(found[1]), "last": str(found[2])}
    finally:
        con.close()


if __name__ == "__main__":
    print(json.dumps(run()))
