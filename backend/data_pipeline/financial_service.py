from typing import Optional, Dict, Any, List, Tuple
"""
Financial Data Service
======================

Data Engineering Layer — Financial Vintage Architecture

Purpose:
    Provide standardized, Point-in-Time (PIT) compliant financial data to downstream
    logic engineering layers and API endpoints from the `quarterly_financial_vintages` table.

Architecture:
    Downstream logic layers (ROE, ROCE, Growth, Debt/Equity, Profit Margin,
    Fundamental Analyzer Facade, and Stock Snapshot Service) consume:

        get_financial_data(symbol, evaluation_date=None)
        get_latest_financial_data(symbol, evaluation_date=None)
        get_financial_vintage(symbol, evaluation_date=None, mode="OPERATIONAL", limit_quarters=8)

    instead of accessing SQLite / PostgreSQL directly.

Modes Supported:
    - STRICT_RESEARCH:
        Only returns records with verification_status='AUTHENTIC_VERIFIED' and
        research_eligibility='VERIFIED_ELIGIBLE'. Requires valid publication timestamps.
        Zero unverified operational fallback.
    - OPERATIONAL (default):
        Returns both verified and authentic unverified records following statutory
        SEBI LODR 45-day calendar lag policy. Gated from backtesting research.

Point-in-Time Governance Invariants:
    1. Effective Trading Date: Records are strictly knowable only on or after effective_trading_date.
    2. Zero Lookahead: An evaluation_date in the past strictly filters out future filings.
    3. Restatement Versioning: Later corporate restatements only apply on or after their own effective date.
    4. Anti-Fabrication: NULL values in revenue, NII, or balance sheet metrics are NEVER coerced to 0.0.
"""

import re
from pathlib import Path
import pandas as pd

# ============================================================
# PROJECT PATHS & DATABASE ACCESS LAYER
# ============================================================

from backend.config import DATABASE_PATH, PROJECT_ROOT
from backend.database.connection import get_db_connection, open_db_connection, DatabaseEngine

_HAS_PUB_DATE_CACHE = {}

def _check_has_pub_date(cursor, engine) -> bool:
    """Check if the underlying database table has publication_date."""
    if engine == DatabaseEngine.POSTGRESQL:
        if "postgresql" in _HAS_PUB_DATE_CACHE:
            return _HAS_PUB_DATE_CACHE["postgresql"]
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name IN ('quarterly_financial_vintages', 'quarterly_results')"
        )
        table_cols = [r["column_name"] for r in cursor.fetchall()]
        has = "publication_date" in table_cols
        _HAS_PUB_DATE_CACHE["postgresql"] = has
        return has
    else:
        cursor.execute("PRAGMA table_info(quarterly_financial_vintages)")
        cols = [row[1] for row in cursor.fetchall()]
        if not cols:
            cursor.execute("PRAGMA table_info(quarterly_results)")
            cols = [row[1] for row in cursor.fetchall()]
        return "publication_date" in cols


FINANCIAL_COLUMNS = [
    "symbol",
    "company_name",
    "sector",
    "industry",
    "quarter",
    "revenue",
    "net_profit",
    "eps",
    "roe",
    "roce",
    "debt_equity",
    "operating_margin",
    "net_margin",
]

BANKING_COLUMNS = [
    "is_banking_institution",
    "net_interest_income",
    "capital_adequacy_ratio",
    "gross_npa_pct",
    "net_npa_pct",
    "total_assets",
    "total_equity",
    "total_debt",
    "current_liabilities",
]

VINTAGE_METADATA_COLUMNS = [
    "period_start_date",
    "period_end_date",
    "filing_scope",
    "verification_status",
    "research_eligibility",
    "publication_timestamp",
    "effective_trading_date",
    "version_sequence",
]

ALL_RETURN_COLUMNS = FINANCIAL_COLUMNS + ["publication_date"] + BANKING_COLUMNS + [
    c for c in VINTAGE_METADATA_COLUMNS if c != "publication_date"
]


# ============================================================
# HELPER: PARSE QUARTER PERIOD END & TIMESTAMPS
# ============================================================

