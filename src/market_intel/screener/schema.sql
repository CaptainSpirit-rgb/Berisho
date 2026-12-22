-- Screener tables (Phase 2). Kept apart from storage/schema.sql so the screener can
-- evolve without touching the daily-digest schema. Idempotent like the main schema.

-- Candidate universe: the companies the screen ranks (S&P 500 members by default).
CREATE TABLE IF NOT EXISTS screen_universe (
    cik             BIGINT PRIMARY KEY,
    ticker          VARCHAR NOT NULL,
    name            VARCHAR,
    exchange        VARCHAR,
    sic             INTEGER,           -- from the submissions API, NULL until fetched
    sic_description VARCHAR,
    updated_at      TIMESTAMP NOT NULL DEFAULT current_timestamp
);
ALTER TABLE screen_universe ADD COLUMN IF NOT EXISTS sector VARCHAR;        -- GICS sector
ALTER TABLE screen_universe ADD COLUMN IF NOT EXISTS sub_industry VARCHAR;  -- GICS sub-industry

-- XBRL facts from SEC companyfacts, only the concepts the screener uses.
-- One row per reported value. The same period is usually reported again in later
-- filings (as a comparative or a restatement); each report is its own row, so a
-- point-in-time query takes the latest row with filed_date <= the as-of date.
-- duration_days is 0 for balance-sheet (instant) values; it is part of the key because
-- a 10-Q reports both the 3-month and the year-to-date value for the same period end.
CREATE TABLE IF NOT EXISTS xbrl_facts (
    cik           BIGINT NOT NULL,
    metric        VARCHAR NOT NULL,    -- screener name, e.g. revenue (see facts.CONCEPTS)
    concept       VARCHAR NOT NULL,    -- XBRL concept it came from, e.g. Revenues
    period_start  DATE,
    period_end    DATE NOT NULL,
    duration_days INTEGER NOT NULL,
    value         DOUBLE NOT NULL,
    form_type     VARCHAR,
    accession_no  VARCHAR NOT NULL,
    filed_date    DATE NOT NULL,       -- point-in-time key, not period_end
    ingested_at   TIMESTAMP NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (cik, metric, concept, period_end, duration_days, accession_no)
);

-- Stock splits from Yahoo. Yahoo restates old prices for a split but SEC share counts stay as
-- filed, so counts filed before ex_date are multiplied by the ratio (metrics.split_factors).
CREATE TABLE IF NOT EXISTS stock_splits (
    symbol  VARCHAR NOT NULL,
    ex_date DATE NOT NULL,
    ratio   DOUBLE NOT NULL,           -- new shares per old share, 8.0 for an 8-for-1
    PRIMARY KEY (symbol, ex_date)
);

-- New 10-Qs and 10-Ks of universe companies, from SEC's daily list of all filings, and
-- the days whose list has been read. Says whose financials to fetch again.
CREATE TABLE IF NOT EXISTS screen_reports (
    accession_no VARCHAR PRIMARY KEY,
    cik          BIGINT NOT NULL,
    form_type    VARCHAR NOT NULL,
    filed_date   DATE NOT NULL
);
CREATE TABLE IF NOT EXISTS screen_index_days (day DATE PRIMARY KEY);

-- The daily "what changed" list (screener/changes.py), one row per day.
CREATE TABLE IF NOT EXISTS screen_daily (
    run_date   DATE PRIMARY KEY,
    price_date DATE NOT NULL,          -- last full trading day used
    payload    JSON NOT NULL,          -- changes, leaders and counts, as shown
    created_at TIMESTAMP NOT NULL DEFAULT current_timestamp
);

-- Output of each weekly screen: the ranked candidates and why they ranked.
CREATE TABLE IF NOT EXISTS screen_results (
    run_date   DATE NOT NULL,
    cik        BIGINT NOT NULL,
    ticker     VARCHAR NOT NULL,
    name       VARCHAR,
    rank       INTEGER NOT NULL,
    score      DOUBLE NOT NULL,
    pillars    JSON,                   -- growth / quality / balance / value scores 0..1
    metrics    JSON,                   -- raw numbers behind the score
    reasons    JSON,                   -- plain-language reasons it passed
    warnings   JSON,                   -- things to check before trusting it
    created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (run_date, cik)
);
