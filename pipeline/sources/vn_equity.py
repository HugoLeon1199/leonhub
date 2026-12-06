"""Vietnamese equity collector on Vietcap (VCI) public services, called directly.

Why VCI and not TCBS: TCBS's public REST endpoints answer 403 from this
network, so building on them would leave the pipeline dark without warning.
VCI serves the full market board for ~1,750 tickers in about 9.5 seconds.

What this collects that a price snapshot cannot give you:
- `foreign_buy_value` / `foreign_sell_value` per ticker, which makes daily and
  rolling foreign net flow a first-class column rather than a separate product.
- `Finance.ratio()`, a quarterly fundamentals panel reaching back to 2018 (54
  metrics), which is what turns a screener into factor ranking and lets a
  valuation be expressed as a percentile of a ticker's own history.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
import uuid
import warnings
from datetime import date, datetime
from typing import Any

from pipeline.core import warehouse as wh
from pipeline.core.http import HttpClient

log = logging.getLogger(__name__)

# Vietcap's own services, called directly. Field names were probed 2026-12-06
# (VGS: refPrice 19100, accumulatedValue 8877.55 = millions of VND).
VCI_SYMBOLS_URL = "https://trading.vietcap.com.vn/api/price/symbols/getAll"
VCI_BOARD_URL = "https://trading.vietcap.com.vn/api/price/symbols/getList"
VCI_SEARCH_URL = "https://iq.vietcap.com.vn/api/iq-insight-service/v2/company/search-bar?language=1"
VCI_HEADERS = {
    "Accept": "application/json",
    "Referer": "https://trading.vietcap.com.vn/",
    "Origin": "https://trading.vietcap.com.vn",
}
VCI_IQ_HEADERS = {"Referer": "https://iq.vietcap.com.vn/", "Origin": "https://iq.vietcap.com.vn"}

# vnstock prints promotional banners on import and warns liberally; neither is
# useful in CI logs.
os.environ.setdefault("ACCEPT_TC", "tôi đồng ý")
warnings.filterwarnings("ignore")

BOARD_BATCH = 300  # tickers per price_board call
SOURCE = "VCI"
# vnstock rate limits by account tier, and the ceiling that matters is the one
# for an unauthenticated caller: **20 requests/minute as Guest**, not the 60
# its marketing copy quotes (60 requires a free registered API key). Tripping it
# blocks for a full 60 seconds, so a fast pass that dies partway is strictly
# worse than a paced one. 3.1s/ticker keeps us under the Guest ceiling and puts
# a full-market fundamentals pass at roughly 90 minutes.
#
# Set VNSTOCK_RPM if the run is authenticated for a higher tier.
_RPM = int(os.environ.get("VNSTOCK_RPM", "20"))
RATE_LIMIT_SLEEP = 60.0 / _RPM + 0.1
RATE_LIMIT_BACKOFF = 65.0  # the limiter's own stated cooldown


def _million_vnd_to_vnd(value: Any) -> float | None:
    """Normalise VCI turnover to plain VND, the unit `eq_quote.value` holds.

    Two sources write this column and they disagree on scale, so the conversion
    belongs here rather than in every reader that later ranks by money flow.
    """
    if value is None or (isinstance(value, float) and value != value):
        return None
    try:
        return float(value) * 1e6
    except (TypeError, ValueError):
        return None


def _session_date(value: Any) -> date | None:
    """Parse the board's `tradingDate` ("2026-12-04"); None if absent or odd."""
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _vci_client() -> HttpClient:
    return HttpClient(delay=1.0, headers=VCI_HEADERS)


