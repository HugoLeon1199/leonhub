"""Collect for-sale property ads from Homedy (homedy.com) into re_ad.

Why this source: Chotot is thin outside the big cities (Hà Tĩnh: ~7 live ads),
and the larger portals (batdongsan, Guland, CafeLand, Alonhadat) refuse
automated clients -- see docs/bds-sources.md. Homedy serves its listing pages
as plain HTML, allows general crawlers in robots.txt, and carries ~22,000
for-sale ads in Hà Nội and a few dozen in Hà Tĩnh.

What is taken: facts only -- price, area, address, category, the ad's dates and
its legal-paperwork field, plus a link back to the ad. Photos are never stored,
and nothing here republishes the ad's text: the site's terms reserve its
content, and the facts are what a price comparison needs.

How a pass works:

* One listing per province, ``/ban-nha-dat-{slug}`` (every sale category),
  newest first, 18 cards a page. Every page is walked on every run, so an ad
  that disappears or changes price is visible in the history.
* The listing stops at page 200 and silently serves page 1 for any page beyond
  it (~3,600 ads; in Hà Nội that reaches back about eleven months). Detected by
  comparing ids with page 1, not by trusting the page count.
* The ad page is fetched once per ad, when it is first seen, for the posting
  and expiry dates, the legal status and the poster's ad count. A first run
  meets thousands of unseen ads, so detail fetches are capped per run and the
  backlog drains newest first over the following days.
"""

from __future__ import annotations

import argparse
import html as htmllib
import json
import logging
import re
import sys
import uuid
from datetime import date, datetime
from typing import Any, Iterator

from pipeline.core import warehouse as wh
from pipeline.core.http import HttpClient
from pipeline.sources.dgts_auction import vn_number

log = logging.getLogger(__name__)

SOURCE = "homedy"
BASE = "https://homedy.com"
LIST_URL = BASE + "/ban-nha-dat-{slug}"

# Homedy's province slugs happen to equal ours for these two; a third province
# must be checked against its menu before it is added.
PROVINCES = {"ha-tinh": "Hà Tĩnh", "ha-noi": "Hà Nội"}

PAGE_CAP = 200          # the listing serves page 1 beyond this
DETAIL_BUDGET = 400     # ad pages per run; the backlog drains over later runs

# Source category (the first word group of an ad's URL) to our kind. Ordered
# longest first so "ban-dat-nen-du-an" is not read as "ban-dat". Industrial and
# farm land, hotels, shops and resort villas are `khac`: their price per m2
# would distort a residential median.
CATEGORIES: list[tuple[str, str]] = [
    ("ban-dat-cong-nghiep", "khac"),
    ("ban-dat-nong-lam-nghiep", "khac"),
    ("ban-dat-nen-du-an", "dat"),
    ("ban-dat", "dat"),
    ("ban-can-ho", "can-ho"),
    ("ban-biet-thu-nghi-duong", "khac"),
    ("ban-nha-biet-thu-lien-ke", "nha"),
    ("ban-nha-lien-ke", "nha"),
    ("ban-biet-thu", "nha"),
    ("ban-nha-mat-pho", "nha"),
    ("ban-nha-pho-thuong-mai", "nha"),
    ("ban-nha-rieng", "nha"),
    ("ban-nha-tro", "khac"),
    ("ban-nha-xuong", "khac"),
    ("ban-kho", "khac"),
    ("ban-khach-san", "khac"),
    ("ban-mat-bang", "khac"),
    ("ban-trang-trai", "khac"),
    ("ban-bat-dong-san-khac", "khac"),
]

