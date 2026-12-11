"""Publish current classified ads (re_ad + re_ad_detail) as data/bds/ads.json.

The browse view for the focus provinces, ad by ad, from sources other than
Chotot (today: Homedy). What is published, and what deliberately is not:

- **Facts and a link.** Kind, district and ward, asking price, area, price per
  m2, the legal-paperwork field, the posting and expiry dates, and the ad's own
  URL. Titles, descriptions and photos stay at the source: its terms reserve
  that content, and a buyer who wants it should read the ad there.
- **Asking prices, labelled as such**, with the same honesty rules as bds.json:
  a median is shown only from MIN_SAMPLES priced ads, after clipping p5-p95.
- **"So với giữa khu"**: each ad's price per m2 against the median of its own
  district and kind, when that median exists. A cheap-looking ad is where a
  buyer starts asking questions, not a verdict -- the legal field and the
  posting date usually explain most of the gap.

- **The owner's buying rule as data**: `urban` lists the inner-city districts
  (Hà Nội's 12 quận, Hà Tĩnh city), and each land or house ad carries `rd`,
  the road access its title claims (1 street front, 2 car lane, 3 alley). The
  page's default view is city land on a street or a car lane: plots deep in
  village lanes keep little value whatever their price.

An ad is current while it was seen within CURRENT_DAYS of the newest pass, so
one failed or partial night does not empty the view.
"""

from __future__ import annotations

import argparse
import collections
import json
import logging
import re
import statistics
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any

from pipeline.core import warehouse as wh
from pipeline.publish.emit import write_json

log = logging.getLogger(__name__)

OUT = "bds/ads.json"
SOURCE_ORIGIN = "https://homedy.com"
# Homedy answers any /<anything>/<anything>-es<id> with a 301 to the ad's
# canonical URL, so the page builds links from the id. The full URL path was
# 400 of 936 KB, and ~3,600 ads are rewritten every night: every byte here is
# paid daily in git. The canonical URL stays in re_ad.url.
LINK_TEMPLATE = SOURCE_ORIGIN + "/ban-nha-dat/tin-es{i}"
FOCUS = ("ha-tinh", "ha-noi")
PROVINCE_NAME = {"ha-tinh": "Hà Tĩnh", "ha-noi": "Hà Nội"}
CURRENT_DAYS = 3
MIN_SAMPLES = 20
# Million VND per m2. Outside this band is a parse slip or a unit typed wrong
# (a monthly rent posted as a sale, a price in millions read as billions).
PM_MIN, PM_MAX = 0.1, 2000.0

RATIO_MIN, RATIO_MAX = 0.25, 4.0

KIND_LABEL = {"dat": "Đất", "nha": "Nhà + đất", "can-ho": "Căn hộ", "khac": "Khác"}

# Pre-2025 units: the 2025 reform removed the district level, but sellers and
# the site still write addresses the old way. "TP "/"TX " mark a city or town,
# because a town and a district can share a name (Thị xã Kỳ Anh and Huyện Kỳ
# Anh are different places) and "Thành phố Hà Tĩnh" bare would read as the
# province.
DISTRICTS = {
    "ha-noi": ("Ba Đình", "Hoàn Kiếm", "Tây Hồ", "Long Biên", "Cầu Giấy", "Đống Đa", "Hai Bà Trưng",
               "Hoàng Mai", "Thanh Xuân", "Bắc Từ Liêm", "Nam Từ Liêm", "Hà Đông",
               "TX Sơn Tây", "Ba Vì", "Chương Mỹ", "Đan Phượng", "Đông Anh", "Gia Lâm", "Hoài Đức",
               "Mê Linh", "Mỹ Đức", "Phú Xuyên", "Phúc Thọ", "Quốc Oai", "Sóc Sơn", "Thạch Thất",
               "Thanh Oai", "Thanh Trì", "Thường Tín", "Ứng Hòa"),
    "ha-tinh": ("TP Hà Tĩnh", "TX Hồng Lĩnh", "TX Kỳ Anh", "Cẩm Xuyên", "Can Lộc", "Đức Thọ",
                "Hương Khê", "Hương Sơn", "Kỳ Anh", "Lộc Hà", "Nghi Xuân", "Thạch Hà", "Vũ Quang"),
}
# The owner's rule: city land only. Hà Nội's 12 inner quận, Hà Tĩnh city.
URBAN = {"ha-noi": DISTRICTS["ha-noi"][:12], "ha-tinh": ("TP Hà Tĩnh",)}
# Typos seen in real addresses.
_ALIAS = {"ha-noi": {"ba trung": "Hai Bà Trưng"}}

