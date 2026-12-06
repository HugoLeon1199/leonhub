"""Daily OHLC backfill for VN equities.

Why this exists: the daily board collector captures one snapshot per run, so a
freshly built warehouse holds a single trading date. Every rolling window the
site wants — momentum, a 52-week position, an unusual-move z-score — needs a
price history that does not exist yet, and waiting a month for it to accumulate
is not a plan.

**Sources, tried in order per ticker.** DNSE first, then Vietcap's chart
endpoint one ticker at a time. VPS (`histdatafeed.vps.com.vn`) was the source
until December 2026, when it began answering every request with an HTML error
page locally and timing out from GitHub's runners: a fresh warehouse got no
history at all and breadth/signals published empty. All three agreed to the
share on VGS's last two closes when the switch was made. A source that fails
`SOURCE_FAILURE_LIMIT` tickers in a row is dropped for the rest of the run,
and the run stops only when every source has been dropped, so one dead feed
cannot cost the whole backfill again. Vietcap batches of several tickers now
return an empty list, so it is called with one symbol per request.

Note the separation of concerns: this fills in prices only. Foreign flow has no
free historical source anywhere, so those columns still accumulate forward from
the daily collector — the site is honest about which windows it can fill.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import requests

from pipeline.core.http import HttpClient
from pipeline.core import warehouse as wh

log = logging.getLogger(__name__)

VPS_URL = "https://histdatafeed.vps.com.vn/tradingview/history"
DNSE_URL = "https://services.entrade.com.vn/chart-api/v2/ohlcs/stock"
VCI_URL = "https://trading.vietcap.com.vn/api/chart/OHLCChart/gap-chart"
HEADERS = {
    "Accept": "application/json",
    # A browser-shaped agent: these are TradingView-compatible feeds and a
    # library-looking agent gets less patience from them.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/128.0",
}
VCI_HEADERS = {
    **HEADERS,
    "Content-Type": "application/json",
    "Origin": "https://trading.vietcap.com.vn",
    "Referer": "https://trading.vietcap.com.vn/",
}
# Trading days to request per ticker. 260 is about one calendar year.
DEFAULT_BARS = 260
# Seconds per trading day, padded for weekends and holidays, used to turn a bar
# count into the `from` timestamp the feeds expect.
SECONDS_PER_TRADING_DAY = 86400 * 1.5
# VPS and DNSE quote in thousands of VND (72.2 for a 72,200 VND close); Vietcap
# quotes plain VND. The board collectors write plain VND. Mixing the two in
# eq_quote would put a thousand-fold step in every ticker's history exactly
# where the backfill meets the live rows, wrecking momentum, z-scores and the
# 52-week range at once, so each source states its own scale.
PRICE_SCALE = 1000.0
# Bars are stamped at the session's date in Vietnam, not UTC: the feeds place
# the bar anywhere from 00:00 to 02:00 UTC, and a feed that moved it before
# midnight UTC would shift every date by one.
ICT = timezone(timedelta(hours=7))

DEFAULT_SOURCES = ("dnse", "vietcap")
# Consecutive per-ticker errors at one source that mean "this source stopped
# answering" rather than "these tickers have no history". An unknown ticker is
# not an error: DNSE answers it with a 400 and Vietcap with an empty list, and
# both count as empty.
SOURCE_FAILURE_LIMIT = 15


def _udf_rows(block: Any, scale: float) -> list[dict[str, Any]]:
    """Parse TradingView's UDF shape: parallel arrays t/o/h/l/c/v."""
    if not isinstance(block, dict) or block.get("s") == "no_data":
        return []
    times = block.get("t") or []
    rows = []
    for i, ts in enumerate(times):
        def at(key: str) -> float | None:
            values = block.get(key) or []
            if i >= len(values):
                return None
            try:  # some feeds send every numeric field as a string
                return float(values[i])
            except (TypeError, ValueError):
                return None

        close = at("c")
        if close is None:
            continue
        try:
            seconds = int(float(ts))
        except (TypeError, ValueError):
            continue
        scaled = lambda v: None if v is None else v * scale
        rows.append({
            "t": datetime.fromtimestamp(seconds, tz=ICT).date(),
            "o": scaled(at("o")), "h": scaled(at("h")), "l": scaled(at("l")),
            "c": scaled(close),
            # The feeds carry volume but not traded value; leaving it null is
            # correct, since deriving it from close x volume would understate
            # any session with meaningful intraday range.
            "v": at("v"), "val": None,
        })
    return rows