_CARD_SPLIT = '<div class=" product-item '
_CARD_END = re.compile(r'<div class="page-nav">|<!-- FAQ -->|<div class="seo-content')
_HREF = re.compile(r'href="(/[^"]+-es(\d+))"')
_TITLE = re.compile(r'class="title[^"]*"[^>]*title="([^"]*)"')
_PRICE = re.compile(r'class="price">([^<]*)<')
_AREA = re.compile(r'class="acreage">([^<]*)<')
_ADDRESS = re.compile(r'class="address" title="([^"]*)"')
_IMAGE_DATE = re.compile(r"/store/images/(\d{4})/(\d{2})/(\d{2})/")
_NEXT = re.compile(r'rel="next"')

# VN phone numbers as people type them: 0912 345 678, 0912.345.678, +84 912...
_PHONE = re.compile(r"(?:\+?84|\b0)(?:[\s.\-]?\d){8,10}\b")


def unescape(text: str | None) -> str | None:
    if text is None:
        return None
    return re.sub(r"\s+", " ", htmllib.unescape(text)).strip() or None


def strip_phones(text: str | None) -> str | None:
    return _PHONE.sub("[sđt]", text) if text else text


def category_of(path: str) -> tuple[str | None, str | None]:
    """('dat', 'dat') from '/ban-dat-thanh-pho-ha-tinh-ha-tinh/...'."""
    head = path.strip("/").split("/", 1)[0]
    for prefix, kind in CATEGORIES:
        if head == prefix or head.startswith(prefix + "-"):
            return prefix.removeprefix("ban-"), kind
    return None, None


def parse_price(raw: str | None) -> float | None:
    """'6,5 Tỷ' -> 6.5e9, '850 Triệu' -> 8.5e8. None for ranges and 'thỏa thuận'.

    A range ("2,1 - 3,4 Tỷ") is a developer quoting a whole project; neither end
    is the price of the unit in the ad, so it is not turned into one.
    """
    if not raw:
        return None
    s = raw.strip().lower()
    if "-" in s:
        return None
    m = re.fullmatch(r"([\d.,]+)\s*(tỷ|triệu|nghìn|ngàn)", s)
    if not m:
        return None
    value = vn_number(m.group(1))
    if value is None:
        return None
    scale = {"tỷ": 1e9, "triệu": 1e6, "nghìn": 1e3, "ngàn": 1e3}[m.group(2)]
    return value * scale


def parse_area(raw: str | None) -> float | None:
    if not raw or "-" in raw:
        return None
    m = re.fullmatch(r"\s*([\d.,]+)\s*m2\s*", raw)
    return vn_number(m.group(1)) if m else None


def split_address(address: str | None) -> tuple[str | None, str | None, str | None]:
    """(province, district, ward) from 'Khối X, Phường Y, Thành phố Z, Hà Tĩnh'."""
    if not address:
        return None, None, None
    parts = [p.strip() for p in address.split(",") if p.strip()]
    province = parts[-1] if parts else None
    district = parts[-2] if len(parts) >= 2 else None
    ward = parts[-3] if len(parts) >= 3 else None
    return province, district, ward


def parse_cards(page_html: str) -> list[dict[str, Any]]:
    cards = []
    for chunk in page_html.split(_CARD_SPLIT)[1:]:
        chunk = _CARD_END.split(chunk, 1)[0]
        href = _HREF.search(chunk)
        if not href:
            continue
        path, ad_id = href.group(1), int(href.group(2))
        category, kind = category_of(path)
        title = _TITLE.search(chunk)
        price = _PRICE.search(chunk)
        area = _AREA.search(chunk)
        address = _ADDRESS.search(chunk)
        img = _IMAGE_DATE.search(chunk)
        price_string = unescape(price.group(1)) if price else None
        area_string = unescape(area.group(1)) if area else None
        address_text = unescape(address.group(1)) if address else None
        province, district, ward = split_address(address_text)
        image_date = None
        if img:
            try:
                image_date = date(int(img.group(1)), int(img.group(2)), int(img.group(3)))
            except ValueError:
                image_date = None
        cards.append({
            "ad_id": ad_id,
            "url": BASE + path,
            "category": category,
            "kind": kind,
            "title": strip_phones(unescape(title.group(1)) if title else None),
            "address": address_text,
            "province": province,
            "district": district,
            "ward": ward,
            "price": parse_price(price_string),
            "price_string": price_string,
            "size_m2": parse_area(area_string),
            "image_date": image_date,
        })
    return cards


