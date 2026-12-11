# Session log

**Keep this file under 100 lines.** Newest entry at the top; git log is history.

## 2026-12-11 (later) — real estate: Homedy ads; auctions move to a local run

**Homedy.** `homedy.py` → `re_ad` (one row per ad per pass, source in the key)
+ `re_ad_detail` (ad page once per ad: posting/expiry dates, legal field,
poster's ad count) → `bds_ads_build.py` → `data/bds/ads.json` → "🏠 Tin rao bán"
on the bds page, above the auctions. Facts + link only (the site's terms
reserve its content). Each ad gets "so với giữa khu": its price/m² over the
clipped median of its district and kind, only where n ≥ 20. Traps: the listing
serves page 1 past page 200; ads stay listed after expiry; one district written
two ways. First pass: Hà Tĩnh 16 ads, Hà Nội 3,593 in 5 minutes; ad pages
capped at 400 a run, so the Hà Nội backlog drains over ~9 nights.

**Auctions are local now.** dgts.moj.gov.vn drops connections from Actions
runners (connect timeout, every lane), so it is in `BROWSER_ONLY_HOSTS`, out of
daily-bds.yml, and published by `pipeline/local/auctions.ps1` from a detached
worktree (`D:\CODE\WEB\leonhub_local`). The on-demand backfill workflow
added earlier the same day was removed; it could not work.

**The owner's rule as the default view.** "Vị trí" filter, default "Nội
thành + ô tô vào": Hà Nội's 12 quận and TP Hà Tĩnh only (`urban` in the
payload); land and houses need `rd` 1/2 (street front or car lane, read from
the title; only the code is published). Districts are now resolved against a
fixed pre-2025 list: NFC first (decomposed Unicode had split Nam Từ Liêm into
three keys), repeated prefixes, and a fallback through the address and a
ward→district map. Hà Nội: 1,893 of 3,593 ads pass; Hà Tĩnh: 0.

## 2026-12-11 — real estate: the auction portal, and a source catalogue

**Why.** Hà Tĩnh had 0 publishable cells: ~7 Chotot ads, 16 on Homedy, ~1 on
Muaban. Every open classified site together cannot price a rural province. The
national auction portal (dgts.moj.gov.vn) can: 412 land-agency, 103
bank-collateral and 103 enforcement notices for Hà Tĩnh, a plain JSON API, and
history that stays online (backfillable, unlike listings).

**Built.** `dgts_auction.py` → `re_auction` → `bds_auction_build.py` →
`data/bds/auctions.json` → a new auction table on the bds page; one step in
daily-bds.yml (continue-on-error) plus an `auction_since` dispatch input for the
backfill. Province comes from the asset's address, not the search filter (the
filter is the seller's: a Hà Tĩnh bank notice was a Nghệ An plot). Titles are
redacted and never published; validate fails on a 9-12 digit run. First run,
30 days of Hà Tĩnh: 111 notices, 254 items, all 254 with a province, 16 of them
located elsewhere and excluded.

**Known gap.** Land-agency notices put per-lot areas only in the attached PDF:
2 of 214 Hà Tĩnh state-land items had an area, so price per m² is mostly from
bank and enforcement items. Parsing the PDFs is the next step if needed.

**Also.** `normalize_street` deleted "đ" instead of folding it ("Đường X" →
"uong x", which also beat the road-type strip); fixed in the collector and the
SQL join. `docs/bds-sources.md` catalogues every source measured, including
Guland/CafeLand/Alonhadat newly blocked. Not done: Homedy collector (Hà Nội
22,312 ads, server-rendered), land-price schedule, auction results (winning
prices), and whether the portal answers GitHub's US runners — check the first
scheduled run's "Collect property auctions" step.

## 2026-09-09 (2) — real estate: honest medians, and the panel layer

**Why the map looked empty.** Measured the whole source: **70,798 live ads
nationally**, HCMC 42,428 of them (60%), and **34 of 51 provinces under 200 ads
in total**. Thin provincial coverage is Chotot, not the crawler — no collector
change fixes it, and `MIN_SAMPLES=20` stays. One real bug did exist: district
discovery read only the first 50 ads per lane and so missed 21% of Hà Nội's
districts (23 of 29). It now pages deeper, unions with every `area_v2` the
warehouse holds, and reconciles its sweep against the province total.

**The medians were wrong.** Nothing aged listings out, and Chotot never reports
a sold status — a withdrawn ad priced the market forever. 27% of the rows behind
the medians were already stale on a five-day warehouse. Both publishers now drop
listings unseen for 3 days *relative to their own cell's last crawl*, so a failed
night degrades instead of blanking the map; the page prints the size of the
correction. `dom` was renamed `age`: it measured ad age at observation, never
days-on-market. The rent leg now gets the same repost-collapse and p5–p95 clip as
the sale leg (median yield moved 2.3%, worst cell 18.8%).

**The moat, finally built.** `bds_panel_build` reads the observation history the
`(list_id, fetched_at)` key was for: price cuts, time on market, disappearance
rate — no new requests. Sellers edit a live ad rather than repost, so a listing
that went 6,500 → 650 million as its area went 144 → 44 m² is a different
property, not a discount; area drift is excluded from both numerator and
denominator. DOM is left-truncated (median cell `dmc` = 100% today) so it
publishes as "≥ N ngày" with the truncated share beside it and converges as the
warehouse ages. Disappearance is conditioned on the cell's own crawl history,
labelled "tin biến mất", never "đã bán", and published with reposts subtracted.

**Quy hoạch.** `province_profiles.json` gained a validator (it is hand-edited,
so a malformed citation would publish as fact) and a `land_price_table` block:
HCMC 79/2024/QĐ-UBND, Hà Nội 71/2024/QĐ-UBND, Đà Nẵng 59/2024/QĐ-UBND, each
checked against its gazette. Citation only — never a copy of the table.
`vbpl.vn` and `congbao.chinhphu.vn` are both SPAs whose data paths are
robots-disallowed or client-rendered, so no legal-document crawler exists.

**Verified.** validate (incl. new panel bounds and profile checks), check_apps,
check_linkable, compileall all pass. Chrome checked 14/14 column alignment, the
drawer panel block, the no-shard message, and the land-price paragraph for cited
and uncited provinces. Shards fell 7.3 → 5.5 MB (`MAX_PER_DISTRICT` 400 → 200)
and `bds_listings_build` finally runs in CI, where it had never been wired.

**Next.** Ward-level aggregation is worth ~5-15 cells nationally — small; a
"where to invest" flag table needs `pc` to age first.

Older entries: `git log -p docs/session-log.md`.
