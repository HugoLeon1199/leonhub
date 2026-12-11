"""Point-in-time DuckDB warehouse — the single source of truth.

Every published JSON is a *view* over this store, never the store itself.

The one rule that makes the quant layer possible: observations are append-only
and carry both `as_of` (the moment the fact was true in the world) and
`fetched_at` (the moment we learned it). Nothing is ever updated in place. A
backtest that reads `WHERE fetched_at <= t` therefore sees exactly what we knew
at t, which is what keeps track records honest instead of look-ahead-fitted.
"""

from __future__ import annotations

import gzip
import logging
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

log = logging.getLogger(__name__)

try:  # pandas is present wherever a collector uses it, optional elsewhere
    from pandas import NA as _PD_NA
except Exception:
    _PD_NA = object()

REPO_ROOT = Path(__file__).resolve().parents[2]
WAREHOUSE_DIR = REPO_ROOT / "warehouse"
DB_PATH = WAREHOUSE_DIR / "leonhub.duckdb"
# How long a collector waits for the writer slot before giving up. Long enough
# to outlast another collector's final flush, short enough to fail a stuck job.
WRITE_LOCK_WAIT = 300.0

SCHEMA = """
-- Real-estate listings, one row per observation of a listing.
CREATE TABLE IF NOT EXISTS re_listing (
    list_id        BIGINT      NOT NULL,
    source         VARCHAR     NOT NULL,
    as_of          TIMESTAMPTZ NOT NULL,   -- listing publish time
    fetched_at     TIMESTAMPTZ NOT NULL,   -- when we saw it
    region         VARCHAR,                -- province / city
    district       VARCHAR,
    ward           VARCHAR,
    category       VARCHAR,                -- Nhà ở / Đất / Căn hộ ...
    house_type     VARCHAR,
    price          DOUBLE,                 -- VND, asking
    size_m2        DOUBLE,
    price_per_m2   DOUBLE,                 -- million VND / m2
    rooms          INTEGER,
    latitude       DOUBLE,
    longitude      DOUBLE,
    street_name    VARCHAR,
    subject        VARCHAR,
    -- Chotot's own numeric code for the ad's legal paperwork. Stored raw and
    -- unlabelled on purpose: the source publishes no dictionary for it, and
    -- correlating the codes against the wording of the ads themselves was
    -- suggestive but not clean (code 1 carries both "sổ đỏ" and "sổ hồng").
    -- In VN real estate the difference between a titled and an untitled plot
    -- is most of the price, so a guessed label would be worse than no label.
    -- Coverage is publishable; a translation is not, until the mapping is
    -- confirmed against the source.
    legal_doc      INTEGER,
    -- Everything below is captured for the same reason legal_doc is: the API
    -- returns it today and listing history cannot be backfilled, so a field
    -- left uncollected is gone for that day forever. Absent on some categories
    -- (land ads carry no room count, project ads no direction) -- null means
    -- "the source did not say", never zero.
    body           VARCHAR,                -- full ad description
    is_agent       BOOLEAN,                -- company_ad: broker vs owner
    account_name   VARCHAR,
    account_oid    VARCHAR,                -- stable poster id, survives renames
    toilets        INTEGER,
    direction      VARCHAR,
    floors         INTEGER,
    -- Post-2025 merger names. The v1 fields above still carry the legacy
    -- 63-province naming, and both are kept: the aggregate groups by the new
    -- structure while the old name stays checkable against what we collected.
    ward_v3        VARCHAR,
    region_v3      VARCHAR,
    -- First publish time. list_time changes on every repost, so the two
    -- together are what make repost rate measurable.
    orig_list_time TIMESTAMPTZ,
    image_count    INTEGER,
    thumbnail      VARCHAR,                -- URL only; images are never stored
    state          VARCHAR,                -- accepted / rejected ...
    status         VARCHAR,                -- active / sold / expired
    price_string   VARCHAR,                -- as the source displays it
    -- Numeric codes. Only names were kept before, so a district could not be
    -- re-queried from the warehouse without rediscovering its code.
    area_v2        INTEGER,
    region_v2      INTEGER,
    -- The ward code the gateway accepts as `ward`. ward_v3 above is the name;
    -- this is the only form that filters, and it is what makes a sub-district
    -- aggregate possible without re-discovering codes from ads every run.
    ward_v2        INTEGER,
    PRIMARY KEY (list_id, fetched_at)
);

-- State land-price table, one row per street segment per fetch.
--
-- The only officially published price in VN real estate; everything else this
-- repo holds is an asking price. `source_doc` is the decision number the source
-- page declares for these figures, stored verbatim rather than replaced with
-- whatever we believe the current table to be -- the mirror lags the gazette,
-- and that gap has to stay visible.
CREATE TABLE IF NOT EXISTS re_land_price (
    province          VARCHAR     NOT NULL,
    street_key        VARCHAR     NOT NULL,   -- diacritic-free join key
    segment           VARCHAR     NOT NULL,   -- "TRỌN ĐƯỜNG" or a from-to span
    fetched_at        TIMESTAMPTZ NOT NULL,
    district          VARCHAR,
    street            VARCHAR,                -- as published, diacritics intact
    price_residential DOUBLE,                 -- VND per m2
    price_commercial  DOUBLE,
    source_doc        VARCHAR,                -- e.g. 87/2025/NQ-HĐND
    source_url        VARCHAR,
    page              INTEGER,
    -- A blank segment cell means the price covers the whole street; the
    -- collector writes "TRỌN ĐƯỜNG" rather than NULL, because a key column
    -- cannot be null and the two mean the same thing.
    PRIMARY KEY (province, street_key, segment, fetched_at)
);

-- Property auctions from the national auction portal (dgts.moj.gov.vn), one row
-- per auctioned item per fetch.
--
-- Unlike every other price in this repo these are not asking prices: a starting
-- price is set by a state body, a bank or an enforcement office, usually from a
-- valuation, and the auction is the one public route to a real transaction. See
-- pipeline/sources/dgts_auction.py for the two traps that shape the columns:
-- the portal's province filter is the SELLER's province, not the asset's, and
-- its titles carry owners' names and citizen ID numbers, which are redacted
-- before anything is stored.
CREATE TABLE IF NOT EXISTS re_auction (
    item_id          BIGINT      NOT NULL,   -- auPropertyInfoId
    fetched_at       TIMESTAMPTZ NOT NULL,
    notice_id        BIGINT      NOT NULL,   -- auctionInfoId; one notice, many items
    notice_province  VARCHAR,                -- where the notice was filed (seller side)
    asset_province   VARCHAR,                -- post-2025 province parsed from the address
    property_type_id INTEGER,
    property_type    VARCHAR,
    kind             VARCHAR,                -- dat | nha | can-ho | khac (our classification)
    title            VARCHAR,                -- redacted
    place            VARCHAR,                -- redacted
    amount           VARCHAR,                -- as published: "01", "11 lô"
    area_m2          DOUBLE,                 -- parsed; NULL when absent or ambiguous
    start_price      DOUBLE,                 -- VND
    deposit          DOUBLE,                 -- VND
    file_cost        DOUBLE,                 -- VND, price of the bid dossier
    seller           VARCHAR,                -- organisation only; NULL for a person
    auction_org      VARCHAR,
    published_at     TIMESTAMPTZ,
    auction_at       TIMESTAMPTZ,
    reg_start        TIMESTAMPTZ,
    reg_end          TIMESTAMPTZ,
    PRIMARY KEY (item_id, fetched_at)
);

-- Classified ads from sources other than Chotot, one row per ad per pass.
--
-- Kept out of re_listing on purpose: that table's key has no source column, its
-- columns mirror Chotot's API, and every transform over it assumes Chotot. Ads
-- here come from scraped listing pages, so they carry fewer facts, and the
-- source column is part of the key because ad ids are only unique per source.
-- Only facts are kept from a card; photos are never stored.
CREATE TABLE IF NOT EXISTS re_ad (
    source        VARCHAR     NOT NULL,   -- homedy
    ad_id         BIGINT      NOT NULL,   -- the source's own id
    fetched_at    TIMESTAMPTZ NOT NULL,
    list_slug     VARCHAR,                -- which province listing was walked
    page          INTEGER,
    pos           INTEGER,                -- position on the page, from 1
    url           VARCHAR,
    category      VARCHAR,                -- source category: dat, can-ho, nha-rieng ...
    kind          VARCHAR,                -- dat | nha | can-ho | khac, as in re_auction
    title         VARCHAR,
    address       VARCHAR,                -- as published; pre-2025 units
    province      VARCHAR,
    district      VARCHAR,
    ward          VARCHAR,
    price         DOUBLE,                 -- VND, asking; NULL for "thỏa thuận" and ranges
    price_string  VARCHAR,                -- as the source displays it
    size_m2       DOUBLE,
    image_date    DATE,                   -- first photo's upload date: a floor on the ad's age
    PRIMARY KEY (source, ad_id, fetched_at)
);

-- The ad page behind a re_ad row, fetched once when the ad is first seen.
-- Facts the listing card lacks: when it was posted, when it expires, and the
-- legal paperwork, which is most of the price of a VN plot. Phone numbers are
-- removed from the body before it is stored; the poster's name is not kept.
CREATE TABLE IF NOT EXISTS re_ad_detail (
    source        VARCHAR     NOT NULL,
    ad_id         BIGINT      NOT NULL,
    fetched_at    TIMESTAMPTZ NOT NULL,
    posted_at     DATE,
    expires_at    DATE,
    prop_type     VARCHAR,                -- the page's "Loại hình"
    legal         VARCHAR,                -- the page's "Tình trạng pháp lý", verbatim
    poster_ads    INTEGER,                -- how many ads the poster has: brokers have many
    body          VARCHAR,
    PRIMARY KEY (source, ad_id, fetched_at)
);

-- Daily equity quote + foreign flow, one row per ticker per fetch.
CREATE TABLE IF NOT EXISTS eq_quote (
    symbol             VARCHAR     NOT NULL,
    as_of              DATE        NOT NULL,   -- trading date
    fetched_at         TIMESTAMPTZ NOT NULL,
    exchange           VARCHAR,
    price              DOUBLE,
    ref_price          DOUBLE,
    open_price         DOUBLE,
    high               DOUBLE,
    low                DOUBLE,
    volume             BIGINT,
    value              DOUBLE,
    listed_share       BIGINT,
    foreign_buy_value  DOUBLE,
    foreign_sell_value DOUBLE,
    foreign_buy_vol    BIGINT,
    foreign_sell_vol   BIGINT,
    PRIMARY KEY (symbol, as_of, fetched_at)
);

-- Quarterly fundamentals panel, one row per ticker per period per metric.
CREATE TABLE IF NOT EXISTS eq_fundamental (
    symbol      VARCHAR     NOT NULL,
    period      VARCHAR     NOT NULL,   -- '2026-Q2'
    metric      VARCHAR     NOT NULL,   -- normalized metric key
    value       DOUBLE,
    fetched_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, period, metric, fetched_at)
);

-- Ticker reference data.
CREATE TABLE IF NOT EXISTS eq_listing (
    symbol      VARCHAR     NOT NULL,
    organ_name  VARCHAR,
    exchange    VARCHAR,
    industry    VARCHAR,
    fetched_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, fetched_at)
);

-- Rich company dossier from Vietcap. Kept separately from eq_listing because
-- profile/governance changes are slow-moving and expensive to collect.
CREATE TABLE IF NOT EXISTS eq_company (
    symbol             VARCHAR     NOT NULL,
    organ_name         VARCHAR,
    short_name         VARCHAR,
    profile            VARCHAR,
    sector             VARCHAR,
    company_type       VARCHAR,
    listing_date       DATE,
    state_percent      DOUBLE,
    foreign_percent    DOUBLE,
    rating             VARCHAR,
    target_price       DOUBLE,
    rating_as_of       DATE,
    source             VARCHAR     NOT NULL,
    fetched_at         TIMESTAMPTZ NOT NULL,
    meta               JSON,
    PRIMARY KEY (symbol, fetched_at)
);

-- Vietcap exposes officers and major owners through one shareholder endpoint.
-- Retaining owner_type and position lets the publisher make both views without
-- issuing or storing the same response twice.
CREATE TABLE IF NOT EXISTS eq_owner (
    symbol             VARCHAR     NOT NULL,
    owner_name         VARCHAR     NOT NULL,
    position_name      VARCHAR,
    owner_type         VARCHAR,
    quantity           BIGINT,
    percentage         DOUBLE,
    update_date        DATE,
    fetched_at         TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, owner_name, position_name, fetched_at)
);

CREATE TABLE IF NOT EXISTS eq_relationship (
    symbol             VARCHAR     NOT NULL,
    related_code       VARCHAR,
    related_name       VARCHAR     NOT NULL,
    relation_type      VARCHAR     NOT NULL, -- subsidiary | affiliate
    ownership_percent  DOUBLE,
    fetched_at         TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, related_name, relation_type, fetched_at)
);

CREATE TABLE IF NOT EXISTS eq_event (
    symbol             VARCHAR     NOT NULL,
    event_id           VARCHAR     NOT NULL,
    event_code         VARCHAR,
    title              VARCHAR,
    description        VARCHAR,
    public_date        DATE,
    record_date        DATE,
    exright_date       DATE,
    fetched_at         TIMESTAMPTZ NOT NULL,
    meta               JSON,
    PRIMARY KEY (symbol, event_id, fetched_at)
);

-- Normalized long-form statement panel. Source field codes and bilingual
-- labels are retained: different company types use different forms, and a
-- guessed cross-industry mapping would be worse than an explicit raw label.
CREATE TABLE IF NOT EXISTS eq_statement (
    symbol             VARCHAR     NOT NULL,
    period             VARCHAR     NOT NULL, -- 2025 or 2026-Q2
    period_type        VARCHAR     NOT NULL, -- year | quarter
    statement          VARCHAR     NOT NULL, -- income | balance | cashflow
    field              VARCHAR     NOT NULL,
    label_vi           VARCHAR,
    label_en           VARCHAR,
    level              INTEGER,
    value              DOUBLE,
    public_date        DATE,
    fetched_at         TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, period, statement, field, fetched_at)
);

-- Deterministic links from the public news digest to listed companies. The
-- match method is stored with every row so a reader can audit name/alias/code
-- matches instead of trusting an opaque classifier.
CREATE TABLE IF NOT EXISTS news_link (
    symbol       VARCHAR     NOT NULL,
    url          VARCHAR     NOT NULL,
    title        VARCHAR     NOT NULL,
    source       VARCHAR,
    published_at TIMESTAMPTZ,
    matched_by   VARCHAR     NOT NULL,
    fetched_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (symbol, url, fetched_at)
);

-- Generic timeseries for macro / flows / derivatives, so new sources need no DDL.
CREATE TABLE IF NOT EXISTS metric_ts (
    series      VARCHAR     NOT NULL,   -- 'etf.btc.net_flow', 'defi.stablecoin.supply'
    as_of       TIMESTAMPTZ NOT NULL,
    value       DOUBLE,
    source      VARCHAR     NOT NULL,
    fetched_at  TIMESTAMPTZ NOT NULL,
    meta        JSON,
    PRIMARY KEY (series, as_of, fetched_at)
);

-- Every collector run, so a silent source failure is visible instead of a gap.
CREATE TABLE IF NOT EXISTS run_log (
    run_id      VARCHAR     NOT NULL,
    collector   VARCHAR     NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    status      VARCHAR,                -- ok | partial | failed
    rows_in     BIGINT,
    rows_new    BIGINT,
    detail      JSON,
    PRIMARY KEY (run_id, collector)
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def latest_completed_quarter(at: datetime | None = None) -> str:
    """Quarter a fundamentals refresh should already cover.

    During a calendar quarter the latest completed reporting period is the
    previous one. Sources can publish it late; in that gap ``--skip-existing``
    intentionally retries instead of treating an older quarter as current.
    """
    at = at or utcnow()
    current = (at.month - 1) // 3 + 1
    if current == 1:
        return f"{at.year - 1}-Q4"
    return f"{at.year}-Q{current - 1}"


def connect(read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the warehouse, creating the schema on first use.

    DuckDB permits a single process to hold the database, and collectors are
    long-running: a market-wide fundamentals pass keeps the write handle for
    ~15 minutes. A reader that arrives during one would simply fail, so readers
    fall back to a snapshot copy (see `connect_reader`) rather than blocking a
    build behind a collector.
    """
    WAREHOUSE_DIR.mkdir(parents=True, exist_ok=True)

    # A collector that has spent an hour fetching must not lose that work
    # because another job holds the single writer slot for a few seconds. Wait
    # for it rather than failing: build steps use connect_reader(), which fails
    # fast instead, because a stale build is worse than a late one.
    deadline = time.monotonic() + (0 if read_only else WRITE_LOCK_WAIT)
    while True:
        try:
            con = duckdb.connect(str(DB_PATH), read_only=read_only)
            break
        except duckdb.IOException:
            if time.monotonic() >= deadline:
                raise
            log.info("warehouse is locked by another writer; waiting")
            time.sleep(5)

    if not read_only:
        con.execute(SCHEMA)
        _add_missing_columns(con)
    return con