def parse_quarter_period_end(quarter_val):
    """
    Parse a quarter string (e.g., '2025-Q1', '2025-03-31', 'FY24-Q1') into its period-end Timestamp.
    Returns None if parsing fails.
    """
    if pd.isna(quarter_val) or quarter_val is None:
        return None
    val_str = str(quarter_val).strip()
    if not val_str:
        return None

    # Handle Indian / standard fiscal year notation, e.g. FY24-Q1, FY2024-Q1
    fy_match = re.match(r"^FY\s*(\d{2,4})[-_ ]?Q([1-4])$", val_str, re.IGNORECASE)
    if fy_match:
        yr = int(fy_match.group(1))
        if yr < 100:
            yr += 2000
        q = int(fy_match.group(2))
        if q == 1:
            return pd.Timestamp(f"{yr-1}-06-30 23:59:59.999999")
        elif q == 2:
            return pd.Timestamp(f"{yr-1}-09-30 23:59:59.999999")
        elif q == 3:
            return pd.Timestamp(f"{yr-1}-12-31 23:59:59.999999")
        elif q == 4:
            return pd.Timestamp(f"{yr}-03-31 23:59:59.999999")

    try:
        p = pd.Period(val_str)
        return p.end_time
    except Exception:
        pass
    try:
        ts = pd.to_datetime(val_str)
        return pd.Period(ts, freq="Q").end_time
    except Exception:
        pass
    return None


def _normalize_eval_timestamp(evaluation_date) -> pd.Timestamp:
    """
    Parse an evaluation_date into a timezone-naive UTC pd.Timestamp.
    Applies end-of-day semantics (23:59:59.999999) to date-only strings (YYYY-MM-DD).
    """
    eval_str = str(evaluation_date).strip()
    try:
        if len(eval_str) == 10 and eval_str.count("-") == 2:
            ts = pd.Timestamp(f"{eval_str} 23:59:59.999999")
        else:
            ts = pd.to_datetime(eval_str)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        return ts
    except Exception as exc:
        raise ValueError(
            f"Invalid evaluation_date '{evaluation_date}'. Expected YYYY-MM-DD or timestamp."
        ) from exc


def _normalize_pub_timestamp(pub_val) -> Optional[pd.Timestamp]:
    """Parse a publication_date into a timezone-naive UTC pd.Timestamp."""
    if pd.isna(pub_val) or pub_val is None:
        return None
    val_str = str(pub_val).strip()
    if not val_str:
        return None
    try:
        ts = pd.to_datetime(val_str)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        return ts
    except Exception:
        return None


