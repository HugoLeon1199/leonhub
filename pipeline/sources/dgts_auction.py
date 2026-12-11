"""Property auctions from the national auction portal (dgts.moj.gov.vn).

Why this source matters more than its size suggests. Every other price in the
real-estate tab is an asking price. Here the starting price is set by the seller
-- a land agency, a bank recovering collateral, an enforcement office -- usually
from a formal valuation, and the auction is the one public route to a real
transaction. For thin provinces it is also simply the bigger source: measured
2026-12-11, Ha Tinh had ~7 live Chotot ads and 16 on Homedy, against 412
land-use-right auction notices, 103 bank-collateral and 103 enforcement notices
on this portal (one month alone: 110 land notices).

The portal is an AngularJS app over a plain JSON API, no key, no session:

    /common/getListProvince                  34 post-merger provinces, with ids
    /common/getListPropertyType              16 asset types
    /portal/search/auction-notice            notice list, paged, filterable
    /portal/propertyInfo?auctionInfoId=N     the items of one notice, with prices

Two traps, both measured, both invisible from the code:

1. **The province filter is the seller's, not the asset's.** Searching Ha Tinh
   returned a Vietcombank Ha Tinh notice whose plot is in Nghe An. So the
   asset's province is parsed from its own address (`place`) and stored apart
   from the filter we searched with. Aggregates must group by `asset_province`.
2. **Titles carry personal data.** Collateral and enforcement titles name the
   owner and sometimes print a citizen ID ("Mã định danh: 0420750...").
   `redact()` removes names after honorifics / "mang tên" and any 9-12 digit run
   before a row is stored, and `seller` is kept only when it is an organisation.
   The published view never carries titles at all -- only place, area, price,
   dates and the link to the official notice.

The list endpoint's `startPublishDate` takes dd/MM/yyyy (an ISO date is silently
ignored and returns everything), and the default `typeOrder=2` sorts newest
publication first.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from pipeline.core import warehouse as wh
from pipeline.core.http import HttpClient
from pipeline.transform.bds_aggregate import PROVINCES, slugify

log = logging.getLogger(__name__)

BASE = "https://dgts.moj.gov.vn"
SEARCH = BASE + "/portal/search/auction-notice"
ITEMS = BASE + "/portal/propertyInfo"
NOTICE_URL = BASE + "/thong-bao-cong-khai-viec-dau-gia/{slug}-{id}.html"

# Portal province ids (from /common/getListProvince, 2026-12-11).
PORTAL_PROVINCES = {
    "ha-noi": 100001,
    "ha-tinh": 106503,
}

# Asset types that can be real estate. The other eleven (radio spectrum, mining
# rights, forest, confiscated goods...) never are.
PROPERTY_TYPES = {
    173: "Quyền sử dụng đất (nhà nước giao, cho thuê)",
    174: "Tài sản bảo đảm (ngân hàng phát mại)",
    178: "Tài sản thi hành án",
    324: "Nợ xấu VAMC",
    326: "Tài sản của cá nhân, tổ chức",
}

PAGE_SIZE = 100
DEFAULT_LOOKBACK_DAYS = 30

VN_TZ = timezone(timedelta(hours=7))

# --- text helpers -----------------------------------------------------------


def fold(text: str) -> str:
    """Lowercase, diacritic-free. 'đ' is mapped first: NFD does not decompose it,
    so it would otherwise be deleted rather than folded (the bug that turned
    "Đường" into "uong" in the land-price keys)."""
    text = (text or "").replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


_APARTMENT = ("can ho", "chung cu")
_HOUSE = ("nha o", "so huu nha", "nha va dat", "nha dat")
_LAND = ("quyen su dung dat", "qsd dat", "qsdd", "thua dat", "lo dat", "dat o",
         "khu dat", "dien tich dat", "su dung dat", "to ban do")


# Whole words only, and nothing that also names an organisation: "văn phòng"
# matched 167 items through "Văn phòng đăng ký đất đai" and "khu công nghiệp"
# through company names ("Công ty ... Khu công nghiệp"), so neither is here.
_OTHER_RE = re.compile(r"\b(nha xuong|nha may|kho bai|nha kho|cay xang|khach san|lo dat cn)\b")


def classify(text: str) -> str | None:
    """dat | nha | can-ho | khac, or None when the item is not real estate.

    `khac` is property that is not a home or a residential plot -- a factory in
    an industrial park, a hotel -- whose price per m2 would distort a
    residential median if it were filed as "nha" (a 24,000 m2 factory was).
    """
    t = fold(text)
    if _OTHER_RE.search(t):
        return "khac"
    if any(k in t for k in _APARTMENT):
        return "can-ho"
    if any(k in t for k in _HOUSE):
        return "nha"
    if any(k in t for k in _LAND):
        return "dat"
    return None


def vn_number(raw: str) -> float | None:
    """Parse '1.234,5' / '227,2' / '227.2' / '1.234' the way VN documents write them."""
    s = raw.strip()
    if "." in s and "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif "." in s:
        head, _, tail = s.rpartition(".")
        # One dot followed by exactly three digits is a thousands separator.
        if len(tail) == 3 and s.count(".") >= 1 and all(len(g) == 3 for g in s.split(".")[1:]):
            s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


_AREA = re.compile(
    r"(?:di[eệ]n\s*t[ií]ch|\bdt\b|\bs\s*=)[^0-9]{0,30}?"
    r"(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)\s*(?:m2|m²|m\s?2|m\b)",
    re.I,
)
# Areas outside this band are a parse slip (a plot number read as an area, or a
# whole project). A hectare-scale land-agency lot is still inside it.
AREA_MIN, AREA_MAX = 5.0, 500_000.0


def parse_area(text: str) -> float | None:
    """The first stated area. The first one is the plot; later ones are usually
    its sub-parts ("trong đó đất ở 100m2"), which must not override it."""
    for match in _AREA.finditer(text or ""):
        value = vn_number(match.group(1))
        if value is not None and AREA_MIN <= value <= AREA_MAX:
            return value
    return None


# Every province name a VN address can mention, mapped to its post-2025 name.
_PROVINCE_NAMES: list[tuple[str, str]] = sorted(
    {(fold(old), p["name"]) for p in PROVINCES for old in p["from"] + [p["name"]]},
    key=lambda kv: -len(kv[0]),
)


def parse_province(*texts: str) -> str | None:
    """Post-2025 province of the LAST province name the address mentions.

    Addresses written after the 2025 merger read "xã X, thành phố Vinh, tỉnh
    Nghệ An (nay là phường Y, tỉnh Nghệ An)", and a renamed one ends on the new
    province, so the last mention wins. The place field is tried before the
    title: titles also name the issuing office, which is not where the land is.
    """
    for text in texts:
        t = fold(text)
        best: tuple[int, str] | None = None
        for name, new in _PROVINCE_NAMES:
            for m in re.finditer(r"\b" + re.escape(name) + r"\b", t):
                if best is None or m.start() > best[0]:
                    best = (m.start(), new)
        if best:
            return best[1]
    return None


# Lower case only, on purpose: capitalised "Bà" / "Ông" are place names far more
# often than people in these addresses -- "Hai Bà Trưng", "Bà Rịa", "phố Bà
# Triệu", "Ông Ích Khiêm" -- while the legal phrasing names a person in lower
# case ("mang tên bà ...", "của ông ..."). The capitalised form is taken only
# where a sentence or a bracket starts.
_HONORIFIC = re.compile(
    r"(?:\b(?:ông|bà|anh|chị|cụ|mang tên|cấp cho|đứng tên)|(?:^|(?<=[(:.;]\s)|(?<=[(:]))(?:Ông|Bà))\s+"
)
_ID_RUN = re.compile(r"\b\d{9,12}\b")
_ORG_WORDS = (
    "ngan hang", "ubnd", "uy ban", "chi cuc", "trung tam", "cong ty", "cuc ",
    "so ", "phong ", "ban ", "thi hanh an", "quy ", "tong ", "van phong", "toa an",
    "vien ", "hop tac xa", "doanh nghiep", "chi nhanh", "kho bac", "hoi ",
)


def _capitalised_run(text: str, start: int) -> int:
    """End of the run of capitalised words beginning at `start` (at most 6).

    Returns `start` when the next word is not capitalised, i.e. no name follows.
    Trailing punctuation ("Hồng.") ends the run without being swallowed.
    """
    end, pos = start, start
    for _ in range(6):
        m = re.match(r"\s*([^\W\d_]\w*)", text[pos:])
        if not m or not m.group(1)[0].isupper():
            break
        pos += m.end()
        end = pos
    return end


def redact(text: str | None) -> str | None:
    """Remove personal names after honorifics and every 9-12 digit run."""
    if not text:
        return text
    text = _ID_RUN.sub("[…]", text)
    out, pos = [], 0
    for m in _HONORIFIC.finditer(text):
        if m.start() < pos:
            continue
        end = _capitalised_run(text, m.end())
        if end > m.end():
            out.append(text[pos:m.end()] + "[…]")
            pos = end
    out.append(text[pos:])
    return re.sub(r"\s+", " ", "".join(out)).strip()


def organisation_or_none(name: str | None) -> str | None:
    """Keep a seller name only when it is an organisation, never a person."""
    if not name:
        return None
    t = fold(name) + " "
    return name.strip() if any(w in t for w in _ORG_WORDS) else None


def _ts(ms: Any) -> datetime | None:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


# --- fetching ---------------------------------------------------------------


def iter_notices(
    client: HttpClient, province_id: int, type_id: int, since: str
) -> Iterator[dict[str, Any]]:
    """Every notice of one province x type published since `since` (dd/MM/yyyy)."""
    page = 1
    while True:
        payload = client.get_json(SEARCH, params={
            "provinceId": province_id,
            "propertyTypeId": type_id,
            "startPublishDate": since,
            "typeOrder": 2,
            "p": page,
            "numberPerPage": PAGE_SIZE,
        })
        items = payload.get("items") or []
        yield from items
        if not items or page >= int(payload.get("pageCount") or 0):
            return
        page += 1


def fetch_items(client: HttpClient, notice_id: int) -> list[dict[str, Any]]:
    payload = client.get_json(ITEMS, params={"auctionInfoId": notice_id})
    items = payload.get("items") or []
    if int(payload.get("rowCount") or 0) > len(items):
        log.warning("notice %s: %s items, only %d returned on page 1",
                    notice_id, payload.get("rowCount"), len(items))
    return items


def notice_url(notice_id: int, title: str | None) -> str:
    return NOTICE_URL.format(slug=slugify(title or "tai-san")[:60] or "tai-san", id=notice_id)


def to_rows(
    notice: dict[str, Any], items: list[dict[str, Any]], province_slug: str,
    fetched_at: datetime,
) -> tuple[list[dict[str, Any]], int]:
    """Real-estate items of one notice as warehouse rows; returns (rows, skipped)."""
    rows, skipped = [], 0
    notice_province = next((p["name"] for p in PROVINCES if p["slug"] == province_slug), None)
    for it in items:
        name = it.get("propertyName") or ""
        place = it.get("propertyPlace") or ""
        type_id = it.get("propertyTypeId") or notice.get("propertyTypeId")
        kind = classify(name + " " + place)
        # A land-agency notice (173) is land by definition, even when an item
        # reads only "Lô 23 – Tờ bản đồ số 37".
        if kind is None and str(type_id) == "173":
            kind = "dat"
        if kind is None:
            skipped += 1
            continue
        rows.append({
            "item_id": it.get("auPropertyInfoId"),
            "fetched_at": fetched_at,
            "notice_id": notice.get("id"),
            "notice_province": notice_province,
            # A provincial land agency only auctions land in its own province,
            # so for 173 the filing province stands in when the address
            # ("thôn X, xã Y cũ") names none. Banks sell anywhere: no fallback.
            "asset_province": parse_province(place, name)
            or (notice_province if str(type_id) == "173" else None),
            "property_type_id": int(type_id) if str(type_id or "").isdigit() else None,
            "property_type": it.get("propertyTypeName") or notice.get("propertyTypeName"),
            "kind": kind,
            "title": redact(name),
            "place": redact(place),
            "amount": (it.get("propertyAmount") or "").strip() or None,
            # Multi-lot land notices give no per-lot area at all (it is only in
            # the attached PDF), so area -- and price per m2 -- is often NULL.
            "area_m2": parse_area(name) or parse_area(place)
            or parse_area(" ".join(str(it.get(k) or "") for k in ("detail", "propertyQuality"))),
            "start_price": float(it["propertyStartPrice"]) if (it.get("propertyStartPrice") or 0) > 0 else None,
            "deposit": float(it["deposit"]) if it.get("depositUnit") == 0 and (it.get("deposit") or 0) > 0 else None,
            "file_cost": float(it["fileCost"]) if (it.get("fileCost") or 0) > 0 else None,
            "seller": organisation_or_none(notice.get("fullname")),
            "auction_org": (notice.get("org_name") or "").strip() or None,
            "published_at": _ts(notice.get("publishTime2") or notice.get("publishTime1")),
            "auction_at": _ts(notice.get("aucTime")),
            "reg_start": _ts(notice.get("aucRegTimeStart")),
            "reg_end": _ts(notice.get("aucRegTimeEnd")),
        })
    return rows, skipped


def _known_notices() -> set[int]:
    """Notice ids already in the warehouse; their items are not re-fetched.

    A published notice is not edited in place -- the portal records changes as
    separate "đính chính" notices -- so one fetch per notice is enough, and a
    daily run then costs one list page per province x type plus the new items.
    """
    try:
        con = wh.connect_reader()
    except (FileNotFoundError, RuntimeError):
        return set()
    try:
        return {int(r[0]) for r in con.execute("SELECT DISTINCT notice_id FROM re_auction").fetchall()}
    except Exception:  # noqa: BLE001 -- table absent on a fresh warehouse
        return set()
    finally:
        con.close()


def collect(
    provinces: list[str], types: list[int], since: str, dry_run: bool = False,
    refresh: bool = False, delay: float = 1.0, max_notices: int | None = None,
) -> dict[str, Any]:
    # Local runs only: core/http.py refuses this host in CI, where it times out.
    client = HttpClient(delay=delay, allow_browser_only=True,
                        headers={"Accept": "application/json",
                                              "Referer": BASE + "/thong-bao-cong-khai-viec-dau-gia.html"})
    run_id = uuid.uuid4().hex[:12]
    started = wh.utcnow()
    known = set() if refresh else _known_notices()
    stats: dict[str, Any] = {"since": since, "provinces": {}, "rows_in": 0, "rows_new": 0}
    sample: list[dict[str, Any]] = []
    failures = 0

    for slug in provinces:
        pid = PORTAL_PROVINCES[slug]
        pstats = {"notices": 0, "skipped_known": 0, "skipped_not_re": 0, "items": 0,
                  "items_not_re": 0, "asset_elsewhere": 0, "by_type": {}}
        stored = 0
        for type_id in types:
            rows: list[dict[str, Any]] = []
            seen = 0
            try:
                for notice in iter_notices(client, pid, type_id, since):
                    nid = notice.get("id")
                    if not isinstance(nid, int):
                        continue
                    pstats["notices"] += 1
                    if nid in known:
                        pstats["skipped_known"] += 1
                        continue
                    # Land-agency notices are all land. For the other types the
                    # list title already says what the asset is; vehicles and
                    # goods are skipped before paying for their item call.
                    title = " ".join(str(notice.get(k) or "") for k in
                                     ("propertyName", "titleName", "subPropertyName"))
                    if type_id != 173 and classify(title) is None:
                        pstats["skipped_not_re"] += 1
                        continue
                    if max_notices is not None and seen >= max_notices:
                        break
                    seen += 1
                    items = fetch_items(client, nid)
                    got, skipped = to_rows(notice, items, slug, started)
                    pstats["items"] += len(got)
                    pstats["items_not_re"] += skipped
                    pstats["asset_elsewhere"] += sum(
                        1 for r in got if r["asset_province"] not in (None, r["notice_province"]))
                    rows.extend(got)
                    known.add(nid)
            except Exception as exc:  # noqa: BLE001 -- one lane must not end the run
                failures += 1
                pstats["by_type"][str(type_id)] = {"error": str(exc)[:200]}
                log.warning("%s type %s failed: %s", slug, type_id, exc)
            else:
                pstats["by_type"][str(type_id)] = seen
            stats["rows_in"] += len(rows)
            if dry_run:
                sample.extend(rows[:3])
                continue
            # Flushed per lane, including a lane that failed part-way: a
            # backfill runs for hours, and a timeout or a later failure must
            # not discard the items already paid for.
            con = wh.connect()
            try:
                stats["rows_new"] += wh.append(con, "re_auction", rows)
            finally:
                con.close()
            stored += len(rows)

        stats["provinces"][slug] = pstats
        stats["failed_lanes"] = failures
        if not dry_run:
            log.info("%s: %d notices seen, %d new items stored", slug, pstats["notices"], stored)

    if dry_run:
        stats["sample"] = [{k: (v.isoformat() if isinstance(v, datetime) else v)
                            for k, v in r.items()} for r in sample]
        return stats

    con = wh.connect()
    try:
        wh.log_run(con, run_id, "dgts_auction", started, "partial" if failures else "ok",
                   rows_in=stats["rows_in"], rows_new=stats["rows_new"], detail=stats)
    finally:
        con.close()
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect property auctions from dgts.moj.gov.vn")
    parser.add_argument("--provinces", default=",".join(PORTAL_PROVINCES),
                        help="Comma-separated slugs: " + ", ".join(PORTAL_PROVINCES))
    parser.add_argument("--types", default=",".join(map(str, PROPERTY_TYPES)),
                        help="Portal asset-type ids")
    parser.add_argument("--since", help="dd/MM/yyyy; default today minus %d days" % DEFAULT_LOOKBACK_DAYS)
    parser.add_argument("--refresh", action="store_true", help="Re-fetch notices already stored")
    parser.add_argument("--max-notices", type=int, help="Cap new notices per province x type")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--delay", type=float, default=1.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    since = args.since or (datetime.now(VN_TZ) - timedelta(days=DEFAULT_LOOKBACK_DAYS)).strftime("%d/%m/%Y")
    if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", since):
        parser.error("--since must be dd/MM/yyyy; the portal silently ignores any other format")
    provinces = [p.strip() for p in args.provinces.split(",") if p.strip()]
    unknown = [p for p in provinces if p not in PORTAL_PROVINCES]
    if unknown:
        parser.error(f"unknown province slug(s): {unknown}")
    stats = collect(provinces, [int(t) for t in args.types.split(",") if t.strip()], since,
                    args.dry_run, args.refresh, args.delay, args.max_notices)
    print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    lanes = len(provinces) * len(args.types.split(","))
    if stats.get("failed_lanes", 0) >= lanes:
        # Nothing answered: most likely a block on this network. Say so with
        # the exit code rather than a green run that stored nothing.
        sys.exit(f"every lane failed ({lanes}); is the portal reachable from here?")


if __name__ == "__main__":
    main()