# Columns added to SCHEMA after a warehouse already existed. CREATE TABLE IF NOT
# EXISTS is a no-op on a table that is already there, so a new column in SCHEMA
# never reaches an existing database and every insert then fails on a column the
# code believes it has. Adding them explicitly keeps a running warehouse
# upgradable in place -- which matters here because the real-estate history it
# holds cannot be re-collected.
ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("re_listing", "legal_doc", "INTEGER"),
    ("re_listing", "body", "VARCHAR"),
    ("re_listing", "is_agent", "BOOLEAN"),
    ("re_listing", "account_name", "VARCHAR"),
    ("re_listing", "account_oid", "VARCHAR"),
    ("re_listing", "toilets", "INTEGER"),
    ("re_listing", "direction", "VARCHAR"),
    ("re_listing", "floors", "INTEGER"),
    ("re_listing", "ward_v3", "VARCHAR"),
    ("re_listing", "region_v3", "VARCHAR"),
    ("re_listing", "orig_list_time", "TIMESTAMPTZ"),
    ("re_listing", "image_count", "INTEGER"),
    ("re_listing", "thumbnail", "VARCHAR"),
    ("re_listing", "state", "VARCHAR"),
    ("re_listing", "status", "VARCHAR"),
    ("re_listing", "price_string", "VARCHAR"),
    ("re_listing", "area_v2", "INTEGER"),
    ("re_listing", "region_v2", "INTEGER"),
    # The queryable ward code. `ward_v3` holds the ward *name*; only this int is
    # accepted by the gateway's `ward` parameter, and it narrows a district query
    # for real (district 13096 returns 224 ads, ward 9217 within it returns 44).
    ("re_listing", "ward_v2", "INTEGER"),
)