# "Huyện Huyện Thạch Hà" and "Q. Hoàng Mai" both occur, so prefixes repeat.
_UNIT = re.compile(r"^(?:(quận|huyện|thành phố|thị xã|phường|xã|thị trấn)\s+|(q|h|tp|tx|p|x)\.\s*|(tp|tx)\s+)",
                   re.I)
_STREET = re.compile(r"^(?:đường|phố|ngõ|ngách|hẻm|kiệt|số|tỉnh lộ|quốc lộ|dự án|khu|tòa|toà)\b", re.I)


def _nfc(s: str | None) -> str:
    # Some ads come in decomposed Unicode: "Quận Nam Từ Liêm" was three keys.
    return unicodedata.normalize("NFC", s or "").strip()


def _fold(s: str) -> str:
    """Lowercase without tone marks: "Ứng Hòa" and "Ứng Hoà" are one place."""
    s = unicodedata.normalize("NFD", s.replace("Đ", "D").replace("đ", "d"))
    return " ".join("".join(c for c in s if unicodedata.category(c) != "Mn").lower().split())


_KNOWN = {slug: {_fold(n): n for n in names} for slug, names in DISTRICTS.items()}


def _strip_units(name: str) -> tuple[str, str]:
    """('TP '|'TX '|'', bare name) with every leading unit word removed."""
    town = ""
    while m := _UNIT.match(name):
        word = (m.group(1) or m.group(2) or m.group(3)).lower()
        if word in ("thành phố", "tp"):
            town = "TP "
        elif word in ("thị xã", "tx"):
            town = "TX "
        name = name[m.end():]
    return town, name.strip()

SQL = """
WITH latest AS (
    SELECT * FROM (
        SELECT *, row_number() OVER (PARTITION BY source, ad_id ORDER BY fetched_at DESC) AS rn
        FROM re_ad
    ) WHERE rn = 1
),
newest AS (SELECT list_slug, max(fetched_at) AS last_pass FROM re_ad GROUP BY list_slug),
detail AS (
    SELECT * FROM (
        SELECT *, row_number() OVER (PARTITION BY source, ad_id ORDER BY fetched_at DESC) AS rn
        FROM re_ad_detail
    ) WHERE rn = 1
)
SELECT l.source, l.ad_id, l.list_slug, l.url, l.category, l.kind, l.district, l.ward, l.address, l.title,
       l.price, l.price_string, l.size_m2, l.image_date, l.page, l.pos, l.fetched_at,
       d.posted_at, d.expires_at, d.legal, d.poster_ads
FROM latest l
JOIN newest n USING (list_slug)
LEFT JOIN detail d ON d.source = l.source AND d.ad_id = l.ad_id
WHERE l.fetched_at >= n.last_pass - INTERVAL {days} DAY
ORDER BY l.list_slug, l.fetched_at DESC, l.page, l.pos
"""


def district_key(name: str | None, slug: str) -> str | None:
    """The district's canonical name, or None when `name` is not one.

    'Huyện Đức Thọ', 'huyện Đức Thọ' and 'Đức Thọ' are the same district.
    """
    name = _nfc(name)
    if not name or _STREET.match(name):
        return None
    town, bare = _strip_units(name)
    f = _fold(town + bare)
    return _KNOWN[slug].get(f) or _ALIAS.get(slug, {}).get(f)


def _ward_key(part: str) -> str:
    return _fold(_strip_units(_nfc(part))[1])


def resolve_district(r: dict[str, Any], ward_map: dict[tuple, str]) -> str | None:
    """District from the parsed field, else from anywhere in the address.

    The collector takes the second-to-last address part, which is a street
    when an ad gives only "Đường Ngọc Thụy, Ngọc Thụy". Then: a part that is a
    district, a district named inside a part ("Trung tâm Đống Đa"), and last a
    ward seen elsewhere under one district only.
    """
    slug = r["list_slug"]
    if dk := district_key(r["district"], slug):
        return dk
    parts = [_nfc(p) for p in (r.get("address") or "").split(",") if p.strip()]
    for p in reversed(parts):
        if dk := district_key(p, slug):
            return dk
    for p in reversed(parts):
        if _STREET.match(p):
            continue      # "Đường Hai Bà Trưng" is in Hoàn Kiếm
        f = f" {_fold(p)} "
        hits = {n for k, n in _KNOWN[slug].items() if f" {k} " in f}
        if len(hits) == 1:
            return hits.pop()
    for p in parts:
        if dk := ward_map.get((slug, _ward_key(p))):
            return dk
    return None