def _window(bars: int) -> tuple[int, int]:
    now = int(time.time())
    return now - int(bars * SECONDS_PER_TRADING_DAY), now


def fetch_dnse(client: HttpClient, symbol: str, bars: int) -> list[dict[str, Any]]:
    start, end = _window(bars)
    try:
        block = client.get_json(
            DNSE_URL,
            params={"symbol": symbol, "resolution": "1D", "from": start, "to": end},
            headers=HEADERS,
        )
    except requests.HTTPError as exc:
        # DNSE answers a ticker it does not know with 400 "invalid symbol".
        if exc.response is not None and exc.response.status_code == 400:
            return []
        raise
    return _udf_rows(block, PRICE_SCALE)


def fetch_vietcap(client: HttpClient, symbol: str, bars: int) -> list[dict[str, Any]]:
    _, end = _window(bars)
    payload = client.post_json(
        VCI_URL,
        {"timeFrame": "ONE_DAY", "symbols": [symbol], "to": end + 86400, "countBack": bars},
        headers=VCI_HEADERS,
    )
    if not isinstance(payload, list) or not payload:
        return []
    return _udf_rows(payload[0], 1.0)


def fetch_vps(client: HttpClient, symbol: str, bars: int) -> list[dict[str, Any]]:
    start, end = _window(bars)
    block = client.get_json(
        VPS_URL,
        params={"symbol": symbol, "resolution": "D", "from": start, "to": end},
        headers=HEADERS,
    )
    return _udf_rows(block, PRICE_SCALE)


FETCHERS: dict[str, Callable[[HttpClient, str, int], list[dict[str, Any]]]] = {
    "dnse": fetch_dnse,
    "vietcap": fetch_vietcap,
    "vps": fetch_vps,
}


def to_quotes(symbol: str, bars: list[dict[str, Any]], fetched_at: datetime) -> list[dict[str, Any]]:
    """Map bars onto eq_quote.

    `fetched_at` is set to the bar's own date, not now: this is historical data
    and stamping it with the current time would tell a point-in-time query that
    we knew a year of prices at this instant, which is exactly the look-ahead
    the warehouse exists to prevent. Backfilled rows carry no foreign flow —
    that column has no free historical source and stays null rather than zero.
    """
    rows = []
    for bar in bars:
        as_of = bar["t"]
        stamp = datetime(as_of.year, as_of.month, as_of.day, 8, tzinfo=timezone.utc)
        rows.append({
            "symbol": symbol,
            "as_of": as_of,
            "fetched_at": stamp,
            "exchange": None,
            "price": bar["c"],
            "ref_price": None,
            "open_price": bar["o"],
            "high": bar["h"],
            "low": bar["l"],
            "volume": bar["v"],
            "value": bar["val"],
            "listed_share": None,
            "foreign_buy_value": None,
            "foreign_sell_value": None,
            "foreign_buy_vol": None,
            "foreign_sell_vol": None,
        })
    return rows


