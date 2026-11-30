"""
Universe Coverage Service
=========================
Provides decoupled, transparent tracking of market data and financial fundamental
coverage across the dynamic stock universe.

Decoupled Dimensions:
1. Market Data Status:
   - MARKET_DATA_READY: >= 200 daily bars, technical indicators calculated.
   - COLLECTING: 1 - 199 daily bars (insufficient for full technical indicators).
   - STALE: Market data exists, but latest bar is > 7 calendar days old.
   - NO_DATA: 0 daily price bars.

2. Financial Fundamental Status:
   - ELIGIBLE: >= 4 verified quarterly vintages available with PIT lag enforcement.
   - COLD_START_INCOMPLETE: 1 - 3 quarterly vintages available.
   - UNVERIFIED_PENDING: 0 quarterly vintages available (cold start).
   - QUARANTINED: Data integrity or audit anomaly flagged.

3. Composite Signal Readiness:
   - FULLY_COVERED: Technical + Financial data ready.
   - TECHNICAL_ONLY: Technical signals active; financial engine operates under cold-start fallback.
   - ONBOARDING: Technical history still being accumulated.
"""

import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any, Union, Set, Tuple

from backend.config import DATABASE_PATH
from backend.database.connection import open_db_connection, ConnectionWrapper, CursorWrapper, DatabaseEngine
from backend.data_pipeline.stock_universe_service import get_universe_stock, get_active_universe

MINIMUM_MARKET_BARS = 200
MINIMUM_FINANCIAL_QUARTERS = 4
STALE_DAYS_THRESHOLD = 7


_TABLE_COLS_CACHE: Dict[Tuple[str, str], Set[str]] = {}


def _get_table_columns(cur: CursorWrapper, table_name: str) -> Set[str]:
    if cur.engine == DatabaseEngine.POSTGRESQL:
        cache_key = (cur.engine.value, table_name)
        if cache_key in _TABLE_COLS_CACHE:
            return _TABLE_COLS_CACHE[cache_key]
        cur.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ?",
            (table_name,),
        )
        cols = {r["column_name"] for r in cur.fetchall()}
        _TABLE_COLS_CACHE[cache_key] = cols
        return cols
    else:
        cur.execute(f"PRAGMA table_info({table_name})")
        return {r["name"] for r in cur.fetchall()}


def _get_connection(db_path: Optional[Union[Path, str]] = None) -> ConnectionWrapper:
    if db_path is not None and not str(db_path).startswith(("sqlite://", "postgresql://", "postgres://")) and str(db_path) != ":memory:":
        target_path = Path(db_path)
        if not target_path.exists():
            raise FileNotFoundError(f"Database not found at: {target_path}")
    return open_db_connection(db_path)


