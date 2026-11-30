"""
backend/tests/test_phase_7_2j_pit_remediation.py
=================================================
Point-in-Time Correctness and Financial Governance Test Suite for Phase 7.2J:
1. Record published before evaluation date is eligible.
2. Record published after evaluation date is excluded.
3. Record with NULL publication timestamp is handled conservatively.
4. AUTHENTIC_VERIFIED + UNVERIFIED_OPERATIONAL_ONLY record is not promoted.
5. AUTHENTIC_UNVERIFIED cannot become research-eligible.
6. Historical market data does not include future trading dates.
7. Evaluation dates across timezone boundaries behave correctly.
8. Equivalent timestamps representing the same instant produce consistent results.
9. Microsecond precision is preserved.
10. Missing historical data produces an explicit incomplete-data result.
"""

import os
import sqlite3
import tempfile
import pytest
import pandas as pd
from datetime import datetime, timezone, timedelta

from backend.data_pipeline.financial_service import (
    get_financial_vintage,
    get_latest_financial_data,
    _normalize_eval_timestamp,
    _normalize_pub_timestamp,
)
from backend.data_pipeline.data_service import get_latest_price, get_stock_data
from backend.data_pipeline.stock_snapshot_service import get_stock_snapshot
from backend.database.connection import open_db_connection