def ward_districts(rows: list[dict[str, Any]]) -> dict[tuple, str]:
    """(province, ward) -> district, where at least 3 ads and 80% agree."""
    seen: dict[tuple, collections.Counter] = {}
    for r in rows:
        dk = district_key(r["district"], r["list_slug"])
        if dk and r["ward"]:
            seen.setdefault((r["list_slug"], _ward_key(r["ward"])), collections.Counter())[dk] += 1
    out = {}
    for key, c in seen.items():
        (dk, n), total = c.most_common(1)[0], sum(c.values())
        if n >= 3 and n / total >= 0.8:
            out[key] = dk
    return out


# Road access as the title claims it. Sellers lead with a street front or car
# access when they have it, so silence usually means an alley. "Cách ô tô 10m"
# and "gần mặt phố" say the opposite of what they contain: drop them first.
_NEAR = re.compile(r"\b(?:cách|gần|sát|ra|sau)\s+(?:\S+\s+)?(?:mặt\s+)?(?:phố|đường|ô\s?tô|oto|xe hơi)\S*")
_FRONT = re.compile(r"\bmặt\s+(?:phố|đường)\b|\bmặt\s+tiền\s+(?:phố|đường)\b|\bmp\b")
# "đường 17.5m": the plot faces a road that wide. 6 m and up is a street.
_WIDE = re.compile(r"\bđường\s+(?:rộng\s+)?(\d+(?:[.,]\d+)?)\s?m\b")
# Planned-estate house types: built along the estate's own car roads.
_CAR = re.compile(r"\bô\s?tô\b|\boto\b|\bxe hơi\b|\bliền\s+kề\b|\bbiệt\s+thự\b|\bshophouse\b")
_LANE = re.compile(r"\bngõ\b|\bngách\b|\bhẻm\b|\bkiệt\b|\bba gác\b|\bxe máy\b")
ROADS = {1: "Mặt phố / mặt đường", 2: "Ô tô vào", 3: "Ngõ"}


def road_access(title: str | None) -> int | None:
    text = _NEAR.sub(" ", _nfc(title).lower())
    if _FRONT.search(text) or any(float(w.replace(",", ".")) >= 6 for w in _WIDE.findall(text)):
        return 1
    if _CAR.search(text):
        return 2
    if _LANE.search(text):
        return 3
    return None


def clipped_median(values: list[float]) -> float | None:
    if len(values) < MIN_SAMPLES:
        return None
    v = sorted(values)
    lo, hi = v[int(len(v) * 0.05)], v[min(len(v) - 1, int(len(v) * 0.95))]
    kept = [x for x in v if lo <= x <= hi]
    return round(statistics.median(kept), 2)


def _iso(d: Any) -> str | None:
    if d is None:
        return None
    return d.isoformat() if isinstance(d, (date, datetime)) else str(d)


