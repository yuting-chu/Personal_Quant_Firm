import sqlite3
import os
from typing import List, Dict, Any, Optional
import pandas as pd
from datetime import datetime
from modules.time_utils import get_taipei_timestamp, get_taipei_datestr

# 改用絕對路徑：避免從不同工作目錄啟動 streamlit 時，
# 相對路徑 "quant_firm.db" 指向不同資料夾，變成每次都生成新的空資料庫。
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quant_firm.db")


def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS trade_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            symbol TEXT,
            action TEXT,
            pnl REAL,
            strategy_type TEXT,
            reason TEXT,
            audit_status TEXT,
            order_id INTEGER,
            exec_id TEXT,
            price REAL,
            quantity REAL,
            commission REAL
        )
    ''')
    # 自動向後相容升級：為舊版 trade_logs 新增缺失欄位
    c.execute("PRAGMA table_info(trade_logs)")
    existing_cols = [r[1] for r in c.fetchall()]
    new_cols = [
        ("order_id", "INTEGER"),
        ("exec_id", "TEXT"),
        ("price", "REAL"),
        ("quantity", "REAL"),
        ("commission", "REAL")
    ]
    for col_name, col_type in new_cols:
        if col_name not in existing_cols:
            try:
                c.execute(f"ALTER TABLE trade_logs ADD COLUMN {col_name} {col_type}")
            except Exception:
                pass
    c.execute('''
        CREATE TABLE IF NOT EXISTS macro_daily_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            report_type TEXT,
            title TEXT,
            summary TEXT,
            content_markdown TEXT,
            metrics_snapshot TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS sentiment_matrix_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            vix REAL,
            vix3m REAL,
            vix9d REAL,
            vix_ratio_30_90 REAL,
            skew REAL,
            vvix REAL,
            hy_oas REAL,
            hy_oas_5d_diff REAL,
            s_term REAL,
            s_credit REAL,
            s_tail REAL,
            s_implied REAL,
            news_shock_flag INTEGER,
            k_risk REAL,
            regime_label TEXT,
            details_json TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS tws_news_feed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id TEXT UNIQUE,
            timestamp TEXT,
            headline TEXT,
            provider TEXT,
            content_html TEXT
        )
    ''')
    conn.commit()
    conn.close()


def insert_trade_log(
    symbol: str,
    action: str,
    pnl: float,
    strategy_type: str,
    reason: str,
    audit_status: str,
    order_id: Optional[int] = None,
    exec_id: Optional[str] = None,
    price: Optional[float] = None,
    quantity: Optional[float] = None,
    commission: float = 0.0
):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT INTO trade_logs (
            timestamp, symbol, action, pnl, strategy_type, reason, audit_status,
            order_id, exec_id, price, quantity, commission
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        get_taipei_timestamp(), symbol, action, float(pnl), strategy_type, reason, audit_status,
        order_id, exec_id, price, quantity, commission
    ))
    conn.commit()
    conn.close()


def _canonical_symbol(sym: str) -> str:
    """將商品代碼正規化以防止 order_id 重複使用時跨品種誤配 (/M6J 與 /MJY 視為同品種)"""
    clean = str(sym or "").replace("/", "").strip().upper()
    if clean in ("M6J", "MJY"):
        return "MJY"
    return clean


def _symbols_match(sym_a: str, sym_b: str) -> bool:
    """判斷兩筆商品代碼是否屬於同一合約品種"""
    ca = _canonical_symbol(sym_a)
    cb = _canonical_symbol(sym_b)
    return bool(ca and cb and ca == cb)


def record_execution_fill(
    order_id: int,
    exec_id: str,
    symbol: str,
    side: str,
    price: float,
    shares: float,
    commission: float = 0.0,
    realized_pnl: float = 0.0,
    strategy_type: str = "IBKR 實盤成交",
    timestamp: Optional[str] = None
) -> bool:
    """
    原子寫入/更新實體成交明細至 trade_logs:
    1. 若已有相同 exec_id，更新其價格、數量、手續費、損益、狀態與時戳。
    2. 若已有相同 order_id 且「同商品品種」的掛單尚未綁定 exec_id，原地更新該筆委託單為已成交
       （嚴格比對 symbol，徹底杜絕 IB Gateway 重啟後 order_id 重置造成跨品種覆寫污染）。
    3. 若為新成交 (例如停損單/停利單觸發或 order_id 屬於舊品種)，插入全新已成交紀錄。
    防禦過濾與會計準則：
    - realized_pnl 與 commission 若為極端數值 (UNSET_DOUBLE 1.79e+308)，自動校正為 0.0。
    - IBKR CommissionReport.realizedPNL 本身已扣除開倉與平倉雙邊手續費（開倉為 0.0），
      故 pnl 直接紀錄 safe_pnl，絕不重複扣除 safe_comm；commission 獨立存於 commission 欄位。
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    try:
        # 防禦極端數值 (IBKR UNSET_DOUBLE)
        safe_pnl = 0.0 if (realized_pnl is None or abs(realized_pnl) > 1e10) else float(realized_pnl)
        safe_comm = 0.0 if (commission is None or abs(commission) > 1e10) else float(commission)
        # IBKR realizedPNL 已為淨已實現損益 (含雙邊手續費)，切勿再減去 safe_comm 造成雙重扣費
        net_pnl = round(safe_pnl, 2)
        side_clean = "買進" if side.upper() in ["BOT", "BUY"] else "賣出"
        act_desc = f"{side_clean} {shares} {symbol} @ 成交價 ${price:.4f}"
        fill_ts = timestamp or get_taipei_timestamp()

        # 1. 檢查 exec_id 是否已存在
        if exec_id:
            c.execute("SELECT id FROM trade_logs WHERE exec_id = ?", (exec_id,))
            row = c.fetchone()
            if row:
                c.execute('''
                    UPDATE trade_logs
                    SET price = ?, quantity = ?, commission = ?, pnl = ?, audit_status = '已成交',
                        timestamp = COALESCE(?, timestamp)
                    WHERE exec_id = ?
                ''', (price, shares, safe_comm, net_pnl, fill_ts if timestamp else None, exec_id))
                conn.commit()
                return True

        # 2. 檢查是否有相同 order_id 且「同商品品種」的掛單尚未綁定 exec_id
        if order_id and order_id > 0:
            c.execute(
                "SELECT id, symbol FROM trade_logs WHERE order_id = ? AND (exec_id IS NULL OR exec_id = '') ORDER BY id DESC",
                (order_id,)
            )
            pending_rows = c.fetchall()
            matched_row_id = None
            for prow_id, prow_sym in pending_rows:
                if _symbols_match(prow_sym, symbol):
                    matched_row_id = prow_id
                    break
            if matched_row_id is not None:
                c.execute('''
                    UPDATE trade_logs
                    SET timestamp = ?, symbol = ?, action = ?, pnl = ?, audit_status = '已成交',
                        exec_id = ?, price = ?, quantity = ?, commission = ?
                    WHERE id = ?
                ''', (fill_ts, symbol, act_desc, net_pnl, exec_id, price, shares, safe_comm, matched_row_id))
                conn.commit()
                return True

        # 3. 否則插入新成交紀錄
        c.execute('''
            INSERT INTO trade_logs (
                timestamp, symbol, action, pnl, strategy_type, reason,
                audit_status, order_id, exec_id, price, quantity, commission
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            fill_ts, symbol, act_desc, net_pnl, strategy_type,
            f"IBKR 自動撮合成交 (OrderID: {order_id}, ExecID: {exec_id})",
            "已成交", order_id, exec_id, price, shares, safe_comm
        ))
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def update_fill_commission_pnl(exec_id: str, commission: float, realized_pnl: float) -> bool:
    """
    收到 IBKR commissionReport 時原子更新對應成交的 commission 與 net pnl。
    防禦過濾極端數值 (UNSET_DOUBLE 1.79e+308)。
    註：IBKR realizedPNL 本身已扣雙邊手續費，直接寫入 safe_pnl 不重複扣費。
    """
    if not exec_id:
        return False
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    try:
        safe_pnl = 0.0 if (realized_pnl is None or abs(realized_pnl) > 1e10) else float(realized_pnl)
        safe_comm = 0.0 if (commission is None or abs(commission) > 1e10) else float(commission)
        net_pnl = round(safe_pnl, 2)
        c.execute('''
            UPDATE trade_logs
            SET commission = ?, pnl = ?, audit_status = '已成交'
            WHERE exec_id = ?
        ''', (safe_comm, net_pnl, exec_id))
        conn.commit()
        return c.rowcount > 0
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def insert_batch_trade_logs(trades: list) -> int:
    """
    批次寫入多筆調倉與交易紀錄至 SQLite。
    trades 每個元素需為 dict: {'symbol', 'action', 'pnl', 'strategy_type', 'reason', 'audit_status'}
    """
    if not trades:
        return 0
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now_str = get_taipei_timestamp()
    records = [
        (
            now_str,
            t.get('symbol', ''),
            t.get('action', ''),
            float(t.get('pnl', 0.0)),
            t.get('strategy_type', '宏觀動態調倉'),
            t.get('reason', ''),
            t.get('audit_status', '待審計')
        )
        for t in trades
    ]
    c.executemany('''
        INSERT INTO trade_logs (timestamp, symbol, action, pnl, strategy_type, reason, audit_status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', records)
    inserted_count = c.rowcount
    conn.commit()
    conn.close()
    return inserted_count


def get_trade_logs():
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query("SELECT * FROM trade_logs ORDER BY timestamp DESC", conn)
    conn.close()
    return df


def update_all_pending_trades_status(new_status: str = "已核准 (IC Verified)") -> int:
    """
    一鍵核准所有待審計狀態的交易訂單。
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE trade_logs SET audit_status = ? WHERE audit_status LIKE '%待審計%'", (new_status,))
    updated_count = c.rowcount
    conn.commit()
    conn.close()
    return updated_count


def get_today_realized_pnl() -> float:
    """今日（台北時區日期）所有已成交交易紀錄的淨已實現損益（含手續費摩擦）加總，用於單日回撤熔斷計算。"""
    conn = sqlite3.connect(DB_PATH)
    today_str = get_taipei_datestr()
    df = pd.read_sql_query(
        "SELECT pnl FROM trade_logs WHERE timestamp LIKE ? AND audit_status LIKE '%成交%'",
        conn, params=(f"{today_str}%",)
    )
    conn.close()
    return float(df['pnl'].sum()) if not df.empty else 0.0


def get_cumulative_realized_pnl() -> float:
    """全部歷史已成交交易紀錄的淨已實現損益加總。"""
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query("SELECT pnl FROM trade_logs WHERE audit_status LIKE '%成交%'", conn)
    conn.close()
    return float(df['pnl'].sum()) if not df.empty else 0.0


def save_macro_report(report_type: str, title: str, summary: str, content_markdown: str, metrics_snapshot: str = "") -> int:
    """
    保存每日宏觀研報（晨報/夕報/即時投研）至 SQLite 歷史資料庫。
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now_str = get_taipei_timestamp()
    c.execute('''
        INSERT INTO macro_daily_reports (timestamp, report_type, title, summary, content_markdown, metrics_snapshot)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (now_str, report_type, title, summary, content_markdown, metrics_snapshot))
    report_id = c.lastrowid
    conn.commit()
    conn.close()
    return report_id