@pytest.fixture
def isolated_pit_db():
    """Creates a temporary isolated SQLite database with companies and quarterly_financial_vintages."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        db_path = tf.name

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT UNIQUE NOT NULL,
            company_name TEXT NOT NULL,
            sector TEXT,
            industry TEXT,
            sector_id INTEGER DEFAULT 1,
            industry_id INTEGER DEFAULT 1,
            is_active BOOLEAN DEFAULT 1,
            status TEXT DEFAULT 'ACTIVE',
            source TEXT DEFAULT 'INITIAL_UNIVERSE',
            migration_batch_id TEXT
        );
    """)

    cur.execute("""
        CREATE TABLE sectors (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL
        );
    """)

    cur.execute("""
        CREATE TABLE industries (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            sector_id INTEGER
        );
    """)

    cur.execute("""
        CREATE TABLE quarterly_financial_vintages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            quarter TEXT NOT NULL,
            period_start_date TEXT,
            period_end_date TEXT NOT NULL,
            accounting_standard TEXT DEFAULT 'IND-AS',
            filing_scope TEXT DEFAULT 'STANDALONE',
            company_filing_type TEXT DEFAULT 'QUARTERLY_FINANCIAL',
            internal_revision_type TEXT DEFAULT 'INITIAL_FILING',
            verification_status TEXT NOT NULL,
            research_eligibility TEXT NOT NULL,
            version_sequence INTEGER DEFAULT 1,
            parent_vintage_id INTEGER,
            exchange TEXT DEFAULT 'NSE',
            exchange_broadcast_id TEXT,
            publication_date TEXT,
            publication_timestamp TEXT,
            effective_trading_date TEXT,
            market_session TEXT,
            ingested_at TEXT,
            revenue REAL,
            operating_profit REAL,
            net_profit REAL,
            eps REAL,
            is_banking_institution INTEGER DEFAULT 0,
            net_interest_income REAL,
            capital_adequacy_ratio REAL,
            gross_npa_pct REAL,
            net_npa_pct REAL,
            total_assets REAL,
            total_equity REAL,
            total_debt REAL,
            current_liabilities REAL,
            roe REAL,
            roce REAL,
            debt_equity REAL,
            operating_margin REAL,
            net_margin REAL,
            source_document_url TEXT,
            source_document_hash TEXT,
            verification_notes TEXT,
            migration_batch_id TEXT,
            FOREIGN KEY (company_id) REFERENCES companies(id)
        );
    """)

    cur.execute("""
        CREATE TABLE daily_prices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            date TEXT NOT NULL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume INTEGER,
            migration_batch_id TEXT,
            FOREIGN KEY (company_id) REFERENCES companies(id),
            UNIQUE(company_id, date)
        );
    """)

    cur.execute("""
        CREATE TABLE technical_indicators (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            date TEXT NOT NULL,
            rsi REAL,
            macd REAL,
            macd_signal REAL,
            macd_histogram REAL,
            ema_20 REAL,
            ema_50 REAL,
            ema_200 REAL,
            technical_score REAL,
            migration_batch_id TEXT,
            FOREIGN KEY (company_id) REFERENCES companies(id),
            UNIQUE(company_id, date)
        );
    """)

    # Seed sector & industry
    cur.execute("INSERT INTO sectors (id, name) VALUES (1, 'Energy');")
    cur.execute("INSERT INTO industries (id, name, sector_id) VALUES (1, 'Oil & Gas', 1);")

    # Seed test company
    cur.execute("""
        INSERT INTO companies (id, symbol, company_name, sector, industry, is_active, status)
        VALUES (1, 'TESTCORP', 'Test Corporation', 'Energy', 'Oil & Gas', 1, 'ACTIVE');
    """)

    # Seed market data up to 2026-09-30
    for i in range(1, 30):
        d_str = f"2026-09-{i:02d}"
        cur.execute("""
            INSERT INTO daily_prices (company_id, date, open, high, low, close, volume)
            VALUES (1, ?, 100.0, 105.0, 99.0, 102.0, 100000);
        """, (d_str,))
        cur.execute("""
            INSERT INTO technical_indicators (company_id, date, rsi, macd, macd_signal, macd_histogram, ema_20, ema_50, ema_200, technical_score)
            VALUES (1, ?, 50.0, 1.0, 0.8, 0.2, 101.0, 100.0, 95.0, 60.0);
        """, (d_str,))

    # Seed test financial vintages
    # Q1: published on 2026-05-15 (effective 2026-05-16), VERIFIED_ELIGIBLE
    cur.execute("""
        INSERT INTO quarterly_financial_vintages (
            company_id, quarter, period_end_date, verification_status, research_eligibility,
            publication_date, publication_timestamp, effective_trading_date,
            revenue, net_profit, eps, debt_equity, operating_margin, net_margin
        ) VALUES (
            1, '2026-Q1', '2026-03-31', 'AUTHENTIC_VERIFIED', 'VERIFIED_ELIGIBLE',
            '2026-05-15', '2026-05-15 16:30:00.123456+05:30', '2026-05-16',
            10000.0, 1500.0, 15.0, 0.5, 20.0, 15.0
        );
    """)

    # Q2: published on 2026-08-15 (effective 2026-08-16), VERIFIED_ELIGIBLE
    cur.execute("""
        INSERT INTO quarterly_financial_vintages (
            company_id, quarter, period_end_date, verification_status, research_eligibility,
            publication_date, publication_timestamp, effective_trading_date,
            revenue, net_profit, eps, debt_equity, operating_margin, net_margin
        ) VALUES (
            1, '2026-Q2', '2026-06-30', 'AUTHENTIC_VERIFIED', 'VERIFIED_ELIGIBLE',
            '2026-08-15', '2026-08-15 17:00:00.000000+05:30', '2026-08-16',
            12000.0, 1800.0, 18.0, 0.45, 22.0, 15.0
        );
    """)

    # Q3: published on 2026-11-15 (future relative to evaluation date 2026-09-20)
    cur.execute("""
        INSERT INTO quarterly_financial_vintages (
            company_id, quarter, period_end_date, verification_status, research_eligibility,
            publication_date, publication_timestamp, effective_trading_date,
            revenue, net_profit, eps, debt_equity, operating_margin, net_margin
        ) VALUES (
            1, '2026-Q3', '2026-09-30', 'AUTHENTIC_VERIFIED', 'VERIFIED_ELIGIBLE',
            '2026-11-15', '2026-11-15 18:00:00.000000+05:30', '2026-11-16',
            15000.0, 2200.0, 22.0, 0.40, 25.0, 14.6
        );
    """)

    # Q4: Record with NULL publication timestamp (unverified operational only)
    cur.execute("""
        INSERT INTO quarterly_financial_vintages (
            company_id, quarter, period_end_date, verification_status, research_eligibility,
            publication_date, publication_timestamp, effective_trading_date,
            revenue, net_profit, eps, debt_equity, operating_margin, net_margin
        ) VALUES (
            1, '2025-Q4', '2025-12-31', 'AUTHENTIC_UNVERIFIED', 'UNVERIFIED_OPERATIONAL_ONLY',
            NULL, NULL, '2026-02-15',
            8000.0, 1000.0, 10.0, 0.6, 18.0, 12.5
        );
    """)

    conn.commit()
    conn.close()

    yield db_path

    # Teardown
    try:
        os.remove(db_path)
    except Exception:
        pass