def collect_listing(fetched_at: datetime) -> list[dict[str, Any]]:
    """Every listed stock with exchange and its deepest ICB industry name.

    Calls the two Vietcap services vnstock's `Listing` wrapped. vnstock itself
    left PyPI in September 2026 (pip finds no version), which took every
    workflow that installed it down at the install step for ten weeks.
    """
    client = _vci_client()

    # The search bar returns one record per company with ICB levels 1-4; the
    # deepest level present is the most specific industry name.
    industries: dict[str, str] = {}
    try:
        payload = client.get_json(VCI_SEARCH_URL, headers=VCI_IQ_HEADERS)
        for rec in payload.get("data") or []:
            symbol = rec.get("code")
            if not isinstance(symbol, str):
                continue
            for level in (4, 3, 2, 1):
                icb = rec.get(f"icbLv{level}") or {}
                if icb.get("name"):
                    industries[symbol.strip()] = str(icb["name"])
                    break
    except Exception as exc:
        log.warning("industry search-bar failed: %s", exc)

    rows = []
    for rec in client.get_json(VCI_SYMBOLS_URL):
        symbol = rec.get("symbol")
        if rec.get("type") != "STOCK" or not isinstance(symbol, str) or not symbol.strip():
            continue
        symbol = symbol.strip()
        rows.append({
            "symbol": symbol,
            "organ_name": rec.get("organName"),
            # `board` is HSX/HNX/UPCOM, or DELISTED for a dead listing.
            "exchange": rec.get("board"),
            "industry": industries.get(symbol),
            "fetched_at": fetched_at,
        })
    return rows