def _add_missing_columns(con: duckdb.DuckDBPyConnection) -> None:
    for table, column, sql_type in ADDED_COLUMNS:
        existing = {row[0] for row in con.execute(f"DESCRIBE {table}").fetchall()}
        if column not in existing:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
            log.info("warehouse: added %s.%s", table, column)


def connect_reader() -> duckdb.DuckDBPyConnection:
    """Open the warehouse for reading, with a clear message if a writer holds it.

    DuckDB allows a single process to hold the database, and Windows locks the
    file outright — it cannot even be copied aside while a collector runs. So a
    build step that starts during a long collection has no way to read the live
    database, and pretending otherwise would mean publishing from a half-written
    copy. Failing with an explanation is the honest outcome.
    """
    if not DB_PATH.exists():
        raise FileNotFoundError(
            f"No warehouse at {DB_PATH}. Run a collector first, e.g. "
            "`python -m pipeline.sources.vn_equity --what board`."
        )
    try:
        return duckdb.connect(str(DB_PATH), read_only=True)
    except duckdb.IOException as exc:
        raise RuntimeError(
            "The warehouse is held by a running collector, so this build cannot "
            "read it. Wait for the collector to finish, then re-run. (Collectors "
            "and build steps are sequenced in the workflows for this reason.)"
        ) from exc