def test_pit_01_published_before_eval_date_is_eligible(isolated_pit_db, monkeypatch):
    """Case 1: Record published before evaluation date is eligible for consideration."""
    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.financial_service.DATABASE_PATH", isolated_pit_db)
    
    # As of 2026-06-01: Q1 (effective 2026-05-16) is eligible
    df = get_financial_vintage("TESTCORP", evaluation_date="2026-06-01", mode="STRICT_RESEARCH")
    assert not df.empty
    assert len(df) == 1
    assert df.iloc[0]["quarter"] == "2026-Q1"
    assert df.iloc[0]["revenue"] == 10000.0


def test_pit_02_published_after_eval_date_is_excluded(isolated_pit_db, monkeypatch):
    """Case 2: Record published after evaluation date is strictly excluded (no look-ahead)."""
    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.financial_service.DATABASE_PATH", isolated_pit_db)

    # As of 2026-08-01: Q2 (published 2026-08-15) MUST NOT be visible
    df = get_financial_vintage("TESTCORP", evaluation_date="2026-08-01", mode="STRICT_RESEARCH")
    assert not df.empty
    assert len(df) == 1
    assert df.iloc[-1]["quarter"] == "2026-Q1"
    assert "2026-Q2" not in df["quarter"].values
    assert "2026-Q3" not in df["quarter"].values


def test_pit_03_null_publication_timestamp_handled_conservatively(isolated_pit_db, monkeypatch):
    """Case 3: Record with NULL publication timestamp is excluded in STRICT_RESEARCH mode."""
    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.financial_service.DATABASE_PATH", isolated_pit_db)

    # In STRICT_RESEARCH mode, Q4 (NULL pub timestamp) MUST be excluded
    df_strict = get_financial_vintage("TESTCORP", evaluation_date="2026-03-01", mode="STRICT_RESEARCH")
    assert df_strict.empty or "2025-Q4" not in df_strict["quarter"].values

    # In OPERATIONAL mode, Q4 is permitted only after effective_trading_date (2026-02-15)
    df_op_before = get_financial_vintage("TESTCORP", evaluation_date="2026-02-01", mode="OPERATIONAL")
    assert "2025-Q4" not in df_op_before["quarter"].values

    df_op_after = get_financial_vintage("TESTCORP", evaluation_date="2026-02-20", mode="OPERATIONAL")
    assert "2025-Q4" in df_op_after["quarter"].values


def test_pit_04_unpromoted_operational_record_not_promoted(isolated_pit_db, monkeypatch):
    """Case 4: An AUTHENTIC_VERIFIED record with UNVERIFIED_OPERATIONAL_ONLY is not promoted in STRICT_RESEARCH."""
    conn = sqlite3.connect(isolated_pit_db)
    cur = conn.cursor()
    # Insert an unpromoted record with distinct period_end_date (2025-09-30)
    cur.execute("""
        INSERT INTO quarterly_financial_vintages (
            company_id, quarter, period_end_date, verification_status, research_eligibility,
            publication_date, publication_timestamp, effective_trading_date,
            revenue, net_profit, eps
        ) VALUES (
            1, '2025-Q3', '2025-09-30', 'AUTHENTIC_VERIFIED', 'UNVERIFIED_OPERATIONAL_ONLY',
            '2026-02-10', '2026-02-10 17:00:00+05:30', '2026-02-11',
            9500.0, 1100.0, 11.0
        );
    """)
    conn.commit()
    conn.close()

    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.financial_service.DATABASE_PATH", isolated_pit_db)

    # In STRICT_RESEARCH, this record MUST be excluded despite AUTHENTIC_VERIFIED
    df_strict = get_financial_vintage("TESTCORP", evaluation_date="2026-06-01", mode="STRICT_RESEARCH")
    assert "2025-Q3" not in df_strict["quarter"].values

    # In OPERATIONAL mode, it is visible
    df_op = get_financial_vintage("TESTCORP", evaluation_date="2026-06-01", mode="OPERATIONAL")
    assert "2025-Q3" in df_op["quarter"].values