def collect_board(
    symbols: list[str], fetched_at: datetime, exchanges: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Fetch the full market board in batches, including foreign flow."""
    client = _vci_client()
    rows: list[dict[str, Any]] = []
    today = date.today()
    exchanges = exchanges or {}
    # Delisted tickers only come back as placeholder rows; skip the round trip.
    live = [s for s in symbols if exchanges.get(s) != "DELISTED"]

    def pick(rec: dict[str, Any], *names: str) -> Any:
        for name in names:
            value = rec.get(name)
            if value is None or (isinstance(value, float) and value != value):
                continue
            return value
        return None

    for start in range(0, len(live), BOARD_BATCH):
        batch = live[start:start + BOARD_BATCH]
        for item in client.post_json(VCI_BOARD_URL, json={"symbols": batch}) or []:
            listing = item.get("listingInfo") or {}
            match = item.get("matchPrice") or {}
            symbol = pick(listing, "symbol") or pick(match, "symbol")
            # The board returns a placeholder row for tickers it cannot price
            # (delisted, suspended). They carry no symbol and must be dropped
            # rather than written as a NULL-keyed observation.
            if not symbol:
                continue
            rec = {
                "listing.exchange": listing.get("board"),
                "listing.ref_price": listing.get("refPrice"),
                "listing.listed_share": listing.get("listedShare"),
                "match.match_price": match.get("matchPrice"),
                "match.avg_match_price": match.get("avgMatchPrice"),
                "match.open_price": match.get("openPrice"),
                "match.highest": match.get("highest"),
                "match.lowest": match.get("lowest"),
                "match.accumulated_volume": match.get("accumulatedVolume"),
                "match.accumulated_value": match.get("accumulatedValue"),
                "match.foreign_buy_value": match.get("foreignBuyValue"),
                "match.foreign_sell_value": match.get("foreignSellValue"),
                "match.foreign_buy_volume": match.get("foreignBuyVolume"),
                "match.foreign_sell_volume": match.get("foreignSellVolume"),
            }
            rows.append({
                "symbol": symbol,
                # The session the board describes, not the day we asked. A run
                # on a weekend or holiday gets Friday's board back; stamped with
                # the run date it became a fake session with every ticker flat
                # (2026-12-06, a Sunday, showed 2 advancers and 0 decliners).
                "as_of": _session_date(listing.get("tradingDate")) or today,
                "fetched_at": fetched_at,
                "exchange": pick(rec, "listing.exchange"),
                "price": pick(rec, "match.match_price", "match.avg_match_price"),
                "ref_price": pick(rec, "listing.ref_price"),
                "open_price": pick(rec, "match.open_price"),
                "high": pick(rec, "match.highest"),
                "low": pick(rec, "match.lowest"),
                "volume": pick(rec, "match.accumulated_volume"),
                # VCI quotes turnover in MILLIONS of VND while the SSI board
                # writes plain VND into the same column. Left unconverted the
                # two conventions sit side by side and every VCI row ranks 1e6
                # too small -- which silently drops all of HOSE/HNX/UPCOM out of
                # any money-flow ranking. Measured ratio was exactly 0.000001
                # against price x volume. See docs/source-gotchas.md.
                "value": _million_vnd_to_vnd(pick(rec, "match.accumulated_value")),
                "listed_share": pick(rec, "listing.listed_share"),
                # Only `accumulated_value` carries the millions convention. The
                # foreign columns are already plain VND in both sources --
                # verified by comparing the same ticker and session across a VCI
                # row and an SSI row, where the foreign figures matched exactly
                # while the turnover differed by 1e6. Do not scale these.
                "foreign_buy_value": pick(rec, "match.foreign_buy_value"),
                "foreign_sell_value": pick(rec, "match.foreign_sell_value"),
                "foreign_buy_vol": pick(rec, "match.foreign_buy_volume"),
                "foreign_sell_vol": pick(rec, "match.foreign_sell_volume"),
            })
        log.info("board %d/%d tickers", min(start + BOARD_BATCH, len(symbols)), len(symbols))
    return rows


def _already_collected(con: Any = None, period: str | None = None) -> set[str]:
    """Tickers whose fundamentals cover the required completed quarter.

    Reuses the caller's connection when given one: DuckDB permits a single
    writer, so opening a second handle while a run holds the write connection
    fails outright.
    """
    period = period or wh.latest_completed_quarter()
    if con is not None:
        return {r[0] for r in con.execute(
            "SELECT DISTINCT symbol FROM eq_fundamental WHERE period = ?", [period]
        ).fetchall()}

    if not wh.DB_PATH.exists():
        return set()

    probe = wh.connect(read_only=True)
    try:
        return {r[0] for r in probe.execute(
            "SELECT DISTINCT symbol FROM eq_fundamental WHERE period = ?", [period]
        ).fetchall()}
    finally:
        probe.close()


def collect_fundamentals(
    symbols: list[str],
    fetched_at: datetime,
    limit: int | None = None,
    skip_existing: bool = True,
    on_batch: Any = None,
    batch_size: int = 25,
    con: Any = None,
) -> dict[str, Any]:
    """Pull the quarterly ratio panel per ticker; return counts, not rows.

    One HTTP call per ticker against a source that allows 60 requests/minute on
    the free tier, so a full-market pass takes roughly half an hour and must be
    scheduled apart from the daily board.

    Rows are handed to `on_batch` every `batch_size` tickers and dropped, so
    memory stays flat and a job killed mid-run keeps everything collected up to
    that point. `skip_existing` then lets the next run resume where this one
    stopped -- both matter because Actions cron can cut a long job short.
    """
    try:
        from vnstock import Finance
    except ImportError as exc:  # left PyPI in 2026-09; vci_direct replaces this path
        raise SystemExit(
            "vnstock is not installed (it is no longer on PyPI). "
            "Collect quarterly fundamentals with `python -m pipeline.sources.vci_direct`."
        ) from exc

    stats: dict[str, Any] = {"rows": 0, "symbols": 0, "failed": 0}
    rows: list[dict[str, Any]] = []
    targets = symbols[:limit] if limit else symbols

    if skip_existing:
        required_period = wh.latest_completed_quarter(fetched_at)
        have = _already_collected(con, required_period)
        if have:
            targets = [s for s in targets if s not in have]
            log.info("skipping %d tickers already collected for %s", len(have), required_period)

    consecutive_failures = 0

    for i, symbol in enumerate(targets, 1):
        time.sleep(RATE_LIMIT_SLEEP)
        try:
            df = Finance(symbol=symbol, source=SOURCE).ratio(period="quarter", lang="en")
            consecutive_failures = 0
        except SystemExit as exc:
            # vnstock signals a rate-limit breach by raising SystemExit, not a
            # normal exception. `except Exception` does not catch it (SystemExit
            # derives from BaseException), which is why an uncaught breach kills
            # the whole run silently and loses everything not yet flushed.
            # Waiting out the limiter's own cooldown and retrying once is enough.
            log.warning("rate limited at %s (%s) — waiting %.0fs",
                        symbol, exc, RATE_LIMIT_BACKOFF)
            time.sleep(RATE_LIMIT_BACKOFF)
            try:
                df = Finance(symbol=symbol, source=SOURCE).ratio(
                    period="quarter", lang="en"
                )
            except BaseException:
                stats["rate_limited"] = stats.get("rate_limited", 0) + 1
                stats["failed"] += 1
                continue
        except Exception as exc:
            # A single failure here is usually a delisted or thinly covered
            # ticker; a run of them means something broader is wrong.
            log.debug("ratio failed for %s: %s", symbol, exc)
            stats["failed"] += 1
            consecutive_failures += 1
            if consecutive_failures >= 5:
                log.warning(
                    "%d consecutive failures at %s — backing off %.0fs",
                    consecutive_failures, symbol, RATE_LIMIT_BACKOFF,
                )
                time.sleep(RATE_LIMIT_BACKOFF)
                consecutive_failures = 0
            continue

        # Layout: one row per metric, one column per period.
        period_cols = [c for c in df.columns if isinstance(c, str) and "-Q" in c]
        for rec in df.to_dict("records"):
            metric = rec.get("item_en") or rec.get("item")
            if not metric:
                continue
            for period in period_cols:
                value = rec.get(period)
                if value is None:
                    continue
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    continue
                rows.append({
                    "symbol": symbol,
                    "period": period,
                    "metric": str(metric).strip(),
                    "value": value,
                    "fetched_at": fetched_at,
                })
        if i % batch_size == 0:
            stats["rows"] += len(rows)
            if on_batch:
                on_batch(rows)
                rows = []
        if i % 50 == 0:
            log.info(
                "fundamentals %d/%d tickers (%d rows)", i, len(targets), stats["rows"]
            )

    stats["rows"] += len(rows)
    stats["symbols"] = len(targets)
    if on_batch:
        on_batch(rows)
    else:
        stats["batch"] = rows
    return stats


def collect(
    what: str = "board",
    dry_run: bool = False,
    fundamentals_limit: int | None = None,
) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:12]
    started = wh.utcnow()
    fetched_at = started
    stats: dict[str, Any] = {"what": what}

    listing = collect_listing(fetched_at)
    symbols = [r["symbol"] for r in listing if r["symbol"]]
    stats["symbols"] = len(symbols)

    board: list[dict[str, Any]] = []
    fundamental_stats: dict[str, Any] = {}

    if what in ("board", "all"):
        exchanges = {r["symbol"]: r["exchange"] for r in listing}
        board = collect_board(symbols, fetched_at, exchanges)
        stats["board_rows"] = len(board)
        priced = [r for r in board if r.get("price")]
        stats["board_priced"] = len(priced)
        net = sum(
            (r.get("foreign_buy_value") or 0) - (r.get("foreign_sell_value") or 0)
            for r in board
        )
        stats["foreign_net_value"] = round(net, 0)

    if dry_run:
        if what in ("fundamentals", "all"):
            fundamental_stats = collect_fundamentals(
                symbols, fetched_at, fundamentals_limit
            )
            fundamental_stats.pop("batch", None)
            stats["fundamentals"] = fundamental_stats
        stats["elapsed_sec"] = round((wh.utcnow() - started).total_seconds(), 1)
        return stats

    # DuckDB is single-writer, so one connection is held for the whole run
    # rather than reopened per batch -- a second connection here is exactly how
    # a long fundamentals pass ends up locked out by its own writes.
    con = wh.connect()
    try:
        stats["listing_new"] = wh.append(con, "eq_listing", listing)
        if board:
            stats["board_new"] = wh.append(con, "eq_quote", board)

        if what in ("fundamentals", "all"):
            written = 0

            def flush(batch: list[dict[str, Any]]) -> None:
                nonlocal written
                if batch:
                    written += wh.append(con, "eq_fundamental", batch)

            fundamental_stats = collect_fundamentals(
                symbols, fetched_at, fundamentals_limit, on_batch=flush, con=con
            )
            stats["fundamental_rows"] = fundamental_stats["rows"]
            stats["fundamental_symbols"] = fundamental_stats["symbols"]
            stats["fundamental_failed"] = fundamental_stats["failed"]
            stats["fundamental_new"] = written

        stats["elapsed_sec"] = round((wh.utcnow() - started).total_seconds(), 1)
        wh.log_run(
            con, run_id, f"vn_equity:{what}", started, "ok",
            rows_in=len(board) + stats.get("fundamental_rows", 0),
            rows_new=stats.get("board_new", 0) + stats.get("fundamental_new", 0),
            detail=stats,
        )
    finally:
        con.close()
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect VN equity data from Vietcap")
    parser.add_argument(
        "--what", choices=["board", "fundamentals", "all"], default="board",
        help="board = daily prices + foreign flow; fundamentals = quarterly panel",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report counts, write nothing")
    parser.add_argument(
        "--fundamentals-limit", type=int,
        help="Only fetch fundamentals for the first N tickers (testing)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stats = collect(args.what, args.dry_run, args.fundamentals_limit)
    print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
