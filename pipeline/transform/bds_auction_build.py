"""Publish property auctions (re_auction) as data/bds/auctions.json.

What is published, and what deliberately is not:

- **Place, area, starting price, dates, seller organisation, notice link.** The
  link goes to the official notice on dgts.moj.gov.vn, which carries the full
  text and the attached documents. Titles are never published: even redacted,
  they are the part of a notice most likely to name a person, and the address
  already says what and where the asset is.
- **Starting price, labelled as such.** It is set by the seller from a
  valuation; a land-agency auction usually closes well above it, a repeated
  bank auction often below the first one. It is evidence about value, not a
  transaction price, and the page says so.
- **Price per m2 only where the notice states an area.** Multi-lot land
  notices give per-lot areas only inside attached PDFs, so coverage is partial
  and published beside every median.

Grouped by `asset_province`, never by the province the notice was filed in --
see pipeline/sources/dgts_auction.py for why those differ.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from pipeline.core import warehouse as wh
from pipeline.publish.emit import write_json
from pipeline.sources.dgts_auction import PROPERTY_TYPES, notice_url
from pipeline.transform.bds_aggregate import PROVINCES

log = logging.getLogger(__name__)

OUT = "bds/auctions.json"
# Provinces published item by item. The collector decides what is collected;
# this decides what is shown, and both start with the user's two focus areas.
FOCUS = ("ha-tinh", "ha-noi")
# Past auctions stay visible this long: a starting price from last spring is
# still the best public evidence of value in a rural district.
KEEP_DAYS = 365
# An auction is scheduled weeks ahead, not years: a date past this is a typo.
MAX_AHEAD_DAYS = 365
# Same guard as bds.json: no median from fewer than this many priced items.
MIN_SAMPLES = 20
# VND per m2 outside this band is a parse slip: a lot number read as an area, or
# the price of a whole multi-lot notice divided by one lot.
PPM2_MIN, PPM2_MAX = 100_000.0, 2_000_000_000.0

KIND_LABEL = {"dat": "Đất", "nha": "Nhà + đất", "can-ho": "Căn hộ", "khac": "Nhà xưởng, khác"}
TYPE_SHORT = {
    173: "Đất nhà nước",
    174: "Ngân hàng phát mại",
    178: "Thi hành án",
    324: "Nợ xấu VAMC",
    326: "Tài sản cá nhân, tổ chức",
}

LATEST = """
SELECT * FROM (
    SELECT *, row_number() OVER (PARTITION BY item_id ORDER BY fetched_at DESC) AS rn
    FROM re_auction
) WHERE rn = 1
"""


def _slug(name: str | None) -> str | None:
    return next((p["slug"] for p in PROVINCES if p["name"] == name), None)


def _day(ts: Any) -> str | None:
    if ts is None:
        return None
    return ts.astimezone(timezone(timedelta(hours=7))).date().isoformat()


def _ppm2(price: float | None, area: float | None, amount: str | None) -> float | None:
    """VND per m2, or None. An item sold as several units has a price that is not
    per the stated area, so only single units ("01", "1", blank) are divided."""
    if not price or not area:
        return None
    # "01", "1", "01 tài sản", "01 lô" are one unit; "02", "11 lô" are not.
    count = re.match(r"\s*0*(\d+)", amount or "")
    if count and int(count.group(1)) != 1:
        return None
    value = price / area
    return value if PPM2_MIN <= value <= PPM2_MAX else None


def build(dry_run: bool = False) -> dict[str, Any]:
    con = wh.connect_reader()
    try:
        has_table = con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 're_auction'"
        ).fetchone()[0]
        if not has_table:
            # The collector has never succeeded on this warehouse (it runs with
            # continue-on-error). Keep the last published file rather than
            # overwrite it with nothing; validate still checks that file.
            log.warning("re_auction does not exist yet; auctions.json left unchanged")
            return {"skipped": "no re_auction table"}
        cols = [d[0] for d in con.execute(LATEST + " LIMIT 0").description]
        rows = [dict(zip(cols, r)) for r in con.execute(LATEST).fetchall()]
    finally:
        con.close()
    if not rows:
        # warehouse.connect() creates every table on first use, so an empty
        # re_auction is what a warehouse looks like when the portal has never
        # answered it (e.g. a geo-block on the runner). Same rule as above.
        log.warning("re_auction is empty; auctions.json left unchanged")
        return {"skipped": "re_auction empty"}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=KEEP_DAYS)
    items: list[dict[str, Any]] = []
    by_province: dict[str, dict[str, Any]] = {}
    unknown_province = 0

    horizon = now + timedelta(days=MAX_AHEAD_DAYS)
    bad_dates = 0
    for r in rows:
        if r["auction_at"] is not None and r["auction_at"] > horizon:
            # Typed wrong at the source: one Ha Tinh land notice published
            # 16/11/2026 says its auction is on 03/12/2052. Unknown beats wrong.
            r["auction_at"] = None
            bad_dates += 1
        when = r["auction_at"] or r["published_at"]
        if when is not None and when < cutoff:
            continue
        slug = _slug(r["asset_province"])
        if slug is None:
            unknown_province += 1
            continue
        ppm2 = _ppm2(r["start_price"], r["area_m2"], r["amount"])
        prov = by_province.setdefault(slug, {"n": 0, "notices": set(), "up": 0, "k": {}})
        prov["n"] += 1
        prov["notices"].add(r["notice_id"])
        upcoming = r["auction_at"] is not None and r["auction_at"] >= now
        prov["up"] += int(upcoming)
        cell = prov["k"].setdefault(r["kind"], {"n": 0, "na": 0, "v": []})
        cell["n"] += 1
        if ppm2 is not None:
            cell["na"] += 1
            cell["v"].append(ppm2 / 1e6)

        if slug not in FOCUS:
            continue
        items.append({
            "id": r["item_id"],
            "nid": r["notice_id"],
            "pv": slug,
            "k": r["kind"],
            "ty": r["property_type_id"],
            "pl": (r["place"] or "")[:160] or None,
            "a": round(r["area_m2"], 1) if r["area_m2"] else None,
            "sp": round(r["start_price"] / 1e6, 1) if r["start_price"] else None,  # million VND
            "pm": round(ppm2 / 1e6, 2) if ppm2 is not None else None,               # million VND / m2
            "at": _day(r["auction_at"]),
            "re": _day(r["reg_end"]),
            "pub": _day(r["published_at"]),
            "sl": r["seller"],
            "u": notice_url(r["notice_id"], r["place"] or r["property_type"]),
        })

    items.sort(key=lambda x: (x["at"] or "", x["id"]), reverse=True)
    provinces = []
    for slug, p in sorted(by_province.items(), key=lambda kv: -kv[1]["n"]):
        kinds = {}
        for kind, c in p["k"].items():
            kinds[kind] = {
                "n": c["n"],
                "na": c["na"],
                # Median of starting prices per m2, hidden below MIN_SAMPLES.
                "p": round(statistics.median(c["v"]), 2) if len(c["v"]) >= MIN_SAMPLES else None,
            }
        provinces.append({
            "s": slug,
            "name": next(x["name"] for x in PROVINCES if x["slug"] == slug),
            "n": p["n"], "nn": len(p["notices"]), "up": p["up"], "k": kinds,
            "focus": slug in FOCUS,
        })

    payload = {
        "provinces": provinces,
        "items": items,
        "unknown_province": unknown_province,
        "bad_dates": bad_dates,
        "keep_days": KEEP_DAYS,
        "min_samples": MIN_SAMPLES,
        "kinds": KIND_LABEL,
        "types": {str(k): v for k, v in TYPE_SHORT.items()},
        "source": {
            "name": "Cổng thông tin điện tử quốc gia về đấu giá tài sản (Bộ Tư pháp)",
            "url": "https://dgts.moj.gov.vn/thong-bao-cong-khai-viec-dau-gia.html",
            "note": "Giá khởi điểm do bên bán đặt, không phải giá trúng đấu giá.",
        },
    }
    if not dry_run:
        write_json(OUT, payload)
    return {"items": len(items), "provinces": len(provinces), "unknown_province": unknown_province,
            "bad_dates": bad_dates,
            "by_province": {p["s"]: p["n"] for p in provinces}}


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish data/bds/auctions.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(json.dumps(build(args.dry_run), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