def test_pit_05_authentic_unverified_cannot_become_research_eligible(isolated_pit_db, monkeypatch):
    """Case 5: AUTHENTIC_UNVERIFIED cannot be returned in STRICT_RESEARCH mode under any date."""
    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.financial_service.DATABASE_PATH", isolated_pit_db)

    # Even far in the future, AUTHENTIC_UNVERIFIED 2025-Q4 is never returned in STRICT_RESEARCH
    df_strict = get_financial_vintage("TESTCORP", evaluation_date="2030-01-01", mode="STRICT_RESEARCH")
    assert "2025-Q4" not in df_strict["quarter"].values


def test_pit_06_market_data_excludes_future_dates(isolated_pit_db, monkeypatch):
    """Case 6: Historical market data does not include future trading dates relative to evaluation_date."""
    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.data_service.DATABASE_PATH", isolated_pit_db)

    # As of 2026-09-10
    latest = get_latest_price("TESTCORP", evaluation_date="2026-09-10")
    assert latest is not None
    assert str(latest["date"])[:10] <= "2026-09-10"

    hist = get_stock_data("TESTCORP", end_date="2026-09-10")
    assert not hist.empty
    assert (hist["date"].astype(str).str[:10] <= "2026-09-10").all()
    assert (hist["date"].astype(str).str[:10] > "2026-09-10").sum() == 0


def test_pit_07_timezone_boundary_handling():
    """Case 7: Evaluation dates across timezone boundaries behave correctly."""
    # 2026-11-16T06:00:00+05:30 in IST converts to 2026-11-16 00:30:00 UTC
    ts_ist_morning = _normalize_pub_timestamp("2026-11-16 06:00:00+05:30")
    assert ts_ist_morning == pd.Timestamp("2026-11-16 00:30:00")

    # Evaluation date 2026-11-15 cutoff is 2026-11-15 23:59:59.999999 UTC
    eval_ts = _normalize_eval_timestamp("2026-11-15")
    # Morning of Nov 16 IST is strictly after Nov 15 end-of-day UTC
    assert ts_ist_morning > eval_ts


def test_pit_08_equivalent_timestamps_produce_consistent_results():
    """Case 8: Equivalent timestamps representing the same instant produce consistent results."""
    t1 = _normalize_pub_timestamp("2026-05-15 11:00:00+00:00")
    t2 = _normalize_pub_timestamp("2026-05-15 16:30:00+05:30")
    assert t1 == t2
    assert t1.value == t2.value


def test_pit_09_microsecond_precision_preserved():
    """Case 9: Microsecond precision is preserved during timestamp normalization."""
    ts1 = _normalize_pub_timestamp("2026-05-15 16:30:00.123456+05:30")
    ts2 = _normalize_pub_timestamp("2026-05-15 16:30:00.123457+05:30")
    assert ts1 < ts2
    assert ts1.microsecond == 123456
    assert ts2.microsecond == 123457


def test_pit_10_missing_historical_data_produces_explicit_incomplete_result(isolated_pit_db, monkeypatch):
    """Case 10: Missing historical data produces an explicit incomplete-data result without fabricated scores."""
    monkeypatch.setattr("backend.config.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.financial_service.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.data_service.DATABASE_PATH", isolated_pit_db)
    monkeypatch.setattr("backend.data_pipeline.classification_service.DATABASE_PATH", isolated_pit_db)

    # Symbol with no financial data
    conn = sqlite3.connect(isolated_pit_db)
    cur = conn.cursor()
    cur.execute("INSERT INTO companies (id, symbol, company_name, sector, industry, is_active) VALUES (99, 'NODATA', 'No Data Corp', 'Energy', 'Oil & Gas', 1);")
    conn.commit()
    conn.close()

    snapshot = get_stock_snapshot("NODATA", evaluation_date="2026-09-10")
    assert snapshot["status"] in ("INCOMPLETE", "PARTIAL")
    assert snapshot["financial"] is None
    assert "Latest financial data unavailable" in snapshot["data_quality"]["warnings"]
