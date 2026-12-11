# Real-estate source catalogue

Every source considered for the real-estate tab, from the state down to
classifieds and social media, with what was measured, not assumed. Measured
2026-12-11 unless a row says otherwise. Focus provinces are Hà Tĩnh and Hà Nội;
national figures are given where they were taken.

Status: **live** = collected daily; **ready** = collector exists, not scheduled;
**open** = answers plain HTTP, no collector yet; **JS** = listings load in the
browser only; **blocked** = actively refuses automated clients; **manual** = read
by a person, never automated.

## State

| Source | Status | What it gives | Measured |
|---|---|---|---|
| dgts.moj.gov.vn — national auction portal | **live, local run** (`dgts_auction.py` via `pipeline/local/auctions.ps1`; no answer to Actions runners) | Starting prices for state land, bank collateral, enforcement and VAMC assets; dates, deposit, seller, link to notice | Hà Tĩnh: 412 land-agency, 103 bank-collateral, 103 enforcement notices; 110 land notices in one month. Hà Nội: 508 / 7,143 / 961 (bank-collateral includes vehicles; filtered by text) |
| thuviennhadat.vn — state land-price table mirror | **ready** (`land_price.py`, run 2026-09-10, not scheduled) | Bảng giá đất by street segment | Hà Tĩnh page answers, cites `61/2019/QĐ-UBND` — a superseded table; see source-gotchas |
| baohatinh.vn — provincial paper | open | Auction results (winning prices), planning, new roads | 200, search works; no collector — results are prose, not tables |
| hatinh.gov.vn, congbao.hatinh.gov.vn | open | Planning and price-table decisions | Portal 200; gazette is a Lotus Notes `.nsf` app |
| Auction results (`/du-lieu-dau-gia-truc-tuyen/ket-qua-dau-gia.html`) | open, not built | Winning prices for online auctions | Page served; API not yet mapped |

## Banks

Bank collateral (type 174) and VAMC bad-debt assets (type 324) are both on the
auction portal above, which is where a bank must announce an auction. Bank
websites' own "tài sản thanh lý" pages were not surveyed: they duplicate the
portal and each bank lays its page out differently.

## Classifieds

| Source | Status | Hà Tĩnh | Hà Nội | Note |
|---|---|---|---|---|
| Chợ Tốt / Nhà Tốt | **live** (`chotot.py`) | ~7 ads (0 cells reach n ≥ 20) | 3,337 sale ads in `bds.json` | Same backend; never add both |
| Homedy | **live** (`homedy.py` → `bds/ads.json`) | 16 (13 land) | 22,306 listed, ~3,600 reachable (page cap) | Server-rendered, 18 cards a page, `/pN` paging, stops at page 200; robots blocks only named AI crawlers. Facts + link only: the terms reserve the ad content |
| Muaban.net | JS | ~1 | — | Next.js; listing data not in the server HTML |
| Mogi | JS | — | — | Listings load by JS; robots disallows `/api/` |
| Batdongsan.com.vn | **blocked** | — | — | 403 Cloudflare challenge on everything incl. robots.txt — do not work around |
| Guland, CafeLand | **blocked** | — | — | Were 200 on 2026-09-10; 403 Cloudflare challenge on 2026-12-11 |
| Alonhadat | **blocked** | — | — | 429 with a "Xác minh người dùng" page |

## Social media

Facebook and Zalo groups carry most of Hà Tĩnh's real listings. They are
**manual** only: automated reading needs a logged-in personal account, which
risks that account, and posts carry names and phone numbers that must not be
republished. A post a person finds can be logged by hand.

## What this means for Hà Tĩnh

Online classifieds cannot give Hà Tĩnh a median: every open site together holds
a few dozen ads. The auction portal is the province's real price source, and
the only one with history (notices stay on the portal, so it can be backfilled,
unlike listings). Hà Nội is the opposite: classifieds are deep, and Homedy adds
about as many current ads as Chợ Tốt again, with a legal-paperwork field and
posting dates that Chợ Tốt's coded fields do not label.
