"""Hourly watch file for a single held ticker (VGS first).

The watch page answers one question for a holder: is the price where the plan
says to act? It needs today's price during the session, a year of daily bars
for the indicators the plan is written in, and a few sessions of hourly bars.

Nothing here touches the warehouse. The hourly job would otherwise queue behind
the daily writers (DuckDB has one writer) and stop being hourly. It reads the
same free feeds as `vn_history` (DNSE first, Vietcap one symbol per request as
fallback; see docs/source-gotchas.md) and writes one compact JSON per ticker.

Neither feed answers a browser on another origin (no CORS header), which is why
the bars are fetched here and committed rather than fetched by the page.

Size budget: the repo rule is "no candle history in git". This file is the one
bounded exception: 260 daily bars and about 60 hourly bars for one ticker,
~16 KB, rewritten in place. Indicators are computed on 520 bars so EMA200 has
warmed up, but only the last 260 are published.

    python -m pipeline.sources.watch --symbol VGS
    python -m pipeline.sources.watch --symbol VGS --dry-run
    python -m pipeline.sources.watch --seconds-to-next   # for the job's own clock
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

from pipeline.core.http import HttpClient
from pipeline.publish.emit import write_json
from pipeline.sources.vn_history import DNSE_URL, HEADERS, ICT, VCI_HEADERS, VCI_URL

log = logging.getLogger(__name__)

DAILY_BARS = 520          # computed on
DAILY_PUBLISH = 260       # published
HOURLY_SESSIONS = 12      # about 60 hourly bars
PROFILE_SESSIONS = 250    # volume-by-price window
PROFILE_STEP = 500        # VND per price bucket

# HOSE/HNX continuous sessions in ICT. ATC ends 14:45; the board is final a
# few minutes later, so "closed" starts at 14:50.
SESSIONS = ((9 * 60, 11 * 60 + 30), (13 * 60, 14 * 60 + 50))

# When the watch job refreshes, ICT, weekdays. The job keeps this clock itself
# (sleeping between slots) because GitHub's cron on this repo starts hours late
# and drops most slots; see .github/workflows/watch-vgs.yml.
SLOTS = (dtime(9, 30), dtime(10, 30), dtime(11, 35), dtime(13, 30), dtime(14, 30), dtime(15, 5))


def _parse(block: Any, scale: float) -> list[dict[str, Any]]:
    """UDF arrays (t/o/h/l/c/v) to rows with an aware ICT timestamp."""
    if not isinstance(block, dict) or not block.get("t"):
        return []
    out = []
    for i, ts in enumerate(block["t"]):
        try:
            c = float(block["c"][i]) * scale
            row = {
                "t": datetime.fromtimestamp(int(float(ts)), tz=ICT),
                "o": float(block["o"][i]) * scale,
                "h": float(block["h"][i]) * scale,
                "l": float(block["l"][i]) * scale,
                "c": c,
                "v": float(block["v"][i] or 0),
            }
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        out.append(row)
    return out


def fetch_bars(client: HttpClient, symbol: str, frame: str, count: int) -> tuple[list[dict[str, Any]], str]:
    """`frame` is "D" or "H". Returns (bars, source name)."""
    now = int(time.time())
    span = count * 86400 * (1.5 if frame == "D" else 0.4)
    try:
        block = client.get_json(
            DNSE_URL,
            params={"symbol": symbol, "resolution": "1D" if frame == "D" else "1H",
                    "from": int(now - span), "to": now},
            headers=HEADERS,
        )
        bars = _parse(block, 1000.0)
        if bars:
            return bars, "DNSE"
    except Exception as exc:  # noqa: BLE001 - fall through to the next feed
        log.warning("DNSE %s %s failed: %s", symbol, frame, exc)
    payload = client.post_json(
        VCI_URL,
        {"timeFrame": "ONE_DAY" if frame == "D" else "ONE_HOUR", "symbols": [symbol],
         "to": now + 86400, "countBack": count},
        headers=VCI_HEADERS,
    )
    bars = _parse(payload[0], 1.0) if isinstance(payload, list) and payload else []
    return bars, "Vietcap"


def ema(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    k = 2 / (n + 1)
    prev: float | None = None
    for i, v in enumerate(values):
        if i + 1 < n:
            out.append(None)
            continue
        prev = sum(values[i + 1 - n:i + 1]) / n if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def rsi(closes: list[float], n: int = 14) -> float | None:
    """Wilder's RSI on the full series, last value."""
    if len(closes) <= n:
        return None
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def atr(bars: list[dict[str, Any]], n: int = 14) -> float | None:
    if len(bars) <= n:
        return None
    trs = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"]))
           for a, b in zip(bars, bars[1:])]
    value = sum(trs[:n]) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def session_state(now: datetime) -> str:
    now = now.astimezone(ICT)
    if now.weekday() >= 5:
        return "closed"
    minute = now.hour * 60 + now.minute
    if any(a <= minute < b for a, b in SESSIONS):
        return "open"
    if minute < SESSIONS[0][0]:
        return "pre"
    if SESSIONS[0][1] <= minute < SESSIONS[1][0]:
        return "break"
    return "closed"