def build(dry_run: bool = False) -> dict[str, Any]:
    con = wh.connect_reader()
    try:
        has = con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 're_ad'"
        ).fetchone()[0]
        if not has:
            log.warning("re_ad does not exist yet; ads.json left unchanged")
            return {"skipped": "no re_ad table"}
        cur = con.execute(SQL.format(days=CURRENT_DAYS))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()
    rows = [r for r in rows if r["list_slug"] in FOCUS]
    if not rows:
        # warehouse.connect() creates every table, so empty means the source
        # has never answered this warehouse. Keep the published copy.
        log.warning("re_ad has no current focus rows; ads.json left unchanged")
        return {"skipped": "re_ad empty"}

    today = datetime.now(timezone(timedelta(hours=7))).date()
    ward_map = ward_districts(rows)
    for r in rows:
        r["dk"] = resolve_district(r, ward_map)
        r["rd"] = road_access(r["title"]) if r["kind"] in ("dat", "nha") else None
        pm = None
        if r["price"] and r["size_m2"]:
            pm = r["price"] / r["size_m2"] / 1e6
            if not PM_MIN <= pm <= PM_MAX:
                pm = None
        r["pm"] = pm

    # Medians per (province, district, kind) and per (province, kind).
    cells: dict[tuple, list[float]] = {}
    for r in rows:
        if r["pm"] is None or r["kind"] is None:
            continue
        cells.setdefault((r["list_slug"], r["dk"], r["kind"]), []).append(r["pm"])
        cells.setdefault((r["list_slug"], None, r["kind"]), []).append(r["pm"])
    medians = {k: clipped_median(v) for k, v in cells.items()}

    items = []
    for r in rows:
        med = medians.get((r["list_slug"], r["dk"], r["kind"]))
        ratio = r["pm"] / med if r["pm"] is not None and med else None
        # A fifth of the district median is not a bargain, it is a unit slip:
        # "28 Triệu" for 100 m2 of Hà Nội land is the price per m2 typed as the
        # price. Such ads would fill the top of a "cheapest" sort, so they get
        # a flag instead of a ratio. Same the other way for 4x.
        suspect = ratio is not None and not RATIO_MIN <= ratio <= RATIO_MAX
        posted = r["posted_at"]
        item = {
            "i": r["ad_id"],
            "pv": r["list_slug"],
            "k": r["kind"],
            "c": r["category"],
            "d": r["dk"],
            "w": _nfc(r["ward"]) or None,
            "rd": r["rd"],
            "p": round(r["price"] / 1e6, 1) if r["price"] else None,     # million VND
            "ps": None if r["price"] else r["price_string"],               # "Thỏa thuận", ranges
            "a": round(r["size_m2"], 1) if r["size_m2"] else None,
            "pm": round(r["pm"], 2) if r["pm"] is not None else None,      # million VND / m2
            "r": round(ratio, 2) if ratio is not None and not suspect else None,
            "x": 1 if suspect else None,
            "lg": r["legal"],
            "pub": _iso(posted),
            # No ad page yet (backlog): the first photo's date is a floor on age.
            "img": None if posted else _iso(r["image_date"]),
            "ex": _iso(r["expires_at"]),
            "br": r["poster_ads"],
        }
        if item["c"] == item["k"]:
            item["c"] = None
        # Absent means unknown, exactly as null would.
        items.append({k: v for k, v in item.items() if v is not None})

    provinces = []
    for slug in FOCUS:
        mine = [r for r in rows if r["list_slug"] == slug]
        if not mine:
            continue
        kinds = {}
        for kind in KIND_LABEL:
            ks = [r for r in mine if r["kind"] == kind]
            if ks:
                kinds[kind] = {"n": len(ks), "na": sum(1 for r in ks if r["pm"] is not None),
                               "p": medians.get((slug, None, kind))}
        districts = {}
        for (pv, dk, kind), m in medians.items():
            if pv == slug and dk is not None and m is not None:
                districts.setdefault(dk, {})[kind] = {"p": m, "n": len(cells[(pv, dk, kind)])}
        provinces.append({
            "s": slug, "name": PROVINCE_NAME[slug], "n": len(mine),
            "priced": sum(1 for r in mine if r["price"]),
            "detail": sum(1 for r in mine if r["posted_at"] is not None),
            "expired": sum(1 for r in mine if r["expires_at"] and r["expires_at"] < today),
            "k": kinds, "dm": districts,
        })

    payload = {
        "provinces": provinces,
        "items": items,
        "kinds": KIND_LABEL,
        "urban": {slug: list(URBAN[slug]) for slug in FOCUS},
        "roads": ROADS,
        "min_samples": MIN_SAMPLES,
        "source": {
            "name": "Homedy",
            "url": SOURCE_ORIGIN,
            "link": LINK_TEMPLATE,
            "note": "Giá rao, không phải giá giao dịch. Chỉ lấy dữ kiện; nội dung tin xem tại Homedy.",
        },
    }
    if not dry_run:
        write_json(OUT, payload)
    urban = [it for it in items if it.get("d") in URBAN[it["pv"]]]
    return {"items": len(items),
            "no_district": sum(1 for it in items if not it.get("d")),
            "urban": len(urban),
            "owner_rule": sum(1 for it in urban
                              if it.get("k") == "can-ho" or (it.get("k") in ("dat", "nha") and it.get("rd") in (1, 2))),
            "roads": dict(collections.Counter(it.get("rd") for it in items if it.get("k") in ("dat", "nha"))),
            "by_province": {p["s"]: {"n": p["n"], "priced": p["priced"], "detail": p["detail"],
                                     "expired": p["expired"]} for p in provinces},
            "with_ratio": sum(1 for it in items if it.get("r") is not None),
            "suspect_price": sum(1 for it in items if it.get("x"))}


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish data/bds/ads.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(json.dumps(build(args.dry_run), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