def collect(
    symbols: list[str] | None = None,
    bars: int = DEFAULT_BARS,
    limit: int | None = None,
    dry_run: bool = False,
    delay: float = 0.35,
    skip_existing: bool = True,
    sources: tuple[str, ...] = DEFAULT_SOURCES,
) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:12]
    started = wh.utcnow()
    # Short timeout on purpose: the endpoint does not refuse a sustained run
    # with an error, it simply stops answering. At the default 30s x 3 retries
    # a single stalled ticker costs 90 seconds, and the whole job silently
    # becomes a queue of timeouts.
    client = HttpClient(delay=delay, retries=1, timeout=12.0)
    live = [name for name in sources if name in FETCHERS]
    if not live:
        raise SystemExit(f"no known source in {sources}; choose from {sorted(FETCHERS)}")
    misses = {name: 0 for name in live}

    con = None if dry_run else wh.connect()
    try:
        if not symbols:
            probe = con or (wh.connect_reader() if wh.DB_PATH.exists() else None)
            if probe is None:
                raise SystemExit(
                    "No warehouse yet. Run `python -m pipeline.sources.vn_equity "
                    "--what board` first so the ticker list exists."
                )
            # Every listed ticker, not only ones seen trading. `price > 0` was
            # the filter here, and it excluded exactly the 850 tickers this
            # backfill exists to fill: a thinly traded UPCOM name that has not
            # matched during the days the board collector has run carries
            # price 0.0 with a real ref_price, so it looks untraded to that
            # test while having a perfectly good history at the source.
            # Suspended shells and funds do return empty, but that costs one
            # request each and is counted as `empty` rather than guessed at.
            symbols = [r[0] for r in probe.execute("""
                SELECT DISTINCT symbol FROM eq_listing
                WHERE symbol IS NOT NULL
                ORDER BY symbol
            """).fetchall()]
            if probe is not con:
                probe.close()

        if skip_existing and con is not None:
            # "Already has history" means more than a handful of dates: the
            # daily collector alone leaves one per ticker, so the threshold has
            # to sit above that but below a full backfill, or a resumed run
            # either redoes everything or skips partially-filled tickers.
            have = {r[0] for r in con.execute("""
                SELECT symbol FROM eq_quote
                GROUP BY symbol HAVING count(DISTINCT as_of) >= 20
            """).fetchall()}
            if have:
                symbols = [s for s in symbols if s not in have]
                log.info("skipping %d tickers that already have history", len(have))

        targets = symbols[:limit] if limit else symbols
        stats: dict[str, Any] = {"targets": len(targets), "ok": 0, "empty": 0,
                                 "failed": 0, "rows": 0, "written": 0,
                                 "by_source": {name: 0 for name in live}, "dropped": []}
        pending: list[dict[str, Any]] = []

        for i, symbol in enumerate(targets, 1):
            history: list[dict[str, Any]] = []
            answered = False
            for name in list(live):
                try:
                    history = FETCHERS[name](client, symbol, bars)
                except Exception as exc:
                    log.debug("%s via %s failed: %s", symbol, name, exc)
                    misses[name] += 1
                    # A run of errors means the source has stopped answering,
                    # not that these tickers are bad: drop it for this run and
                    # let the next source carry on. VPS went this way in
                    # December 2026 and, as the only source, took every ticker
                    # with it.
                    if misses[name] >= SOURCE_FAILURE_LIMIT:
                        log.warning("dropping %s after %d consecutive errors at %s",
                                    name, misses[name], symbol)
                        live.remove(name)
                        stats["dropped"].append(name)
                    continue
                misses[name] = 0
                answered = True
                if history:
                    stats["by_source"][name] += 1
                    break

            if not live:
                log.warning("every source stopped answering at %s; re-run later "
                            "to resume (tickers with history are skipped).", symbol)
                stats["failed"] += 1
                stats["stopped_early"] = True
                break
            if not history:
                if answered:
                    stats["empty"] += 1
                else:
                    stats["failed"] += 1
                continue

            rows = to_quotes(symbol, history, started)
            stats["ok"] += 1
            stats["rows"] += len(rows)
            pending.extend(rows)

            # Flushed every few hundred tickers, not every 20k rows. The source
            # starts refusing after a sustained run, and a job that dies before
            # its first flush loses everything — which is exactly what happened
            # with the larger threshold.
            if con is not None and len(pending) >= 5_000:
                stats["written"] += wh.append(con, "eq_quote", pending)
                pending = []

            if i % 100 == 0:
                log.info("%d/%d tickers (%d ok, %d rows)",
                         i, len(targets), stats["ok"], stats["rows"])

        if con is not None and pending:
            stats["written"] += wh.append(con, "eq_quote", pending)

        stats["elapsed_sec"] = round((wh.utcnow() - started).total_seconds(), 1)
        if con is not None:
            # "ok" only when the pass actually reached the end of the universe.
            # Logging a truncated run as ok is how the last one went unnoticed:
            # run_log said the backfill succeeded while half the market held a
            # single session, and the gap was only found by counting rows.
            wh.log_run(con, run_id, "vn_history", started,
                       "partial" if stats.get("stopped_early") else "ok",
                       rows_in=stats["rows"], rows_new=stats["written"], detail=stats)
        return stats
    finally:
        if con is not None:
            con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill daily OHLC history")
    parser.add_argument("--symbols", help="Comma-separated tickers (default: all traded)")
    parser.add_argument("--bars", type=int, default=DEFAULT_BARS, help="Trading days per ticker")
    parser.add_argument("--limit", type=int, help="Only the first N tickers")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--delay", type=float, default=0.35)
    parser.add_argument("--no-skip", action="store_true", help="Refetch tickers that already have history")
    parser.add_argument("--sources", default=",".join(DEFAULT_SOURCES),
                        help=f"Comma-separated, tried in order (known: {', '.join(FETCHERS)})")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    symbols = [s.strip().upper() for s in args.symbols.split(",")] if args.symbols else None
    sources = tuple(x.strip().lower() for x in args.sources.split(",") if x.strip())
    stats = collect(symbols, args.bars, args.limit, args.dry_run, args.delay, not args.no_skip, sources)
    print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