def get_macro_reports(limit: int = 30) -> pd.DataFrame:
    """
    讀取歷史宏觀研報列表，按時間降冪排序。
    """
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT id, timestamp, report_type, title, summary, content_markdown, metrics_snapshot FROM macro_daily_reports ORDER BY timestamp DESC LIMIT ?",
        conn, params=(limit,)
    )
    conn.close()
    return df


def get_macro_report_by_id(report_id: int):
    """
    依 ID 取得單筆宏觀研報詳情。
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id, timestamp, report_type, title, summary, content_markdown, metrics_snapshot FROM macro_daily_reports WHERE id = ?", (report_id,))
    row = c.fetchone()
    conn.close()
    if row:
        return {
            "id": row[0],
            "timestamp": row[1],
            "report_type": row[2],
            "title": row[3],
            "summary": row[4],
            "content_markdown": row[5],
            "metrics_snapshot": row[6]
        }
    return None


def save_sentiment_matrix_log(entry: dict) -> int:
    """
    保存市場隱含情緒矩陣與動態風控乘數計算紀錄至 SQLite。
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now_str = get_taipei_timestamp()
    c.execute('''
        INSERT INTO sentiment_matrix_logs (
            timestamp, vix, vix3m, vix9d, vix_ratio_30_90,
            skew, vvix, hy_oas, hy_oas_5d_diff,
            s_term, s_credit, s_tail, s_implied,
            news_shock_flag, k_risk, regime_label, details_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        now_str,
        float(entry.get('vix', 0.0)),
        float(entry.get('vix3m', 0.0)),
        float(entry.get('vix9d', 0.0)),
        float(entry.get('vix_ratio_30_90', 1.0)),
        float(entry.get('skew', 0.0)),
        float(entry.get('vvix', 0.0)),
        float(entry.get('hy_oas', 0.0)),
        float(entry.get('hy_oas_5d_diff', 0.0)),
        float(entry.get('s_term', 0.0)),
        float(entry.get('s_credit', 0.0)),
        float(entry.get('s_tail', 0.0)),
        float(entry.get('s_implied', 0.0)),
        1 if entry.get('news_shock_flag') else 0,
        float(entry.get('k_risk', 1.0)),
        str(entry.get('regime_label', '中性')),
        str(entry.get('details_json', '{}'))
    ))
    row_id = c.lastrowid
    conn.commit()
    conn.close()
    return row_id


def get_recent_sentiment_matrix_logs(limit: int = 15) -> pd.DataFrame:
    """
    讀取最新市場隱含情緒紀錄。
    """
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT * FROM sentiment_matrix_logs ORDER BY timestamp DESC LIMIT ?",
        conn, params=(limit,)
    )
    conn.close()
    return df


def save_tws_news_item(article_id: str, timestamp: str, headline: str, provider: str, content_html: str = "") -> bool:
    """
    保存 TWS 原生新聞 (Tick 292 / Historical) 至 SQLite 庫。
    使用 INSERT OR IGNORE 確保 article_id 不重複。
    """
    if not article_id or not headline:
        return False
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            INSERT OR IGNORE INTO tws_news_feed (article_id, timestamp, headline, provider, content_html)
            VALUES (?, ?, ?, ?, ?)
        ''', (article_id, timestamp, headline, provider, content_html))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False


def get_recent_tws_news(limit: int = 10) -> List[Dict[str, Any]]:
    """
    讀取資料庫快取的最新 TWS 機構新聞清單。
    """
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            SELECT article_id, timestamp, headline, provider, content_html
            FROM tws_news_feed
            ORDER BY timestamp DESC
            LIMIT ?
        ''', (limit,))
        rows = c.fetchall()
        conn.close()
        return [
            {
                "article_id": r[0],
                "date": r[1],
                "timestamp": r[1],
                "title": r[2],
                "headline": r[2],
                "provider": r[3],
                "content_html": r[4] or "",
                "source": f"TWS API ({r[3]})",
                "link": "#"
            }
            for r in rows
        ]
    except Exception:
        return []


init_db()