def _query_legacy_quarterly_results(cursor, engine, symbol, evaluation_date, limit_quarters=None, mode="OPERATIONAL") -> pd.DataFrame:
    """Fallback query against legacy quarterly_results table for unit test fixtures."""
    has_pub_date = _check_has_pub_date(cursor, engine)
    pub_col_sql = ", quarterly_results.publication_date" if has_pub_date else ", NULL AS publication_date"
    query = f"""
        SELECT
            companies.symbol,
            companies.company_name,
            companies.sector,
            companies.industry,
            quarterly_results.quarter,
            quarterly_results.revenue,
            quarterly_results.net_profit,
            quarterly_results.eps,
            quarterly_results.roe,
            quarterly_results.roce,
            quarterly_results.debt_equity,
            quarterly_results.operating_margin,
            quarterly_results.net_margin
            {pub_col_sql}
        FROM quarterly_results
        INNER JOIN companies ON companies.id = quarterly_results.company_id
        WHERE companies.symbol = ?
        ORDER BY quarterly_results.quarter ASC
    """
    cursor.execute(query, (symbol,))
    raw_rows = cursor.fetchall()
    if not raw_rows:
        empty_df = pd.DataFrame(columns=ALL_RETURN_COLUMNS)
        empty_df.attrs["data_eligibility_status"] = "NO_ELIGIBLE_RECORDS" if evaluation_date else "NO_RECORDS"
        empty_df.attrs["evaluation_date"] = evaluation_date
        empty_df.attrs["mode"] = mode
        return empty_df

    data = pd.DataFrame([dict(r) for r in raw_rows])
    if data.empty:
        data.attrs["data_eligibility_status"] = "NO_RECORDS"
        data.attrs["mode"] = mode
        return data

    if evaluation_date is None:
        if mode == "STRICT_RESEARCH":
            data = data[data["publication_date"].notna() & (data["publication_date"] != "")]
        if limit_quarters:
            data = data.iloc[-limit_quarters:]
        data.attrs["data_eligibility_status"] = "LATEST_CURRENT"
        data.attrs["evaluation_date"] = None
        data.attrs["mode"] = mode
        return data

    eval_ts = _normalize_eval_timestamp(evaluation_date)
    eligible_indices = []
    statuses = []
    for idx, row in data.iterrows():
        q_val = row.get("quarter")
        pub_val = row.get("publication_date")
        period_end = parse_quarter_period_end(q_val)
        if period_end is None:
            continue
        if period_end.tzinfo is not None:
            period_end = period_end.tz_convert("UTC").tz_localize(None)

        pub_ts = _normalize_pub_timestamp(pub_val)
        if pub_ts is not None:
            if pub_ts <= eval_ts:
                eligible_indices.append(idx)
                statuses.append("VERIFIED_POINT_IN_TIME")
        elif mode != "STRICT_RESEARCH":
            avail_ts = period_end + pd.Timedelta(days=45)
            if avail_ts <= eval_ts:
                eligible_indices.append(idx)
                statuses.append("PERIOD_ELIGIBLE_FALLBACK_LAG")

    if not eligible_indices:
        empty_df = pd.DataFrame(columns=ALL_RETURN_COLUMNS)
        empty_df.attrs["data_eligibility_status"] = "NO_ELIGIBLE_RECORDS"
        empty_df.attrs["evaluation_date"] = evaluation_date
        empty_df.attrs["mode"] = mode
        return empty_df

    res_df = data.loc[eligible_indices].copy()
    if limit_quarters:
        res_df = res_df.iloc[-limit_quarters:]
    has_fallback = any(s == "PERIOD_ELIGIBLE_FALLBACK_LAG" for s in statuses)
    res_df.attrs["data_eligibility_status"] = "PERIOD_ELIGIBLE_FALLBACK_LAG" if has_fallback else "VERIFIED_POINT_IN_TIME"
    res_df.attrs["evaluation_date"] = evaluation_date
    res_df.attrs["mode"] = mode
    return res_df


# ============================================================
# CORE VINTAGE RETRIEVAL SERVICE: get_financial_vintage
# ============================================================

_FINANCIAL_VINTAGE_CACHE: Dict[Tuple, pd.DataFrame] = {}


def clear_financial_vintage_cache():
    """Clear in-memory financial vintage cache."""
    _FINANCIAL_VINTAGE_CACHE.clear()