def _clean(value: Any) -> Any:
    """Normalize pandas null sentinels to SQL NULL.

    Collectors that go through pandas hand us float('nan') or pd.NA for empty
    cells, and DuckDB refuses to cast either into an integer column. Coercing
    here means every collector inherits the fix instead of each rediscovering
    it against a different table.
    """
    if value is None:
        return None
    if isinstance(value, float) and value != value:  # NaN
        return None
    if value is _PD_NA:
        return None
    return value


def append(
    con: duckdb.DuckDBPyConnection,
    table: str,
    rows: list[dict[str, Any]],
) -> int:
    """Append observations, skipping ones already recorded at the same instant.

    Returns the number of rows actually inserted. Duplicate primary keys are
    dropped rather than raising, so a re-run after a partial failure is safe.
    """
    if not rows:
        return 0

    columns = [c[0] for c in con.execute(f"DESCRIBE {table}").fetchall()]
    payload = [tuple(_clean(r.get(c)) for c in columns) for r in rows]

    # Inserted as one relation in a single statement. The row-at-a-time
    # alternative (executemany) bracketed by a count(*) either side to measure
    # the delta is what turned a fundamentals pass into a CPU-bound crawl:
    # both of those costs scale with total table size rather than batch size.
    import pandas as pd

    incoming = pd.DataFrame(payload, columns=columns)
    con.register("_incoming", incoming)
    try:
        result = con.execute(
            f"INSERT OR IGNORE INTO {table} SELECT * FROM _incoming"
        ).fetchone()
        return int(result[0]) if result else len(payload)
    finally:
        con.unregister("_incoming")


def log_run(
    con: duckdb.DuckDBPyConnection,
    run_id: str,
    collector: str,
    started_at: datetime,
    status: str,
    rows_in: int = 0,
    rows_new: int = 0,
    detail: dict[str, Any] | None = None,
) -> None:
    import json as _json

    con.execute(
        "INSERT OR REPLACE INTO run_log VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, collector, started_at, utcnow(), status,
            rows_in, rows_new, _json.dumps(detail or {}, ensure_ascii=False),
        ),
    )


def snapshot(dest: Path | None = None) -> Path:
    """Compress the warehouse for the monthly committed snapshot.

    The live .duckdb file stays out of git; only this .gz is committed, and only
    monthly, because the repo has a ~1GB soft cap.
    """
    dest = dest or WAREHOUSE_DIR / "leonhub.duckdb.gz"
    with open(DB_PATH, "rb") as src, gzip.open(dest, "wb", compresslevel=9) as out:
        shutil.copyfileobj(src, out)
    log.info("warehouse snapshot -> %s (%.1f MB)", dest, dest.stat().st_size / 1e6)
    return dest