def iter_pages(client: HttpClient, slug: str, max_pages: int | None = None
               ) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """(page number, cards) for one province listing, newest first."""
    first_ids: set[int] | None = None
    last = min(PAGE_CAP, max_pages or PAGE_CAP)
    for page in range(1, last + 1):
        url = LIST_URL.format(slug=slug) + (f"/p{page}" if page > 1 else "")
        text = client.get_text(url)
        cards = parse_cards(text)
        ids = {c["ad_id"] for c in cards}
        if page == 1:
            first_ids = ids
        elif ids and ids == first_ids:
            # Past the cap the site answers with page 1 rather than an error.
            log.info("%s: page %d repeats page 1; listing ends at %d", slug, page, page - 1)
            return
        if not cards:
            return
        yield page, cards
        if not _NEXT.search(text):
            return


# Ad page ------------------------------------------------------------------

_DATE_FIELD = r'<p class="lb-code">{label}</p>\s*<p class="code">\s*(\d{{2}})/(\d{{2}})/(\d{{4}})\s*</p>'
_ATTR = re.compile(
    r'<div class="product-attributes--item">\s*<span>([^<]*)</span>\s*<span>([^<]*)</span>')
_BODY = re.compile(r'<div class="description readmore"[^>]*>(.*?)<div class="product-attributes',
                   re.S)
_POSTER_ADS = re.compile(r'Xem \(<span[^>]*><span[^>]*>(\d+)</span>\) tin đăng')


def _page_date(page_html: str, label: str) -> date | None:
    m = re.search(_DATE_FIELD.format(label=re.escape(label)), page_html)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def parse_detail(page_html: str) -> dict[str, Any]:
    attrs = {unescape(k): unescape(v) for k, v in _ATTR.findall(page_html)}
    body = None
    m = _BODY.search(page_html)
    if m:
        text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", m.group(1))
        text = htmllib.unescape(re.sub(r"<[^>]+>", "", text))
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        body = strip_phones(text)[:8000] if text else None
    poster = _POSTER_ADS.search(page_html)
    return {
        "posted_at": _page_date(page_html, "Ngày đăng"),
        "expires_at": _page_date(page_html, "Ngày hết hạn"),
        "prop_type": attrs.get("Loại hình"),
        "legal": attrs.get("Tình trạng pháp lý"),
        "poster_ads": int(poster.group(1)) if poster else None,
        "body": body,
    }


def _known_details() -> set[int]:
    con = wh.connect(read_only=True)
    try:
        return {r[0] for r in con.execute(
            "SELECT DISTINCT ad_id FROM re_ad_detail WHERE source = ?", [SOURCE]).fetchall()}
    except Exception:  # noqa: BLE001 -- table absent on an old warehouse
        return set()
    finally:
        con.close()