def next_slot(now: datetime) -> datetime:
    """The first refresh slot strictly after `now` (weekdays only)."""
    now = now.astimezone(ICT)
    for days in range(8):
        day = (now + timedelta(days=days)).date()
        if day.weekday() >= 5:
            continue
        for slot in SLOTS:
            at = datetime.combine(day, slot, tzinfo=ICT)
            if at > now:
                return at
    raise AssertionError("no weekday in eight days")


def volume_profile(bars: list[dict[str, Any]]) -> list[list[float]]:
    """Volume traded per 500-VND bucket of the typical price, last 250 sessions."""
    buckets: dict[int, float] = {}
    for b in bars[-PROFILE_SESSIONS:]:
        typical = (b["h"] + b["l"] + b["c"]) / 3
        key = int(typical // PROFILE_STEP) * PROFILE_STEP
        buckets[key] = buckets.get(key, 0.0) + b["v"]
    return [[k, round(v)] for k, v in sorted(buckets.items())]


def build(symbol: str) -> dict[str, Any]:
    client = HttpClient(delay=0.4, retries=1, timeout=15.0)
    daily, d_src = fetch_bars(client, symbol, "D", DAILY_BARS)
    hourly, h_src = fetch_bars(client, symbol, "H", HOURLY_SESSIONS * 5)
    if len(daily) < 220:
        raise SystemExit(f"{symbol}: only {len(daily)} daily bars; refusing to publish a short history")

    closes = [b["c"] for b in daily]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    last, prev = daily[-1], daily[-2]
    vol20 = sum(b["v"] for b in daily[-21:-1]) / 20  # the 20 sessions before today
    year = daily[-250:]
    now = datetime.now(timezone.utc)

    def r(x: float | None, nd: int = 0) -> float | None:
        return None if x is None else round(x, nd) if nd else round(x)

    payload = {
        "s": symbol,
        "updated_at": now.astimezone(ICT).isoformat(timespec="seconds"),
        "state": session_state(now),
        "src": {"d": d_src, "h": h_src},
        "last": {
            "d": last["t"].date().isoformat(),
            "p": r(last["c"]), "prev": r(prev["c"]),
            "chg": r(last["c"] - prev["c"]),
            "pct": r((last["c"] / prev["c"] - 1) * 100, 2),
            "v": r(last["v"]), "o": r(last["o"]), "h": r(last["h"]), "l": r(last["l"]),
            "t": (hourly[-1]["t"] if hourly and hourly[-1]["t"].date() == last["t"].date()
                  else last["t"]).isoformat(timespec="minutes"),
        },
        "ind": {
            "ema20": r(e20[-1]), "ema50": r(e50[-1]), "ema200": r(e200[-1]),
            "rsi14": r(rsi(closes), 1), "atr14": r(atr(daily)),
            "vol20": r(vol20), "volr": r(last["v"] / vol20, 2) if vol20 else None,
            "hi52": r(max(b["h"] for b in year)), "lo52": r(min(b["l"] for b in year)),
            "chg52": r((last["c"] / year[0]["c"] - 1) * 100, 1),
        },
        # [date, o, h, l, c, v, ema20, ema50, ema200]
        "d": [[b["t"].date().isoformat(), r(b["o"]), r(b["h"]), r(b["l"]), r(b["c"]), r(b["v"]),
               r(e20[i]), r(e50[i]), r(e200[i])]
              for i, b in enumerate(daily)][-DAILY_PUBLISH:],
        # [ICT "YYYY-MM-DD HH:MM", o, h, l, c, v]
        "h": [[b["t"].strftime("%Y-%m-%d %H:%M"), r(b["o"]), r(b["h"]), r(b["l"]), r(b["c"]), r(b["v"])]
              for b in hourly],
        "vp": volume_profile(daily),
    }
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Write data/watch/<symbol>.json")
    parser.add_argument("--symbol", default="VGS")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--seconds-to-next", action="store_true",
                        help="print whole seconds until the next refresh slot and exit")
    args = parser.parse_args()
    if args.seconds_to_next:
        now = datetime.now(timezone.utc)
        print(int((next_slot(now) - now).total_seconds()) + 1)
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    payload = build(args.symbol.upper())
    if args.dry_run:
        print(json.dumps({k: payload[k] for k in ("s", "updated_at", "state", "src", "last", "ind")},
                         ensure_ascii=False, indent=1))
        print("daily", len(payload["d"]), "hourly", len(payload["h"]), "vp", len(payload["vp"]))
        return
    path = write_json(f"watch/{args.symbol.lower()}.json", payload)
    print(json.dumps({"path": str(path), "last": payload["last"], "ind": payload["ind"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