def get_stock_coverage(symbol: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """
    Returns granular data coverage metrics for a single stock.
    """
    stock = get_universe_stock(symbol, db_path)
    if not stock:
        return None

    company_id = stock["id"]
    conn = _get_connection(db_path)
    try:
        cur = conn.cursor()

        # 1. Inspect daily_prices
        cur.execute(
            """
            SELECT COUNT(*) as bar_count, MIN(date) as earliest_date, MAX(date) as latest_date
            FROM daily_prices
            WHERE company_id = ?
            """,
            (company_id,),
        )
        p_row = cur.fetchone()
        bar_count = p_row["bar_count"] if p_row else 0
        earliest_price_date = p_row["earliest_date"] if p_row else None
        latest_price_date = p_row["latest_date"] if p_row else None

        # Check staleness
        is_stale = False
        if latest_price_date:
            try:
                latest_str = str(latest_price_date)[:10]
                latest_dt = datetime.datetime.strptime(latest_str, "%Y-%m-%d").date()
                today = datetime.datetime.now(datetime.timezone.utc).date()
                if (today - latest_dt).days > STALE_DAYS_THRESHOLD:
                    is_stale = True
            except Exception:
                pass

        if bar_count >= MINIMUM_MARKET_BARS:
            market_data_status = "STALE" if is_stale else "MARKET_DATA_READY"
        elif bar_count > 0:
            market_data_status = "COLLECTING"
        else:
            market_data_status = "NO_DATA"

        # 2. Inspect technical_indicators
        cur.execute(
            """
            SELECT COUNT(*) as ind_count, MAX(date) as latest_ind_date
            FROM technical_indicators
            WHERE company_id = ?
            """,
            (company_id,),
        )
        t_row = cur.fetchone()
        tech_count = t_row["ind_count"] if t_row else 0
        latest_tech_date = t_row["latest_ind_date"] if t_row else None

        # 3. Inspect financials (check quarterly_financial_vintages if exists, else quarterly_results)
        v_cols = _get_table_columns(cur, "quarterly_financial_vintages")
        has_vintages = bool(v_cols)

        quarter_count = 0
        latest_quarter = None
        is_quarantined = False

        if has_vintages:
            id_col = "company_id" if "company_id" in v_cols else ("symbol" if "symbol" in v_cols else None)
            id_val = company_id if id_col == "company_id" else stock["symbol"]

            # Check for explicit quarantine
            if "research_eligibility" in v_cols:
                cur.execute(
                    f"SELECT COUNT(*) FROM quarterly_financial_vintages WHERE {id_col} = ? AND research_eligibility = 'QUARANTINED'",
                    (id_val,),
                )
                if cur.fetchone()[0] > 0:
                    is_quarantined = True
            elif "is_quarantined" in v_cols:
                cur.execute(
                    f"SELECT COUNT(*) FROM quarterly_financial_vintages WHERE {id_col} = ? AND is_quarantined = 1",
                    (id_val,),
                )
                if cur.fetchone()[0] > 0:
                    is_quarantined = True

            # Query verified eligible vintages with valid publication dates
            where_clauses = [f"{id_col} = ?"]
            params = [id_val]

            if "research_eligibility" in v_cols:
                where_clauses.append("research_eligibility = 'VERIFIED_ELIGIBLE'")
            elif "verification_status" in v_cols:
                where_clauses.append("verification_status = 'VERIFIED'")
            elif "is_verified" in v_cols:
                where_clauses.append("is_verified = 1")

            # Must have non-null publication date
            if "published_at" in v_cols:
                if cur.engine == DatabaseEngine.POSTGRESQL:
                    where_clauses.append("published_at IS NOT NULL")
                else:
                    where_clauses.append("published_at IS NOT NULL AND published_at != ''")
            elif "publication_date" in v_cols:
                if cur.engine == DatabaseEngine.POSTGRESQL:
                    where_clauses.append("publication_date IS NOT NULL")
                else:
                    where_clauses.append("publication_date IS NOT NULL AND publication_date != ''")

            q_col = "quarter" if "quarter" in v_cols else ("fiscal_quarter" if "fiscal_quarter" in v_cols else "quarter")
            query = f"SELECT COUNT(*) as q_count, MAX({q_col}) as latest_q FROM quarterly_financial_vintages WHERE {' AND '.join(where_clauses)}"
            cur.execute(query, params)
            v_row = cur.fetchone()
            if v_row and v_row["q_count"] > 0:
                quarter_count = v_row["q_count"]
                latest_quarter = v_row["latest_q"]

            # Query operational records (both verified and authentic unverified)
            cur.execute(
                f"SELECT COUNT(*) as q_count, MAX({q_col}) as latest_q FROM quarterly_financial_vintages WHERE {id_col} = ? AND research_eligibility IN ('VERIFIED_ELIGIBLE', 'UNVERIFIED_OPERATIONAL_ONLY')",
                (id_val,),
            )
            op_row = cur.fetchone()
            operational_quarter_count = op_row["q_count"] if op_row else 0
            latest_operational_quarter = op_row["latest_q"] if op_row else None
        else:
            operational_quarter_count = 0
            latest_operational_quarter = None

        if quarter_count == 0 and not is_quarantined:
            qr_cols = _get_table_columns(cur, "quarterly_results")
            if qr_cols:
                cur.execute(
                    """
                    SELECT COUNT(*) as q_count, MAX(quarter) as latest_q
                    FROM quarterly_results
                    WHERE company_id = ?
                    """,
                    (company_id,),
                )
                q_row = cur.fetchone()
                if q_row:
                    quarter_count = q_row["q_count"]
                    latest_quarter = q_row["latest_q"]

        if is_quarantined:
            financial_status = "QUARANTINED"
        elif quarter_count >= MINIMUM_FINANCIAL_QUARTERS:
            financial_status = "ELIGIBLE"
        elif quarter_count > 0:
            financial_status = "COLD_START_INCOMPLETE"
        else:
            financial_status = "UNVERIFIED_PENDING"

        # 4. Composite Readiness
        technical_ready = bar_count >= MINIMUM_MARKET_BARS and tech_count > 0
        financial_ready = financial_status == "ELIGIBLE"

        if technical_ready and financial_ready:
            composite_status = "FULLY_COVERED"
        elif technical_ready:
            composite_status = "TECHNICAL_ONLY"
        else:
            composite_status = "ONBOARDING"

        return {
            "symbol": stock["symbol"],
            "company_name": stock["company_name"],
            "sector": stock["sector"],
            "lifecycle_status": stock.get("status", "ACTIVE"),
            "is_active": bool(stock.get("is_active", 1)),
            "market_data": {
                "status": market_data_status,
                "bar_count": bar_count,
                "required_bars": MINIMUM_MARKET_BARS,
                "earliest_date": earliest_price_date,
                "latest_date": latest_price_date,
                "is_stale": is_stale,
            },
            "technical_indicators": {
                "record_count": tech_count,
                "latest_date": latest_tech_date,
                "has_coverage": tech_count > 0,
            },
            "financial_data": {
                "status": financial_status,
                "quarter_count": quarter_count,
                "required_quarters": MINIMUM_FINANCIAL_QUARTERS,
                "latest_quarter": latest_quarter,
                "operational_quarter_count": operational_quarter_count,
                "latest_operational_quarter": latest_operational_quarter,
                "operational_status": "OPERATIONAL_ELIGIBLE" if operational_quarter_count >= MINIMUM_FINANCIAL_QUARTERS else ("COLD_START_INCOMPLETE" if operational_quarter_count > 0 else "NO_RECORDS"),
            },
            "readiness": {
                "technical_ready": technical_ready,
                "financial_ready": financial_ready,
                "composite_status": composite_status,
                "signal_eligible": technical_ready,
            },
        }

    finally:
        conn.close()


def get_universe_coverage_summary(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Returns aggregate coverage statistics across the active stock universe.
    Optimized to use batch SQL aggregation instead of sequential per-stock queries.
    """
    conn = _get_connection(db_path)
    try:
        cur = conn.cursor()
        active_stocks = get_active_universe(db_path)
        total_active = len(active_stocks)

        if total_active == 0:
            return {
                "total_active_stocks": 0,
                "market_data_breakdown": {"MARKET_DATA_READY": 0, "COLLECTING": 0, "STALE": 0, "NO_DATA": 0},
                "financial_data_breakdown": {"ELIGIBLE": 0, "COLD_START_INCOMPLETE": 0, "UNVERIFIED_PENDING": 0, "QUARANTINED": 0},
                "composite_readiness_breakdown": {"FULLY_COVERED": 0, "TECHNICAL_ONLY": 0, "ONBOARDING": 0},
                "signal_eligible_count": 0,
            }

        # 1. Batch market data
        cur.execute("SELECT company_id, COUNT(*) as bar_count, MAX(date) as latest_date FROM daily_prices GROUP BY company_id;")
        mkt_map = {r["company_id"]: (r["bar_count"], r["latest_date"]) for r in cur.fetchall()}

        # 2. Batch technical indicators
        cur.execute("SELECT company_id, COUNT(*) as ind_count FROM technical_indicators GROUP BY company_id;")
        tech_map = {r["company_id"]: r["ind_count"] for r in cur.fetchall()}

        # 3. Check vintages table columns
        v_cols = _get_table_columns(cur, "quarterly_financial_vintages")
        fin_map = {}
        quarantine_set = set()

        if v_cols:
            id_col = "company_id" if "company_id" in v_cols else "symbol"
            # Quarantine check
            if "research_eligibility" in v_cols:
                cur.execute(f"SELECT {id_col} FROM quarterly_financial_vintages WHERE research_eligibility = 'QUARANTINED' GROUP BY {id_col};")
                for r in cur.fetchall():
                    quarantine_set.add(r[id_col])

            # Verified eligible count with non-null publication date
            pub_cond = "published_at IS NOT NULL" if "published_at" in v_cols else ("publication_date IS NOT NULL" if "publication_date" in v_cols else "1=1")
            if cur.engine != DatabaseEngine.POSTGRESQL and "published_at" in v_cols:
                pub_cond = "published_at IS NOT NULL AND published_at != ''"
            elif cur.engine != DatabaseEngine.POSTGRESQL and "publication_date" in v_cols:
                pub_cond = "publication_date IS NOT NULL AND publication_date != ''"

            cur.execute(f"""
                SELECT {id_col}, COUNT(*) as q_count 
                FROM quarterly_financial_vintages 
                WHERE research_eligibility = 'VERIFIED_ELIGIBLE' AND {pub_cond}
                GROUP BY {id_col};
            """)
            for r in cur.fetchall():
                fin_map[r[id_col]] = r["q_count"]

        # Aggregate across active stocks
        today = datetime.datetime.now(datetime.timezone.utc).date()
        market_status_counts = {"MARKET_DATA_READY": 0, "COLLECTING": 0, "STALE": 0, "NO_DATA": 0}
        financial_status_counts = {
            "ELIGIBLE": 0,
            "COLD_START_INCOMPLETE": 0,
            "UNVERIFIED_PENDING": 0,
            "QUARANTINED": 0,
        }
        composite_counts = {"FULLY_COVERED": 0, "TECHNICAL_ONLY": 0, "ONBOARDING": 0}

        for s in active_stocks:
            cid = s["id"]
            sym = s["symbol"]
            id_key = cid if (not v_cols or "company_id" in v_cols) else sym

            # Market data status
            m_info = mkt_map.get(cid, (0, None))
            bar_count, latest_date = m_info
            is_stale = False
            if latest_date:
                try:
                    dt = datetime.datetime.strptime(str(latest_date)[:10], "%Y-%m-%d").date()
                    if (today - dt).days > STALE_DAYS_THRESHOLD:
                        is_stale = True
                except Exception:
                    pass
            if bar_count >= MINIMUM_MARKET_BARS:
                m_status = "STALE" if is_stale else "MARKET_DATA_READY"
            elif bar_count > 0:
                m_status = "COLLECTING"
            else:
                m_status = "NO_DATA"
            market_status_counts[m_status] += 1

            # Technical indicators
            t_count = tech_map.get(cid, 0)

            # Financial data status
            is_q = id_key in quarantine_set
            q_count = fin_map.get(id_key, 0)
            if is_q:
                f_status = "QUARANTINED"
            elif q_count >= MINIMUM_FINANCIAL_QUARTERS:
                f_status = "ELIGIBLE"
            elif q_count > 0:
                f_status = "COLD_START_INCOMPLETE"
            else:
                f_status = "UNVERIFIED_PENDING"
            financial_status_counts[f_status] += 1

            # Composite readiness
            tech_ready = bar_count >= MINIMUM_MARKET_BARS and t_count > 0
            fin_ready = f_status == "ELIGIBLE"
            if tech_ready and fin_ready:
                c_status = "FULLY_COVERED"
            elif tech_ready:
                c_status = "TECHNICAL_ONLY"
            else:
                c_status = "ONBOARDING"
            composite_counts[c_status] += 1

        return {
            "total_active_stocks": total_active,
            "market_data_breakdown": market_status_counts,
            "financial_data_breakdown": financial_status_counts,
            "composite_readiness_breakdown": composite_counts,
            "signal_eligible_count": composite_counts["FULLY_COVERED"] + composite_counts["TECHNICAL_ONLY"],
        }
    finally:
        conn.close()