def collect(provinces: list[str], max_pages: int | None = None, detail_budget: int = DETAIL_BUDGET,
            delay: float = 1.0, dry_run: bool = False) -> dict[str, Any]:
    client = HttpClient(delay=delay)
    run_id = uuid.uuid4().hex[:12]
    started = wh.utcnow()
    have_detail = set() if dry_run else _known_details()
    stats: dict[str, Any] = {"provinces": {}, "rows_new": 0, "details_new": 0, "failed": 0}
    sample: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []   # cards still needing their ad page, newest first

    for slug in provinces:
        pstats = {"pages": 0, "ads": 0, "priced": 0, "with_area": 0, "kinds": {}}
        rows: list[dict[str, Any]] = []
        seen: set[int] = set()
        try:
            for page, cards in iter_pages(client, slug, max_pages):
                pstats["pages"] = page
                for pos, card in enumerate(cards, 1):
                    # A bumped ad can appear on two pages within one pass.
                    if card["ad_id"] in seen:
                        continue
                    seen.add(card["ad_id"])
                    rows.append({**card, "source": SOURCE, "fetched_at": started,
                                 "list_slug": slug, "page": page, "pos": pos})
                    if card["ad_id"] not in have_detail:
                        pending.append(card)
        except Exception as exc:  # noqa: BLE001 -- keep what was walked
            stats["failed"] += 1
            pstats["error"] = str(exc)[:200]
            log.warning("%s: listing failed at page %d: %s", slug, pstats["pages"] + 1, exc)

        pstats["ads"] = len(rows)
        pstats["priced"] = sum(1 for r in rows if r["price"] is not None)
        pstats["with_area"] = sum(1 for r in rows if r["size_m2"] is not None)
        for r in rows:
            pstats["kinds"][r["kind"] or "?"] = pstats["kinds"].get(r["kind"] or "?", 0) + 1
        stats["provinces"][slug] = pstats
        if dry_run:
            sample.extend(rows[:3])
            continue
        con = wh.connect()
        try:
            stats["rows_new"] += wh.append(con, "re_ad", rows)
        finally:
            con.close()
        log.info("%s: %d pages, %d ads stored", slug, pstats["pages"], len(rows))

    # Ad pages, newest first across provinces in walk order, within the budget.
    details: list[dict[str, Any]] = []
    for card in pending[:detail_budget]:
        try:
            detail = parse_detail(client.get_text(card["url"]))
        except Exception as exc:  # noqa: BLE001 -- one ad page must not end the run
            log.warning("ad %s failed: %s", card["ad_id"], exc)
            continue
        details.append({"source": SOURCE, "ad_id": card["ad_id"], "fetched_at": wh.utcnow(),
                        **detail})
        if not dry_run and len(details) % 100 == 0:
            _store_details(details[-100:], stats)
    stats["details_pending"] = max(0, len(pending) - detail_budget)
    if dry_run:
        stats["sample"] = [{k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                            for k, v in r.items()} for r in sample]
        stats["detail_sample"] = [{k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                                   for k, v in d.items() if k != "body"} for d in details[:3]]
        return stats
    tail = len(details) % 100
    if tail:
        _store_details(details[-tail:], stats)

    con = wh.connect()
    try:
        wh.log_run(con, run_id, "homedy", started, "partial" if stats["failed"] else "ok",
                   rows_in=sum(p["ads"] for p in stats["provinces"].values()),
                   rows_new=stats["rows_new"], detail=stats)
    finally:
        con.close()
    return stats


def _store_details(batch: list[dict[str, Any]], stats: dict[str, Any]) -> None:
    con = wh.connect()
    try:
        stats["details_new"] += wh.append(con, "re_ad_detail", batch)
    finally:
        con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect for-sale ads from homedy.com")
    parser.add_argument("--provinces", default=",".join(PROVINCES),
                        help="Comma-separated slugs: " + ", ".join(PROVINCES))
    parser.add_argument("--max-pages", type=int, help="Pages per province (default: all, up to %d)"
                        % PAGE_CAP)
    parser.add_argument("--detail-budget", type=int, default=DETAIL_BUDGET,
                        help="Ad pages to fetch this run")
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    provinces = [p.strip() for p in args.provinces.split(",") if p.strip()]
    unknown = [p for p in provinces if p not in PROVINCES]
    if unknown:
        parser.error(f"unknown province slug(s): {unknown}")
    stats = collect(provinces, args.max_pages, args.detail_budget, args.delay, args.dry_run)
    print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    if stats["failed"] >= len(provinces):
        sys.exit("every province listing failed; is homedy.com reachable from here?")


if __name__ == "__main__":
    main()