def get_financial_vintage(
    symbol: str,
    evaluation_date: Optional[str] = None,
    mode: str = "OPERATIONAL",
    limit_quarters: Optional[int] = 8,
    filing_scope: Optional[str] = None,
) -> pd.DataFrame:
    """
    Standardized Point-in-Time financial vintage retrieval service.

    Parameters
    ----------
    symbol : str
        NSE ticker symbol without .NS.
    evaluation_date : str, optional
        Point-in-Time cutoff date (YYYY-MM-DD). If None, latest current snapshot is returned.
    mode : str
        - "STRICT_RESEARCH":
            * Only returns records with research_eligibility = 'VERIFIED_ELIGIBLE'
            * Requires verification_status = 'AUTHENTIC_VERIFIED' (or 'VERIFIED')
            * Requires non-null publication_timestamp.
            * Excludes unverified operational-only records.
        - "OPERATIONAL":
            * Returns both verified and authentic unverified records.
            * Uses effective_trading_date (which enforces 45-day statutory lag for unverified).
            * Excludes QUARANTINED, SUPERSEDED, and PROVISIONAL_DEMO records.
    limit_quarters : int, optional
        Maximum number of trailing quarters to return (default 8). If None, all eligible quarters.
    filing_scope : str, optional
        Filing scope ('CONSOLIDATED' or 'STANDALONE'). If None, returns all available scopes.

    Returns
    -------
    pandas.DataFrame
        Chronologically sorted financial records (oldest to newest quarter).
        DataFrame.attrs contains:
            - 'data_eligibility_status':
                * 'VERIFIED_POINT_IN_TIME' (if all returned records are verified)
                * 'PERIOD_ELIGIBLE_FALLBACK_LAG' (if operational unverified records are included)
                * 'LATEST_CURRENT' (if evaluation_date is None)
                * 'NO_ELIGIBLE_RECORDS' / 'NO_RECORDS' (if empty)
            - 'evaluation_date': evaluation_date
            - 'mode': mode
    """
    if not symbol or not isinstance(symbol, str):
        empty_df = pd.DataFrame(columns=ALL_RETURN_COLUMNS)
        empty_df.attrs["data_eligibility_status"] = "INVALID_SYMBOL"
        empty_df.attrs["evaluation_date"] = evaluation_date
        empty_df.attrs["mode"] = mode
        return empty_df

    symbol = symbol.upper().strip()
    norm_mode = mode.upper().strip() if mode else "OPERATIONAL"

    if norm_mode not in ("STRICT_RESEARCH", "OPERATIONAL"):
        raise ValueError(f"Invalid mode '{mode}'. Expected 'STRICT_RESEARCH' or 'OPERATIONAL'.")

    eval_date_str = None
    if evaluation_date is not None:
        eval_date_str = str(evaluation_date).strip()[:10]

    cache_key = (symbol, eval_date_str, norm_mode, limit_quarters, filing_scope, str(DATABASE_PATH))
    if cache_key in _FINANCIAL_VINTAGE_CACHE:
        cached_df = _FINANCIAL_VINTAGE_CACHE[cache_key].copy()
        cached_df.attrs = dict(_FINANCIAL_VINTAGE_CACHE[cache_key].attrs)
        return cached_df

    where_clauses = ["c.symbol = ?"]
    params = [symbol]

    if norm_mode == "STRICT_RESEARCH":
        where_clauses.append("v.research_eligibility = 'VERIFIED_ELIGIBLE'")
        where_clauses.append("v.verification_status IN ('AUTHENTIC_VERIFIED', 'VERIFIED')")
        where_clauses.append("v.publication_timestamp IS NOT NULL AND v.publication_timestamp != ''")
        if eval_date_str:
            where_clauses.append("v.effective_trading_date <= ?")
            params.append(eval_date_str)
    else:
        # OPERATIONAL mode: verified + unverified operational
        where_clauses.append("v.research_eligibility IN ('VERIFIED_ELIGIBLE', 'UNVERIFIED_OPERATIONAL_ONLY')")
        where_clauses.append("v.verification_status IN ('AUTHENTIC_VERIFIED', 'AUTHENTIC_UNVERIFIED', 'VERIFIED')")
        if eval_date_str:
            where_clauses.append("v.effective_trading_date <= ?")
            params.append(eval_date_str)

    if filing_scope:
        where_clauses.append("v.filing_scope = ?")
        params.append(filing_scope.upper().strip())

    where_sql = " AND ".join(where_clauses)

    with get_db_connection(DATABASE_PATH) as connection:
        cursor = connection.cursor()
        
        # Resolve publication date column name dynamically between SQLite and PostgreSQL
        if connection.engine == DatabaseEngine.POSTGRESQL:
            cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'quarterly_financial_vintages'")
            v_cols = [r["column_name"] for r in cursor.fetchall()]
        else:
            cursor.execute("PRAGMA table_info(quarterly_financial_vintages)")
            v_cols = [r[1] for r in cursor.fetchall()]

        if not v_cols:
            # Fallback to legacy quarterly_results if quarterly_financial_vintages does not exist in active database (e.g. unit test fixtures)
            return _query_legacy_quarterly_results(cursor, connection.engine, symbol, evaluation_date, limit_quarters=limit_quarters, mode=norm_mode)

        if connection.engine == DatabaseEngine.POSTGRESQL:
            where_sql = where_sql.replace(" AND v.publication_timestamp != ''", "")

        pub_date_col = "v.publication_date" if "publication_date" in v_cols else ("v.published_at AS publication_date" if "published_at" in v_cols else "NULL AS publication_date")
        pub_ts_col = "v.publication_timestamp" if "publication_timestamp" in v_cols else ("v.published_at AS publication_timestamp" if "published_at" in v_cols else "NULL AS publication_timestamp")

        query = f"""
        SELECT * FROM (
            SELECT 
                c.symbol, c.company_name, c.sector, c.industry,
                v.quarter, v.period_start_date, v.period_end_date, v.filing_scope,
                v.verification_status, v.research_eligibility,
                {pub_date_col}, {pub_ts_col}, v.effective_trading_date,
                v.version_sequence,
                v.revenue, v.operating_profit, v.net_profit, v.eps,
                v.is_banking_institution, v.net_interest_income,
                v.capital_adequacy_ratio, v.gross_npa_pct, v.net_npa_pct,
                v.total_assets, v.total_equity, v.total_debt, v.current_liabilities,
                v.roe, v.roce, v.debt_equity, v.operating_margin, v.net_margin,
                ROW_NUMBER() OVER (
                    PARTITION BY v.company_id, v.period_end_date
                    ORDER BY v.version_sequence DESC
                ) as rn
            FROM quarterly_financial_vintages v
            JOIN companies c ON c.id = v.company_id
            WHERE {where_sql}
        ) sub
        WHERE rn = 1
        ORDER BY period_end_date ASC
        """

        cursor.execute(query, params)
        raw_rows = cursor.fetchall()

    if not raw_rows:
        empty_df = pd.DataFrame(columns=ALL_RETURN_COLUMNS)
        empty_df.attrs["data_eligibility_status"] = "NO_ELIGIBLE_RECORDS" if evaluation_date else "NO_RECORDS"
        empty_df.attrs["evaluation_date"] = evaluation_date
        empty_df.attrs["mode"] = norm_mode
        return empty_df

    rows = [dict(r) for r in raw_rows]

    # Trailing limit
    if limit_quarters is not None and limit_quarters > 0:
        rows = rows[-limit_quarters:]

    df = pd.DataFrame(rows)
    if "rn" in df.columns:
        df = df.drop(columns=["rn"])

    # Cast numeric columns safely, preserving SQL NULL / None without coercing to 0.0
    numeric_cols = [
        "revenue", "operating_profit", "net_profit", "eps",
        "net_interest_income", "capital_adequacy_ratio", "gross_npa_pct", "net_npa_pct",
        "total_assets", "total_equity", "total_debt", "current_liabilities",
        "roe", "roce", "debt_equity", "operating_margin", "net_margin"
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # Determine eligibility status
    if evaluation_date is None:
        overall_status = "LATEST_CURRENT"
    elif norm_mode == "STRICT_RESEARCH":
        overall_status = "VERIFIED_POINT_IN_TIME"
    else:
        has_unverified = (df["research_eligibility"] == "UNVERIFIED_OPERATIONAL_ONLY").any()
        overall_status = "PERIOD_ELIGIBLE_FALLBACK_LAG" if has_unverified else "VERIFIED_POINT_IN_TIME"

    df.attrs["data_eligibility_status"] = overall_status
    df.attrs["evaluation_date"] = evaluation_date
    df.attrs["mode"] = norm_mode

    if len(_FINANCIAL_VINTAGE_CACHE) > 512:
        _FINANCIAL_VINTAGE_CACHE.clear()
    cached_to_store = df.copy()
    cached_to_store.attrs = dict(df.attrs)
    _FINANCIAL_VINTAGE_CACHE[cache_key] = cached_to_store

    return df


# ============================================================
# GET FINANCIAL DATA: Backwards-compatible public function
# ============================================================

def get_financial_data(
    symbol: str,
    evaluation_date: Optional[str] = None,
    reporting_lag_days: int = 45,
    mode: Optional[str] = None,
    limit_quarters: Optional[int] = None,
    require_verified_publication_date: bool = False,
) -> pd.DataFrame:
    """
    Standard public interface to retrieve financial data for a stock.
    Maintains complete backwards compatibility with legacy callers while routing
    internally to `get_financial_vintage()`.

    Parameters
    ----------
    symbol : str
        NSE symbol without .NS.
    evaluation_date : str, optional
        Point-in-Time cutoff date (YYYY-MM-DD).
    reporting_lag_days : int
        Conservative fallback lag (preserved for interface compatibility).
    mode : str, optional
        Explicit mode override ("STRICT_RESEARCH" or "OPERATIONAL"). Default is "OPERATIONAL".
    limit_quarters : int, optional
        Maximum number of trailing quarters to return.
    require_verified_publication_date : bool
        If True, restricts retrieval to STRICT_RESEARCH mode (verified publication date).
    """
    if require_verified_publication_date and mode is not None and mode.upper().strip() != "STRICT_RESEARCH":
        raise ValueError(
            f"Contradictory arguments: require_verified_publication_date=True conflicts with mode='{mode}'."
        )

    if mode is not None:
        resolved_mode = mode.upper().strip()
    elif require_verified_publication_date:
        resolved_mode = "STRICT_RESEARCH"
    else:
        resolved_mode = "OPERATIONAL"

    return get_financial_vintage(
        symbol=symbol,
        evaluation_date=evaluation_date,
        mode=resolved_mode,
        limit_quarters=limit_quarters,
    )


# ============================================================
# GET LATEST FINANCIAL DATA: Backwards-compatible public function
# ============================================================

def get_latest_financial_data(
    symbol: str,
    evaluation_date: Optional[str] = None,
    reporting_lag_days: int = 45,
    require_verified_publication_date: bool = False,
    mode: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Return the most recent available financial record for a stock,
    strictly enforcing Point-in-Time public availability on evaluation_date.

    Parameters
    ----------
    symbol : str
        NSE symbol without .NS.
    evaluation_date : str, optional
        Point-in-Time cutoff date (YYYY-MM-DD).
    reporting_lag_days : int
        Conservative fallback lag (preserved for interface compatibility).
    require_verified_publication_date : bool
        If True, restricts retrieval to STRICT_RESEARCH mode (verified publication date).
    mode : str, optional
        Explicit mode override ("STRICT_RESEARCH" or "OPERATIONAL").

    Returns
    -------
    dict or None
        Dictionary of financial metrics, or None if no eligible records exist.
    """
    if not symbol or not isinstance(symbol, str):
        return None

    if require_verified_publication_date and mode is not None and mode.upper().strip() != "STRICT_RESEARCH":
        raise ValueError(
            f"Contradictory arguments: require_verified_publication_date=True conflicts with mode='{mode}'."
        )

    resolved_mode = mode.upper().strip() if mode else ("STRICT_RESEARCH" if require_verified_publication_date else "OPERATIONAL")

    df = get_financial_vintage(
        symbol=symbol,
        evaluation_date=evaluation_date,
        mode=resolved_mode,
        limit_quarters=1,
    )

    if df.empty:
        return None

    row = df.iloc[-1].to_dict()
    res = {}

    # Standard financial columns
    for col in FINANCIAL_COLUMNS:
        val = row.get(col)
        if col in ["revenue", "net_profit", "eps", "roe", "roce", "debt_equity", "operating_margin", "net_margin"]:
            res[col] = float(val) if pd.notna(val) else None
        else:
            res[col] = val if pd.notna(val) else None

    # Banking columns
    for col in BANKING_COLUMNS:
        val = row.get(col)
        if col in [
            "net_interest_income", "capital_adequacy_ratio", "gross_npa_pct",
            "net_npa_pct", "total_assets", "total_equity", "total_debt", "current_liabilities"
        ]:
            res[col] = float(val) if pd.notna(val) else None
        elif col == "is_banking_institution":
            res[col] = int(val) if pd.notna(val) else 0
        else:
            res[col] = val if pd.notna(val) else None

    # Metadata & audit fields
    pub_raw = row.get("publication_date")
    res["publication_date"] = str(pub_raw).strip() if pd.notna(pub_raw) and str(pub_raw).strip() else None

    verif_status = row.get("verification_status")
    if verif_status is not None:
        is_verified = (verif_status in ("AUTHENTIC_VERIFIED", "VERIFIED"))
    else:
        is_verified = bool(res["publication_date"])
    res["is_publication_date_verified"] = is_verified

    if evaluation_date is None:
        res["availability_status"] = "LATEST_CURRENT"
    elif is_verified:
        res["availability_status"] = "VERIFIED_POINT_IN_TIME"
    else:
        res["availability_status"] = "PERIOD_ELIGIBLE_FALLBACK_LAG"

    return res


# ============================================================
# GET AVAILABLE FINANCIAL STOCKS
# ============================================================

def get_financial_stocks(mode: str = "OPERATIONAL") -> List[str]:
    """
    Return list of stocks that currently have financial records in the database.
    """
    norm_mode = mode.upper().strip() if mode else "OPERATIONAL"

    where_clause = ""
    if norm_mode == "STRICT_RESEARCH":
        where_clause = "WHERE v.research_eligibility = 'VERIFIED_ELIGIBLE' AND v.verification_status IN ('AUTHENTIC_VERIFIED', 'VERIFIED')"
    else:
        where_clause = "WHERE v.research_eligibility IN ('VERIFIED_ELIGIBLE', 'UNVERIFIED_OPERATIONAL_ONLY')"

    query = f"""
        SELECT DISTINCT
            companies.symbol
        FROM quarterly_financial_vintages v
        INNER JOIN companies
            ON companies.id = v.company_id
        {where_clause}
        ORDER BY companies.symbol
    """

    with get_db_connection(DATABASE_PATH) as connection:
        cursor = connection.cursor()
        cursor.execute(query)
        rows = cursor.fetchall()

    return [r[0] if isinstance(r, (tuple, list)) else r["symbol"] for r in rows]


# ============================================================
# FINANCIAL RECORD COUNT
# ============================================================

def get_financial_record_count(symbol: str, mode: str = "OPERATIONAL") -> int:
    """
    Return the number of financial records available for a stock.
    """
    data = get_financial_data(symbol, mode=mode)
    return len(data)


# ============================================================
# SAVE FINANCIAL HEALTH SCORES
# ============================================================

def save_financial_health_scores(
    symbol: str,
    date: str = None
) -> bool:
    """
    Calculates and persists Financial Health Score metrics for a stock symbol
    into the financial_scores database table.
    """
    from datetime import datetime, timezone
    from backend.engines.financial_engine import analyze_financial_health

    if not symbol or not isinstance(symbol, str) or not symbol.strip():
        return False

    symbol = symbol.strip().upper()

    score_dict = analyze_financial_health(symbol)
    overall_score = score_dict.get("overall_score")

    if overall_score is None or score_dict.get("status") == "INSUFFICIENT":
        return False

    if not date or not isinstance(date, str) or not date.strip():
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    else:
        date_str = date.strip()

    with get_db_connection(DATABASE_PATH) as connection:
        cursor = connection.cursor()

        cursor.execute("SELECT id FROM companies WHERE symbol = ?", (symbol,))
        row = cursor.fetchone()
        if not row:
            return False

        company_id = row[0]
        profitability_score = score_dict.get("profitability_score")
        growth_score = score_dict.get("growth_score")
        valuation_score = score_dict.get("valuation_score")

        cursor.execute(
            "DELETE FROM financial_scores WHERE company_id = ? AND date = ?",
            (company_id, date_str),
        )

        cursor.execute(
            """
            INSERT INTO financial_scores (
                company_id, date, profitability_score, growth_score, valuation_score, overall_score
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (company_id, date_str, profitability_score, growth_score, valuation_score, overall_score),
        )

        connection.commit()
        return True


# ============================================================
# SERVICE TEST
# ============================================================

def main():
    print("=" * 50)
    print("SWING TRADING PLATFORM — FINANCIAL DATA SERVICE TEST")
    print("=" * 50)

    stocks = get_financial_stocks()
    print(f"\nStocks with operational financial data: {len(stocks)}")

    strict_stocks = get_financial_stocks(mode="STRICT_RESEARCH")
    print(f"Stocks with strict verified financial data: {len(strict_stocks)} -> {strict_stocks}")

    for sym in ["TCS", "SBIN"]:
        print(f"\n--- Testing {sym} ---")
        df_oper = get_financial_data(sym, mode="OPERATIONAL")
        df_strict = get_financial_data(sym, mode="STRICT_RESEARCH")
        print(f"  OPERATIONAL records: {len(df_oper)}")
        print(f"  STRICT_RESEARCH records: {len(df_strict)}")

        latest = get_latest_financial_data(sym)
        if latest:
            print(f"  Latest Quarter: {latest.get('quarter')}, Rev: {latest.get('revenue')}, Net Profit: {latest.get('net_profit')}, Verified: {latest.get('is_publication_date_verified')}")

    print("\n" + "=" * 50)
    print("FINANCIAL DATA SERVICE TEST COMPLETE")
    print("=" * 50)


if __name__ == "__main__":
    main()
