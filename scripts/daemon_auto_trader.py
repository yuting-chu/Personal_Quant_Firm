#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | 全自動背景監控交易守護進程 (Autonomous Trading Daemon)
========================================================================
職責：
1. 24 小時無人值守常駐背景，以狀態機定時輪詢監控 TWS 模擬交易帳戶 (Port 7497)。
2. 多層級風控中樞 (Risk Governor)：
   - 全域硬熔斷線：當日累計虧損達到 -1.5% ($15,000 USD) 立即撤單鎖死。
   - 標的冷卻期 (Cooldown)：同標的下單後至少間隔 30 分鐘，杜絕洗盤過度交易。
   - 最大持倉限制：單一標的最大 1 口 / 10,000 單位。
3. 整合宏觀情緒核心 (modules/sentiment_engine.py)：
   - 每 30 分鐘自動更新情緒指數，遇到黑天鵝或極度悲觀自動調降倉位 (Risk Multiplier)。
4. 整合產業與標的價格定價引擎 (modules/industry_engine.py)：
   - 每日自動更新板塊行情與超買過熱懲罰指標。
5. 狀態即時發布：寫入 daemon_status.json 供前端 Streamlit 看板即時讀取與一鍵啟停。
"""

import sys
import os
import time
import json
import signal
import argparse
import logging
from logging.handlers import RotatingFileHandler
import math
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

TZ_TAIPEI = ZoneInfo("Asia/Taipei")
TZ_NEW_YORK = ZoneInfo("America/New_York")

# 確保路徑正確定向至專案根目錄
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# 注入環境變數 (確保 GEMINI_API_KEY 與外電/郵件憑證生效)
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

if sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from modules.time_utils import get_taipei_timestamp, get_taipei_datestr
from modules.database import insert_trade_log, get_today_realized_pnl
from modules.ibkr_engine import get_ibkr_engine
from ib_insync import MarketOrder
from modules.sentiment_engine import get_market_sentiment
from modules.industry_engine import update_and_generate_industry_report

# 設定滾動日誌記錄 (單檔上限 20MB，保留 5 份備份，過濾常態 Warning 2190)
LOG_FILE = os.path.join(PROJECT_ROOT, "daemon_trader.log")


class RoutineWarningFilter(logging.Filter):
    """過濾常見常態性 ContFuture 提示 (如 Warning 2190)"""
    def filter(self, record):
        msg = record.getMessage()
        if "Warning 2190" in msg or "simulated environment" in msg.lower():
            return False
        return True


class SafeRotatingFileHandler(RotatingFileHandler):
    """
    Windows 防禦型滾動日誌處理器：
    1. 優先嘗試標準 os.rename 輪替。
    2. 若遭遇 Windows WinError 32 (多進程鎖定無法 rename)，採用 copytruncate 機制：
       將尾部日誌複製備份並原子截斷 (truncate)，保證日誌檔大小絕不無限制膨脹。
    """
    def doRollover(self):
        try:
            super().doRollover()
        except (PermissionError, OSError):
            try:
                if self.stream:
                    self.stream.close()
                    self.stream = None
                dfn = self.rotation_filename(self.baseFilename + ".1")
                if os.path.exists(self.baseFilename):
                    import shutil
                    shutil.copyfile(self.baseFilename, dfn)
                    with open(self.baseFilename, "w", encoding=self.encoding or "utf-8") as f:
                        f.truncate(0)
                if not self.delay:
                    self.stream = self._open()
            except Exception:
                pass


logger = logging.getLogger("AutoTraderDaemon")
_logging_setup_done = False


def setup_daemon_logging():
    """僅在守護進程本體啟動時掛載滾動日誌處理器，避免外部模組 import 時鎖定日誌檔案"""
    global _logging_setup_done
    if _logging_setup_done:
        return

    rotating_handler = SafeRotatingFileHandler(
        LOG_FILE,
        maxBytes=20 * 1024 * 1024,  # 20 MB
        backupCount=5,
        encoding="utf-8"
    )
    rotating_handler.addFilter(RoutineWarningFilter())

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.addFilter(RoutineWarningFilter())

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[rotating_handler, stream_handler]
    )
    _logging_setup_done = True

STATUS_FILE = os.path.join(PROJECT_ROOT, "daemon_status.json")

# 風控與動態刷新關鍵常數
MAX_DAILY_LOSS_PCT = 0.015       # -1.5% 單日最大虧損熔斷線
COOLDOWN_SECONDS = 2700          # 45 分鐘同標的下單冷卻期 (自 20 分鐘延長，壓制短線過度交易磨損)
DAILY_MAX_TRADES_PER_SYMBOL = 4  # 單一標的單日最大開倉次數 (嚴格節流杜絕震盪市頻繁開倉)
STALE_TIMEOUT_SECONDS = 1200     # 20 分鐘陳舊訂單超時閾值
MES_DRIFT_THRESHOLD = 12.0       # /MES 價格偏離 12 點
MNQ_DRIFT_THRESHOLD = 35.0       # /MNQ 價格偏離 35 點
MGC_DRIFT_THRESHOLD = 6.0        # /MGC 價格偏離 6.0 點 ($6.0 / oz)
MCL_DRIFT_THRESHOLD = 0.50       # /MCL 價格偏離 0.50 點 ($0.50 / 桶)
TLT_DRIFT_THRESHOLD = 0.60       # TLT 價格偏離 0.60 點
M2K_DRIFT_THRESHOLD = 5.0        # /M2K 價格偏離 5.0 點
MBT_DRIFT_THRESHOLD = 400.0      # /MBT 價格偏離 400 點
M6E_DRIFT_THRESHOLD = 0.0020     # /M6E 微型歐元期貨價格偏離 20 pips (0.0020)
M6J_DRIFT_THRESHOLD = 0.000040   # /M6J 微型日圓期貨價格偏離 40 ticks (0.000040)
FX_DRIFT_THRESHOLD = 0.20        # 現鈔 USD/JPY 價格偏離 20 pips (0.20 日圓)
EUR_DRIFT_THRESHOLD = 0.0020     # 現鈔 EUR/USD 價格偏離 20 pips (0.0020)
ADX_MIN_THRESHOLD = 20.0         # 15M ADX 趨勢體制濾網 (低於 20 判定為中性震盪，禁止動量突破)
CLIENT_ID = 401                  # 專用 Daemon Client ID

# 9 大多元資產計量參數與合約配置中樞 (ATR 動態乘數與資產屬性)
# 整合三大計量模型：1. 波動度平價動態定規模 (Risk Parity) | 2. 組合總 Beta 約束 | 3. 超強單邊雙模突破 (Dual-Mode Entry)
TARGET_DOLLAR_RISK = 200.0          # 基準單筆交易美元風險預算 ($200 USD，約佔總 NAV 0.02%)
MAX_TOTAL_INDEX_CONTRACTS = 4       # 美股三大指數期貨 (/MES, /MNQ, /M2K) 同向合併總合約數上限

ASSET_CONFIG = {
    "/MES": {
        "yf": "ES=F", "dec": 2, "sec": "FUT", "qty": 1, "is_index": True,
        "enabled_for_new_entries": False,
        "k1": 0.6, "k2": 1.5, "k3": 2.5, "min_sl": 8.0, "default_price": 7530.0,
        "name": "微型標普", "tick": 0.25, "multiplier": 5.0,
        "q_min": 1, "q_max": 3, "lot_step": 1,
        "allowed_sessions": ["US_RTH"],
        "session_quotas": {"US_RTH": 3}
    },
    "/MNQ": {
        "yf": "NQ=F", "dec": 2, "sec": "FUT", "qty": 1, "is_index": True,
        "enabled_for_new_entries": False,
        "k1": 0.5, "k2": 1.8, "k3": 2.8, "min_sl": 25.0, "default_price": 27680.0,
        "name": "微型那指", "tick": 0.25, "multiplier": 2.0,
        "q_min": 1, "q_max": 2, "lot_step": 1,
        "allowed_sessions": ["US_RTH"],
        "session_quotas": {"US_RTH": 3}
    },
    "/M6J": {
        "yf": "6J=F", "dec": 6, "sec": "FUT", "qty": 1, "is_index": False,
        "enabled_for_new_entries": False,
        "k1": 0.6, "k2": 1.8, "k3": 2.5, "min_sl": 0.000030, "default_price": 0.006275,
        "name": "微型日圓期貨", "tick": 0.000001, "multiplier": 1250000.0,
        "q_min": 1, "q_max": 5, "lot_step": 1,
        "allowed_sessions": ["LONDON", "US_RTH"],
        "session_quotas": {"LONDON": 2, "US_RTH": 3}
    },
    "/MGC": {
        "yf": "GC=F", "dec": 2, "sec": "FUT", "qty": 1, "is_index": False,
        "enabled_for_new_entries": True,
        "k1": 0.6, "k2": 2.0, "k3": 3.0, "min_sl": 4.0, "default_price": 3870.0,
        "name": "微型黃金", "tick": 0.10, "multiplier": 10.0,
        "q_min": 1, "q_max": 3, "lot_step": 1,
        "allowed_sessions": ["US_RTH"],
        "session_quotas": {"US_RTH": 3}
    },
    "/M6E": {
        "yf": "6E=F", "dec": 4, "sec": "FUT", "qty": 1, "is_index": False,
        "enabled_for_new_entries": False,
        "k1": 0.6, "k2": 2.0, "k3": 3.0, "min_sl": 0.0015, "default_price": 1.0950,
        "name": "微型歐元期貨", "tick": 0.0001, "multiplier": 12500.0,
        "q_min": 1, "q_max": 5, "lot_step": 1,
        "allowed_sessions": ["LONDON", "US_RTH"],
        "session_quotas": {"LONDON": 2, "US_RTH": 3}
    },
    "/MCL": {
        "yf": "CL=F", "dec": 2, "sec": "FUT", "qty": 1, "is_index": False,
        "enabled_for_new_entries": True,
        "k1": 0.6, "k2": 2.2, "k3": 3.3, "min_sl": 0.40, "default_price": 88.0,
        "name": "微型原油", "tick": 0.01, "multiplier": 100.0,
        "q_min": 1, "q_max": 4, "lot_step": 1,
        "allowed_sessions": ["US_RTH"],
        "session_quotas": {"US_RTH": 3}
    },
    "TLT": {
        "yf": "TLT", "dec": 2, "sec": "STK", "qty": 50, "is_index": False,
        "enabled_for_new_entries": True,
        "k1": 0.6, "k2": 2.0, "k3": 3.0, "min_sl": 0.40, "default_price": 79.5,
        "name": "長天期美債", "tick": 0.01, "multiplier": 1.0,
        "q_min": 100, "q_max": 300, "lot_step": 50,
        "allowed_sessions": ["US_RTH"],
        "session_quotas": {"US_RTH": 2}
    },
    "/M2K": {
        "yf": "RTY=F", "dec": 2, "sec": "FUT", "qty": 1, "is_index": True,
        "enabled_for_new_entries": True,
        "k1": 0.6, "k2": 2.4, "k3": 3.6, "min_sl": 6.0, "default_price": 2790.0,
        "name": "微型羅素", "tick": 0.10, "multiplier": 5.0,
        "q_min": 1, "q_max": 5, "lot_step": 1,
        "allowed_sessions": ["US_RTH"],
        "session_quotas": {"US_RTH": 3}
    },
    "/MBT": {
        "yf": "BTC-USD", "dec": 1, "sec": "FUT", "qty": 1, "is_index": False,
        "enabled_for_new_entries": False,
        "k1": 0.6, "k2": 1.8, "k3": 2.8, "min_sl": 300.0, "default_price": 65000.0,
        "name": "微型比特幣", "tick": 5.0, "multiplier": 0.1,
        "q_min": 1, "q_max": 4, "lot_step": 1,
        "allowed_sessions": ["ASIA", "LONDON", "US_RTH"],
        "session_quotas": {"ASIA": 1, "LONDON": 2, "US_RTH": 3}
    }
}

# 全域狀態
running = True
last_order_times = {}            # {symbol: timestamp}
last_close_times = {}            # {symbol: datetime} 獨立記錄部位歸零/平倉時戳，防報復性秒重進 (不受陳舊單撤單重置影響)
prev_tracked_positions = {}      # {symbol: float} 上一次輪詢快照之各標的淨部位，用於偵測 !=0 -> 0 平倉轉移
order_submission_times = {}      # {orderId: timestamp}
stale_cancel_attempts = {}       # {orderId: int} 記錄每筆陳舊單撤單重試次數，防 Error 10147 無限迴圈
MAX_STALE_CANCEL_ATTEMPTS = 2    # 單一委託最大撤單嘗試次數，超過即停止重試
daily_trades_counter = {}        # {symbol: count} 記錄當日各標的開倉次數
session_trades_counter = {}      # {symbol: count} 記錄當前時段各標的開倉次數
current_trading_date = ""        # 交易日記錄 (YYYY-MM-DD)
current_session_id = ""          # 交易時段 ID (YYYY-MM-DD_SESSION)
current_session_name = ""        # 交易時段中文名稱
trailing_stop_triggered = set()  # 已觸發保本止損之 Order ID 集合
orphan_stop_last_attempt = {}    # {symbol: datetime} 裸倉自動補掛停損單冷卻紀錄 (防重複掛單)
last_netting_times = {}          # {symbol: datetime} 淨部位市價沖銷防連發冷卻 (120 秒)
ORPHAN_STOP_COOLDOWN_SECONDS = 600
NETTING_COOLDOWN_SECONDS = 120
SENTIMENT_ACTIVE_INTERVAL_SECONDS = 3600  # 活躍盤面每 60 分鐘更新一次情緒 (節省 Gemini 免費額度，杜絕 429)
circuit_breaker_active = False
recent_logs: List[str] = []


def compute_dynamic_breakeven_params(atr_val: float, cfg: Dict[str, Any]) -> tuple[float, float]:
    """
    依即時 15M ATR 動態計算保本止損觸發門檻 (trigger_dist) 與保本鎖利緩衝 (be_buffer)，
    取代過窄之靜態硬編碼 (如 /MGC 舊值 +$10 < 1 ATR 造成 67% 勝率卻只賺 $5~$10 的負偏態陷阱)。
    規則：
    - 觸發門檻 = max(1.5 * ATR, 0.85 * min_sl)
    - 保本緩衝 = max(0.25 * ATR, 2 * minTick)，並限制不超過觸發門檻之 45%
    """
    min_sl = float(cfg.get("min_sl", 1.0))
    k2 = max(float(cfg.get("k2", 1.8)), 1.0)
    tick = float(cfg.get("tick", 0.01))
    dec = int(cfg.get("dec", 2))
    eff_atr = float(atr_val) if (atr_val is not None and float(atr_val) > 0) else (min_sl / k2)

    trigger_dist = round(max(1.5 * eff_atr, 0.85 * min_sl), dec)
    raw_buffer = min(max(0.25 * eff_atr, 2.0 * tick), trigger_dist * 0.45)
    be_buffer = round_price_to_tick(raw_buffer, tick, dec)
    if be_buffer <= 0 and tick > 0:
        be_buffer = tick
    return trigger_dist, be_buffer


def compute_orphan_protective_stop(
    is_long: bool,
    entry_price: float,
    curr_mkt: Optional[float],
    atr_val: float,
    cfg: Dict[str, Any]
) -> float:
    """
    為無任何有效停損單的裸露部位計算保護性 GTC 停損價 (Orphan Position Guard)：
    - 多單：以 min(進場均價, 現價) 往下扣 max(k2 * ATR, min_sl)，確保嚴格位於現價下方不誤觸發。
    - 空單：以 max(進場均價, 現價) 往上加 max(k2 * ATR, min_sl)，確保嚴格位於現價上方不誤觸發。
    """
    min_sl = float(cfg.get("min_sl", 1.0))
    k2 = float(cfg.get("k2", 1.8))
    tick = float(cfg.get("tick", 0.01))
    dec = int(cfg.get("dec", 2))
    eff_atr = float(atr_val) if (atr_val is not None and float(atr_val) > 0) else (min_sl / max(k2, 1.0))
    sl_dist = max(k2 * eff_atr, min_sl)

    valid_mkt = float(curr_mkt) if (curr_mkt is not None and float(curr_mkt) > 0) else float(entry_price)
    if is_long:
        anchor = min(float(entry_price), valid_mkt)
        raw_stop = anchor - sl_dist
    else:
        anchor = max(float(entry_price), valid_mkt)
        raw_stop = anchor + sl_dist
    return round_price_to_tick(raw_stop, tick, dec)


def _to_new_york_time(dt: Optional[datetime] = None) -> datetime:
    """
    將台北本地時間 (naive 預設視為 Asia/Taipei) 或時區感知時間統一轉換為 America/New_York，
    自動適應美東冬令 (EST, UTC-5) 與夏令日光節約 (EDT, UTC-4) 切換，徹底消除寫死台北小時的偏移問題。
    """
    if dt is None:
        base = datetime.now(TZ_TAIPEI)
    elif dt.tzinfo is None:
        base = dt.replace(tzinfo=TZ_TAIPEI)
    else:
        base = dt
    return base.astimezone(TZ_NEW_YORK)


def is_us_equity_cash_rth(dt: Optional[datetime] = None) -> bool:
    """
    判斷是否處於美股現貨正規交易時段 (America/New_York 週一至週五 09:30 ~ 16:00)：
    - 冬令 (EST): 台北時間 22:30 ~ 05:00
    - 夏令 (EDT): 台北時間 21:30 ~ 04:00
    用於過濾美股指數期貨 (/M2K 等) 與美股 ETF (TLT) 之新開倉，避免冬令 21:30~22:30 低流動性盤前假訊號。
    """
    ny = _to_new_york_time(dt)
    if ny.weekday() > 4:
        return False
    ny_min = ny.hour * 60 + ny.minute
    return (9 * 60 + 30) <= ny_min < (16 * 60)


def is_eia_inventory_window(dt: Optional[datetime] = None) -> bool:
    """
    每週三 EIA 美國原油庫存數據發布防護窗 (America/New_York 週三 10:15 ~ 11:15)：
    - 涵蓋 10:30 AM ET 數據公布前 15 分鐘至公布後 45 分鐘。
    - 冬令自動對應台北時間週三 23:15 ~ 週四 00:15；夏令自動對應台北時間週三 22:15 ~ 23:15。
    僅阻斷 /MCL 新開倉以規避數據瞬間雙向掃損（既有持倉停損與沖銷不受影響）。
    """
    ny = _to_new_york_time(dt)
    if ny.weekday() != 2:
        return False
    ny_min = ny.hour * 60 + ny.minute
    return (10 * 60 + 15) <= ny_min < (11 * 60 + 15)


def is_equity_close_cutoff(dt: Optional[datetime] = None) -> bool:
    """
    美股現股/ETF (如 TLT) 收盤前 60 分鐘禁開新倉保護窗 (America/New_York 週一至週五 15:00 ~ 16:00)：
    - 冬令自動對應台北時間 04:00 ~ 05:00；夏令自動對應台北時間 03:00 ~ 04:00。
    防止收盤前最後 1 小時才開現股倉而直接暴露於無停損隔夜跳空風險。
    """
    ny = _to_new_york_time(dt)
    return ny.weekday() <= 4 and ny.hour == 15


def is_symbol_enabled_for_new_entries(symbol: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    """
    檢查標的是否允許開啟新倉：
    - 暫停開倉之標的仍完整保留於 ASSET_CONFIG，確保在倉部位繼續享有裸倉停損守護、
      動態 ATR 保本追蹤止損、淨部位反向沖銷與空倉殘留 GTC 停損清掃。
    """
    target_cfg = cfg if cfg is not None else ASSET_CONFIG.get(symbol, {})
    return bool(target_cfg.get("enabled_for_new_entries", True))


def is_weekend_entry_cutoff(dt: Optional[datetime] = None) -> bool:
    """
    週末跳空風險防護窗 (America/New_York 週五 14:00 起至台北週六 05:00 WEEKEND_CLOSED 接管止)：
    - 冬令 (EST): 美東週五 14:00 ~ 16:00 (台北週六 03:00 ~ 05:00)
    - 夏令 (EDT): 美東週五 14:00 ~ 17:00 (台北週六 02:00 ~ 05:00，涵蓋 CME 週五收盤前最後 3 小時)
    禁止所有標的於週末休市前夕開啟新倉，杜絕週末跳空受損。
    """
    ny = _to_new_york_time(dt)
    end_ny_hour = 17 if (ny.dst() and ny.dst().total_seconds() > 0) else 16
    return ny.weekday() == 4 and (14 <= ny.hour < end_ny_hour)


def _canonical_asset_key(raw_sym: str) -> Optional[str]:
    """將資料庫或 IBKR 回傳之商品代碼對映回 ASSET_CONFIG 標準鍵值"""
    clean = str(raw_sym or "").replace("/", "").strip().upper()
    if not clean:
        return None
    if clean in ("MJY", "M6J", "6J"):
        return "/M6J"
    if f"/{clean}" in ASSET_CONFIG:
        return f"/{clean}"
    if clean in ASSET_CONFIG:
        return clean
    return None


def update_post_close_cooldowns(
    prev_positions: Dict[str, float],
    curr_positions: Dict[str, float],
    last_close_map: Dict[str, datetime],
    now: datetime
) -> List[str]:
    """
    平倉後冷卻鎖偵測器 (v1.26.0 P0)：
    比對上一輪詢與本輪詢的標的淨部位，若任何標的由非零倉位轉為歸零 (abs(prev) > 0 -> abs(curr) == 0)，
    立即寫入獨立的 last_close_map[sym] = now，強制鎖定 45 分鐘不重開新倉，根治停損/停利後 10~51 秒報復性反覆重進。
    """
    newly_closed: List[str] = []
    for sym, prev_qty in prev_positions.items():
        prev_f = float(prev_qty or 0.0)
        curr_f = float(curr_positions.get(sym, 0.0) or 0.0)
        if abs(prev_f) > 1e-9 and abs(curr_f) <= 1e-9:
            last_close_map[sym] = now
            newly_closed.append(sym)
    return newly_closed


def is_in_entry_cooldown(
    sym: str,
    now: datetime,
    last_order_map: Dict[str, datetime],
    last_close_map: Dict[str, datetime],
    cooldown_sec: int = COOLDOWN_SECONDS
) -> tuple[bool, str, float]:
    """
    雙重冷卻守衛：同時檢核「平倉後冷卻鎖 (post_close)」與「開倉下單冷卻 (post_order)」。
    即使陳舊未成交單撤單重置了 last_order_map[sym] = datetime.min，獨立的 last_close_map 仍維持強制鎖定。
    Returns:
        (in_cooldown, reason, remaining_seconds)
    """
    elapsed_close = (now - last_close_map.get(sym, datetime.min)).total_seconds()
    if 0 <= elapsed_close <= cooldown_sec:
        return True, "post_close", max(0.0, float(cooldown_sec) - elapsed_close)

    elapsed_order = (now - last_order_map.get(sym, datetime.min)).total_seconds()
    if 0 <= elapsed_order <= cooldown_sec:
        return True, "post_order", max(0.0, float(cooldown_sec) - elapsed_order)

    return False, "", 0.0


def seed_recent_close_times_from_db(
    now: Optional[datetime] = None,
    cooldown_sec: int = COOLDOWN_SECONDS,
    db_path: Optional[str] = None
) -> Dict[str, datetime]:
    """
    啟動時自 SQLite trade_logs 唯讀回補最近 cooldown_sec 內的平倉成交 (ABS(pnl) > 0)，
    防止進程重啟後遺失平倉冷卻鎖而立刻報復性開倉。
    """
    ref_now = now or datetime.now()
    target_db = db_path or os.path.join(PROJECT_ROOT, "modules", "quant_firm.db")
    seeded: Dict[str, datetime] = {}
    if not os.path.exists(target_db):
        return seeded
    try:
        import sqlite3
        conn = sqlite3.connect(target_db)
        cur = conn.cursor()
        cur.execute(
            """
            SELECT symbol, timestamp
            FROM trade_logs
            WHERE pnl IS NOT NULL AND ABS(pnl) > 1e-9
            ORDER BY id DESC
            LIMIT 50
            """
        )
        rows = cur.fetchall()
        conn.close()
        for raw_sym, raw_ts in rows:
            canon = _canonical_asset_key(raw_sym)
            if not canon or not raw_ts:
                continue
            try:
                ts_dt = datetime.strptime(str(raw_ts)[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            elapsed = (ref_now - ts_dt).total_seconds()
            if 0 <= elapsed < cooldown_sec:
                prev_ts = seeded.get(canon, datetime.min)
                if ts_dt > prev_ts:
                    seeded[canon] = ts_dt
    except Exception as e:
        logger.warning(f"啟動回補近期平倉冷卻紀錄失敗: {e}")
    return seeded


def is_contract_expiring_today_or_past(contract: Any, ref_dt: Optional[datetime] = None) -> bool:
    """
    偵測期貨合約是否於今日到期或已過期 (lastTradeDateOrContractMonth <= YYYYMMDD)。
    到期日舊月合約禁止由自動程式跨月補掛 GTC 停損或自動沖銷，防止換月日誤對次月合約反覆下單。
    """
    sec_type = str(getattr(contract, "secType", "") or "").upper()
    if sec_type != "FUT":
        return False
    raw_exp = str(getattr(contract, "lastTradeDateOrContractMonth", "") or "").strip()
    digits = "".join(ch for ch in raw_exp if ch.isdigit())
    if len(digits) < 8:
        return False
    today_str = (ref_dt or datetime.now()).strftime("%Y%m%d")
    return digits[:8] <= today_str


def is_matching_stop_for_position(trade: Any, pos_contract: Any, close_action: str) -> bool:
    """
    嚴格以平倉方向 + 精確合約 conId 核對停損單是否真的保護該筆持倉：
    若雙方均具正整數 conId，則 conId 必須完全一致（避免次月合約 MCLG7 的單子被誤判為保護舊月 MCLF7）。
    """
    if str(getattr(trade.order, "action", "") or "").upper() != close_action.upper():
        return False
    pos_cid = int(getattr(pos_contract, "conId", 0) or 0)
    ord_cid = int(getattr(trade.contract, "conId", 0) or 0)
    if pos_cid > 0 and ord_cid > 0:
        return pos_cid == ord_cid
    return True


def prepare_position_contract_for_order(engine: Any, pos_contract: Any, cfg: Dict[str, Any]) -> Any:
    """
    將 IBKR positions() 回傳的持倉合約補齊下單所需之交易所欄位，確保嚴格綁定原 conId 與到期月，
    絕不呼叫 make_contract(sym) 誤切換至次月新合約。
    """
    import copy
    c = copy.copy(pos_contract)
    sec_type = str(getattr(c, "secType", cfg.get("sec", "FUT")) or "").upper()
    if not getattr(c, "exchange", ""):
        if sec_type == "STK":
            c.exchange = "SMART"
        elif getattr(c, "primaryExchange", ""):
            c.exchange = c.primaryExchange
        else:
            try:
                qualified = engine.ib.qualifyContracts(c)
                if qualified:
                    c = qualified[0]
            except Exception:
                pass
    return c


def evaluate_technical_direction(asset_regime: str) -> Optional[str]:
    """
    純技術面體制方向判定：僅在明確突破 50EMA ± 遲滯帶 (BULL / BEAR) 時輸出方向；
    NEUTRAL 震盪體制一律回傳 None，嚴禁以宏觀情緒得分強行在無趨勢盤開單。
    """
    if asset_regime == "BULL":
        return "BUY"
    if asset_regime == "BEAR":
        return "SELL"
    return None


def can_modify_stop_order(trade: Any, current_client_id: int) -> bool:
    """
    判斷本進程是否有權限修改/撤銷該筆停損單，防止跨 ClientId 改單觸發 IBKR Error 103 無限重試。
    僅允許同 clientId 或 Master clientId == 0 操作。
    """
    order_cid = getattr(trade.order, "clientId", None)
    if current_client_id == 0 or order_cid is None:
        return True
    return int(order_cid) == int(current_client_id)


def is_flat_orphan_standalone_stop(trade: Any, open_pos_symbols: set, current_client_id: int) -> bool:
    """
    判斷委託是否屬於「部位已平倉歸零、卻殘留於交易所的獨立 GTC 停損單」：
    - 必須為獨立單 (parentId == 0)，絕不誤撤仍在排隊之括號母單所附屬的子停損單；
    - 必須為 STP / TRAIL 且狀態為 Submitted / PreSubmitted；
    - 該標的當前已無任何持倉 (不在 open_pos_symbols 中)；
    - 本進程具備撤單權限 (同 clientId 或 master 0)。
    """
    if getattr(trade.order, "parentId", 0) != 0:
        return False
    if getattr(trade.order, "orderType", "") not in ("STP", "TRAIL"):
        return False
    if getattr(trade.orderStatus, "status", "") not in ("Submitted", "PreSubmitted"):
        return False
    if not can_modify_stop_order(trade, current_client_id):
        return False
    sym = str(getattr(trade.contract, "symbol", "")).replace("/", "").strip().upper()
    canonical = "MJY" if sym in ("M6J", "MJY") else sym
    return canonical not in open_pos_symbols


def should_refresh_sentiment(
    now: datetime,
    last_sentiment_time: datetime,
    sess_code: str,
    active_interval_sec: int = SENTIMENT_ACTIVE_INTERVAL_SECONDS
) -> bool:
    """
    節流宏觀情緒評估頻率，保護 Gemini API 免費額度 (避免 429 導致 80% 降級)：
    - 啟動首次必定執行一次初始化；
    - 週末休市 (WEEKEND_CLOSED) 與結算維護 (LULL) 期間不重複消耗 LLM 配額；
    - 活躍盤面 (ASIA / LONDON / US_RTH) 改為每 60 分鐘評估一次。
    """
    if last_sentiment_time == datetime.min:
        return True
    if sess_code in ("WEEKEND_CLOSED", "LULL"):
        return False
    return (now - last_sentiment_time).total_seconds() >= active_interval_sec


def round_asset_atr(atr: float, dec: int) -> float:
    """
    依標的報價小數位動態保留 ATR 精度（至少 5 位，微型日圓 /M6J 等極小報價保留 6~7 位），
    徹底杜絕低價期貨 ATR 被四捨五入歸零 (0.0)。
    """
    precision = max(5, int(dec))
    return round(float(atr), precision)


def round_price_to_tick(price: float, tick: float, dec: int) -> float:
    """
    依交易所合約最小跳動點 (Minimum Price Variation / minTick) 精確規整委託或停損價，
    避免 CME/COMEX 退單 (Warning 110 / Error 135)，例如 /MBT (tick=5.0) 51389.9 -> 51390.0。
    """
    if tick <= 0:
        return round(float(price), int(dec))
    return round(round(float(price) / float(tick)) * float(tick), int(dec))


def resolve_order_submission_time(
    oid: int,
    sym_clean: str,
    now: datetime,
    submission_map: Dict[int, datetime],
    last_order_map: Dict[str, datetime],
    fallback_minutes: int = 25
) -> datetime:
    """
    安全解析母單提交時間：嚴格過濾 datetime.min (西元 0001 年) 等哨兵值，
    杜絕出現「逾時 1,065,527,949 分鐘」之數值溢位。
    """
    existing = submission_map.get(oid)
    if existing and existing > datetime(2020, 1, 1):
        return existing

    last_t = last_order_map.get(sym_clean)
    if last_t and last_t > datetime(2020, 1, 1):
        submission_map[oid] = last_t
        return last_t

    fallback_t = now - timedelta(minutes=fallback_minutes)
    submission_map[oid] = fallback_t
    return fallback_t


def can_manage_stale_order(
    trade: Any,
    current_client_id: int,
    cancel_attempts: Dict[int, int],
    max_attempts: int = MAX_STALE_CANCEL_ATTEMPTS
) -> bool:
    """
    判斷委託是否允許由本進程執行陳舊掛單撤銷：
    1. 必須為主母單 (parentId == 0) 且狀態為 Submitted / PreSubmitted（排除 PendingCancel）。
    2. 必須屬於本進程 clientId（或 master clientId == 0），避免跨 Client 撤單觸發 IBKR Error 10147。
    3. 撤單重試次數未超過上限 (預設 2 次)，徹底阻斷無限撤單與巨量日誌爆炸。
    """
    if trade.order.parentId != 0:
        return False
    if trade.orderStatus.status not in ("Submitted", "PreSubmitted"):
        return False
    order_cid = getattr(trade.order, "clientId", None)
    if current_client_id != 0 and order_cid is not None and order_cid != current_client_id:
        return False
    if cancel_attempts.get(trade.order.orderId, 0) >= max_attempts:
        return False
    return True


def compute_adx_indicator(high_series, low_series, close_series, period: int = 14) -> float:
    """
    Wilder's 14-period Average Directional Index (ADX) 經典計量指標計算
    """
    import pandas as pd
    if len(close_series) < period * 2:
        return 25.0
    
    up = high_series.diff()
    down = -low_series.diff()
    plus_dm = pd.Series(0.0, index=close_series.index)
    plus_dm[(up > down) & (up > 0)] = up[(up > down) & (up > 0)]
    minus_dm = pd.Series(0.0, index=close_series.index)
    minus_dm[(down > up) & (down > 0)] = down[(down > up) & (down > 0)]
    
    tr1 = high_series - low_series
    tr2 = (high_series - close_series.shift(1)).abs()
    tr3 = (low_series - close_series.shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    
    atr = tr.ewm(alpha=1/period, adjust=False).mean()
    plus_di = 100 * (plus_dm.ewm(alpha=1/period, adjust=False).mean() / atr.replace(0, 1e-9))
    minus_di = 100 * (minus_dm.ewm(alpha=1/period, adjust=False).mean() / atr.replace(0, 1e-9))
    
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-9)
    adx = dx.ewm(alpha=1/period, adjust=False).mean()
    return float(adx.iloc[-1])


def fetch_multi_asset_regimes_and_atr() -> Dict[str, Dict[str, Any]]:
    """
    批次計算 9 大資產近 5 日 15 分鐘之 Wilder 14 期 ATR、14 期 ADX 與具備遲滯帶 (Hysteresis Band) 之 50 EMA 體制
    回傳字典: {symbol: {'regime': 'BULL'|'BEAR'|'NEUTRAL', 'atr': float, 'adx': float, 'price': float, 'ema50': float, 'band': float}}
    """
    import yfinance as yf
    import pandas as pd

    results = {}
    try:
        yf_list = [cfg["yf"] for cfg in ASSET_CONFIG.values()]
        data = yf.download(yf_list, period="5d", interval="15m", group_by="ticker", progress=False)

        for sym, cfg in ASSET_CONFIG.items():
            yf_t = cfg["yf"]
            try:
                df = data[yf_t] if yf_t in data else pd.DataFrame()
                if df.empty or len(df.dropna()) < 25:
                    fb_atr = round_asset_atr(cfg["min_sl"] / max(cfg.get("k2", 1.8), 1.0), cfg["dec"])
                    results[sym] = {"regime": "NEUTRAL", "atr": fb_atr, "adx": 25.0, "price": cfg["default_price"], "ema50": cfg["default_price"], "band": round(fb_atr * 0.25, cfg["dec"])}
                    continue
                high = df["High"].dropna()
                low = df["Low"].dropna()
                close = df["Close"].dropna()

                tr1 = high - low
                tr2 = (high - close.shift(1)).abs()
                tr3 = (low - close.shift(1)).abs()
                tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                atr = float(tr.ewm(alpha=1/14, adjust=False).mean().iloc[-1])

                ema50 = close.ewm(span=50, adjust=False).mean()
                cur_p = float(close.iloc[-1])
                cur_ema = float(ema50.iloc[-1])
                prev_ema = float(ema50.iloc[-4]) if len(ema50) >= 5 else cur_ema

                # 14 期 ADX 趨勢強度指標
                adx_val = compute_adx_indicator(high, low, close, period=14)

                # 體制切換遲滯帶 (Hysteresis Band: delta = 0.25 * ATR)
                delta = 0.25
                hysteresis_band = delta * atr

                # 趨勢判定：價格實質突破 50EMA + 遲滯帶且均線向上為多頭；
                # 價格實質跌破 50EMA - 遲滯帶且均線向下為空頭；其餘為震盪/維持中性 (防止均線邊界穿梭噪訊)
                if cur_p > (cur_ema + hysteresis_band) and cur_ema >= prev_ema:
                    regime = "BULL"
                elif cur_p < (cur_ema - hysteresis_band) and cur_ema <= prev_ema:
                    regime = "BEAR"
                else:
                    regime = "NEUTRAL"

                results[sym] = {
                    "regime": regime,
                    "atr": round_asset_atr(atr, cfg["dec"]),
                    "adx": round(adx_val, 2),
                    "price": round(cur_p, cfg["dec"]),
                    "ema50": round(cur_ema, cfg["dec"]),
                    "band": round(hysteresis_band, cfg["dec"])
                }
            except Exception:
                fb_atr = round_asset_atr(cfg["min_sl"] / max(cfg.get("k2", 1.8), 1.0), cfg["dec"])
                results[sym] = {"regime": "NEUTRAL", "atr": fb_atr, "adx": 25.0, "price": cfg["default_price"], "ema50": cfg["default_price"], "band": round(fb_atr * 0.25, cfg["dec"])}
    except Exception as e:
        logger.warning(f"批次 ATR/Regime 下載異常: {e}")
        for sym, cfg in ASSET_CONFIG.items():
            fb_atr = round_asset_atr(cfg["min_sl"] / max(cfg.get("k2", 1.8), 1.0), cfg["dec"])
            results[sym] = {"regime": "NEUTRAL", "atr": fb_atr, "adx": 25.0, "price": cfg["default_price"], "ema50": cfg["default_price"], "band": round(fb_atr * 0.25, cfg["dec"])}

    return results


def get_current_trading_session(dt: Optional[datetime] = None) -> tuple[str, str, str]:
    """
    依據台北時間 (UTC+8) 判斷當前全球交易時段與唯一識別碼 (結合星期判定與週末休市濾網)
    
    時段劃分:
    0. WEEKEND_CLOSED (週末休市時段): 週六 05:00 至 週一 07:00 (CME 與全球交易所休市維護)
    1. ASIA (亞盤時段): 平日 07:00 ~ 15:00 TST (主要由東京/香港主導，美股期貨流動性低)
    2. LONDON (歐盤時段): 平日 15:00 ~ 21:30 TST (倫敦開盤，外匯與貴金屬原油主戰場)
    3. US_RTH (美盤熱門時段): 平日 21:30 ~ 05:00 TST (紐約盤前與美股正規交易 RTH，全球量能中樞)
    4. LULL (結算維護時段): 平日 05:00 ~ 07:00 TST (CME 與全球交易所盤後結算)
    
    Returns:
        (session_code, session_name, session_id)
        - session_code: "WEEKEND_CLOSED" | "ASIA" | "LONDON" | "US_RTH" | "LULL"
        - session_name: 中文名稱
        - session_id: 唯一識別碼 (用於時段配額自動歸零重置)
    """
    if dt is None:
        dt = datetime.now()
    
    weekday = dt.weekday()  # 0: Monday, ..., 5: Saturday, 6: Sunday
    total_min = dt.hour * 60 + dt.minute

    # 週末休市濾網：週六 05:00 起、週日全天、週一 07:00 前
    if weekday == 5 and total_min >= 300:
        return "WEEKEND_CLOSED", "週末休市時段 (Weekend Closed: 週六 05:00 ~ 週一 07:00)", f"{dt.strftime('%Y-%m-%d')}_WEEKEND"
    elif weekday == 6:
        return "WEEKEND_CLOSED", "週末休市時段 (Weekend Closed: 週六 05:00 ~ 週一 07:00)", f"{dt.strftime('%Y-%m-%d')}_WEEKEND"
    elif weekday == 0 and total_min < 420:
        return "WEEKEND_CLOSED", "週末休市維護 (Weekend Reopen Prep: 週一 00:00 ~ 07:00)", f"{dt.strftime('%Y-%m-%d')}_WEEKEND"

    if 420 <= total_min < 900:
        return "ASIA", "亞盤時段 (Asia: 07:00-15:00)", f"{dt.strftime('%Y-%m-%d')}_ASIA"
    elif 900 <= total_min < 1290:
        return "LONDON", "歐盤時段 (London: 15:00-21:30)", f"{dt.strftime('%Y-%m-%d')}_LONDON"
    elif total_min >= 1290 or total_min < 300:
        # 凌晨 00:00 ~ 05:00 歸屬於前一晚開盤的美盤熱門時段
        ref_date = (dt - timedelta(days=1)).strftime('%Y-%m-%d') if total_min < 300 else dt.strftime('%Y-%m-%d')
        return "US_RTH", "美盤熱門時段 (US RTH: 21:30-05:00)", f"{ref_date}_US_RTH"
    else:
        return "LULL", "結算維護時段 (Lull: 05:00-07:00)", f"{dt.strftime('%Y-%m-%d')}_LULL"


def extract_safe_market_price(ticker, ref_price: Optional[float] = None, max_deviation_pct: Optional[float] = None) -> Optional[float]:
    """
    防禦性報價解析器 (Bad-Tick Defensive Price Filter):
    1. 檢驗 Bid / Ask 完整性：若 Bid <= 0 或 Ask <= 0，不採用 midpoint marketPrice()，防止 Bid=0 導致腰斬異常 (如 TLT 40.75)。
    2. 比對參考基準價 (如持倉成本或體制均價)：偏離度若超過安全閾值，判定為髒數據捨棄。
    3. 若首選報價異常，自動依序檢驗備援候選報價 (last, close, bid, ask)，挑選首個合規報價。
    """
    candidates = []
    # 若 bid 與 ask 皆為正數且合理，才採用 marketPrice
    bid = getattr(ticker, "bid", None)
    ask = getattr(ticker, "ask", None)
    if bid is not None and ask is not None and not math.isnan(bid) and not math.isnan(ask) and bid > 0 and ask > 0:
        m_p = ticker.marketPrice()
        if m_p is not None and not math.isnan(m_p) and m_p > 0:
            candidates.append(float(m_p))

    for p in [ticker.last, ticker.close, ticker.bid, ticker.ask]:
        if p is not None and not math.isnan(p) and p > 0:
            val = float(p)
            if val not in candidates:
                candidates.append(val)

    if not candidates:
        return None

    # 依序檢驗候選報價，選取首個合乎偏離度防禦約束之價格
    for cand_price in candidates:
        if ref_price and ref_price > 0 and max_deviation_pct is not None and max_deviation_pct > 0:
            dev = abs(cand_price - ref_price) / ref_price
            if dev > max_deviation_pct:
                logger.warning(f"⚠️ [Bad-Tick 異常報價攔截] 報價 {cand_price} 與基準價 {ref_price} 偏離達 {dev*100:.1f}% (超過安全閾值 {max_deviation_pct*100:.0f}%)，判定為異常數據予以捨棄！")
                continue
        return cand_price

    return None


def safe_sleep(sec: float, engine=None):
    """
    非阻塞事件循環睡眠: 優先使用 engine.ib.sleep 驅動 asyncio 事件泵，
    確保 TWS Socket 撤單確認與成交通知以毫秒級即時回調；若未連線則退回 time.sleep。
    """
    if engine and getattr(engine, "ib", None) and engine.ib.isConnected():
        try:
            engine.ib.sleep(sec)
            return
        except Exception:
            pass
    time.sleep(sec)


def compute_volatility_sized_quantity(sym: str, cfg: dict, atr_val: float, risk_budget: float = TARGET_DOLLAR_RISK) -> int:
    """
    模型 1：經典風險平價（Equal Dollar Risk Parity / Volatility Sizing）動態頭寸計算公式:
    Q_raw = Risk_target / (k2 * ATR_14 * Multiplier)
    
    學理機制:
    - 依據市場 14 期 ATR 實時波動度反比計算頭寸，消除 /MNQ 對帳戶損益的過度綁架；
    - 使 9 大資產單筆止損承受之美元風險嚴格錨定在 $200 USD 附近；
    - 結合 Q_min / Q_max 邊界截斷約束與品種批量跳動取整 (lot_step)。
    """
    k2 = cfg.get("k2", 1.8)
    multiplier = cfg.get("multiplier", 1.0)
    min_sl = float(cfg.get("min_sl", 0.0) or 0.0)
    eff_sl_dist = max(k2 * atr_val, min_sl) if min_sl > 0 else (k2 * atr_val)
    
    # 日圓外匯 USDJPY 匯率點值換算 (以 160.0 日圓基準估算)
    if sym == "USDJPY":
        unit_risk = eff_sl_dist / 160.0
    else:
        unit_risk = eff_sl_dist * multiplier
        
    if unit_risk <= 0:
        return int(cfg.get("qty", 1))
        
    q_raw = risk_budget / unit_risk
    lot_step = cfg.get("lot_step", 1)
    
    if lot_step > 1:
        q_calc = int(round(q_raw / lot_step) * lot_step)
    else:
        q_calc = int(round(q_raw))
        
    q_min = cfg.get("q_min", 1)
    q_max = cfg.get("q_max", 5)
    
    return max(q_min, min(q_max, q_calc))


def is_session_open_quiet_period(dt: Optional[datetime] = None) -> bool:
    """
    美股正規交易時段開盤前 10 分鐘靜默期濾網 (America/New_York 週一至週五 09:30 ~ 09:40)：
    - 冬令自動對應台北時間 22:30 ~ 22:40；夏令自動對應台北時間 21:30 ~ 21:40。
    避開開盤初期瞬間流動性失衡、點差擴大與非理性假突破造成的滑價打損。
    """
    ny = _to_new_york_time(dt)
    return ny.weekday() <= 4 and ny.hour == 9 and 30 <= ny.minute < 40


def get_mnq_15m_adx() -> float:
    """
    抓取 /MNQ (或 NQ=F) 最近 15 分鐘 K 線並計算 14 期 ADX 趨勢強度指標
    """
    try:
        import yfinance as yf
        import pandas as pd
        df = yf.download('NQ=F', period='5d', interval='15m', progress=False)
        if not df.empty and len(df) >= 28:
            if isinstance(df.columns, pd.MultiIndex):
                high = df['High'].iloc[:, 0]
                low = df['Low'].iloc[:, 0]
                close = df['Close'].iloc[:, 0]
            else:
                high = df['High']
                low = df['Low']
                close = df['Close']
            val = compute_adx_indicator(high, low, close, period=14)
            return round(val, 2)
    except Exception as e:
        logger.warning(f"ADX 計算異常，採用安全基準值 25.0: {e}")
    return 25.0


def add_recent_log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    formatted = f"[{ts}] {msg}"
    recent_logs.append(formatted)
    if len(recent_logs) > 20:
        recent_logs.pop(0)
    logger.info(msg)


def update_status_file(data: Dict[str, Any]):
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"寫入狀態檔案失敗: {e}")


def signal_handler(signum, frame):
    global running
    logger.info(f"接收到終止信號 ({signum})，正在優雅終止守護進程...")
    running = False


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def get_last_industry_report_time() -> datetime:
    """查詢 SQLite 中最新一筆產業研報時戳，防止進程重啟立即連發郵件"""
    try:
        db_path = os.path.join(PROJECT_ROOT, "modules", "quant_firm.db")
        if os.path.exists(db_path):
            import sqlite3
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            cur.execute("SELECT timestamp FROM macro_daily_reports WHERE report_type = '每日產業與標的價格動態研報' ORDER BY id DESC LIMIT 1")
            row = cur.fetchone()
            conn.close()
            if row and row[0]:
                return datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    except Exception as e:
        logger.warning(f"讀取上次產業研報時間失敗: {e}")
    return datetime.min


def run_daemon(interval_sec: int = 20, run_once: bool = False, port: int = 7497):
    global running, circuit_breaker_active, current_trading_date, current_session_id, current_session_name

    setup_daemon_logging()

    logger.info("=" * 60)
    logger.info("🚀 Personal Quant Firm 全自動背景監控交易守護進程啟動")
    logger.info(f"連線配置: TWS Port {port} | Client ID {CLIENT_ID} | 輪詢週期 {interval_sec} 秒")
    logger.info(f"風控規範: 單日最大回撤熔斷 {-MAX_DAILY_LOSS_PCT*100}% | 冷卻期 {COOLDOWN_SECONDS} 秒")
    logger.info("=" * 60)

    # 讀取持久化發信狀態（防重發鎖）
    last_daily_report_date = ""
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                _old_status = json.load(f)
                last_daily_report_date = _old_status.get("last_daily_report_date", "")
        except Exception:
            pass

    engine = get_ibkr_engine(port=port, client_id=CLIENT_ID)
    iterations = 0
    daemon_boot_time = get_taipei_timestamp()
    last_sentiment_time = datetime.min
    last_industry_time = get_last_industry_report_time()
    last_adx_time = datetime.min
    last_regime_time = datetime.min
    current_mnq_adx = 25.0
    current_sentiment = {}
    cached_regimes = {}
    risk_multiplier = 1.0
    prev_positions_initialized = False
    prev_tracked_positions.clear()
    for _c_sym, _c_ts in seed_recent_close_times_from_db(datetime.now(), COOLDOWN_SECONDS).items():
        if _c_ts > last_close_times.get(_c_sym, datetime.min):
            last_close_times[_c_sym] = _c_ts

    while running:
        try:
            iterations += 1
            now = datetime.now()
            add_recent_log(f"--- 執行循環 #{iterations} ({get_taipei_timestamp()}) ---")

            # 1. 檢查 TWS 連線並確保 Generic Tick 292 即時新聞流就緒
            is_connected = engine.connect()
            account_summary = engine.get_account_summary() if is_connected else {}
            net_liq = account_summary.get("net_liquidation", 1000000.0)
            account_id = account_summary.get("account_id", "未連線")

            # 同步當日 IBKR 歷史成交回報至 SQLite trade_logs，並回補近期平倉冷卻鎖
            if is_connected and iterations == 1:
                try:
                    engine.sync_today_executions()
                except Exception as sync_e:
                    logger.debug(f"初始成交同步: {sync_e}")
                seeded_after_sync = seed_recent_close_times_from_db(now, COOLDOWN_SECONDS)
                for _c_sym, _c_ts in seeded_after_sync.items():
                    if _c_ts > last_close_times.get(_c_sym, datetime.min):
                        last_close_times[_c_sym] = _c_ts
                if seeded_after_sync:
                    add_recent_log(
                        f"🧊 【啟動回補平倉冷卻鎖】沿用近 {COOLDOWN_SECONDS // 60} 分鐘平倉紀錄: "
                        + ", ".join(f"{k}@{v.strftime('%H:%M:%S')}" for k, v in seeded_after_sync.items())
                    )

            if is_connected and not engine._news_sub_contract:
                try:
                    if engine.subscribe_realtime_news("SPY"):
                        add_recent_log("📡 已接入 TWS 原生 Generic Tick 292 即時新聞專線 (Briefing / Dow Jones)")
                except Exception as ne:
                    logger.debug(f"Tick 292 新聞訂閱嘗試: {ne}")

            # 2. 定期更新情緒指標 (活躍盤面每 60 分鐘、休市/結算時段僅冷啟動執行一次，防止耗盡 Gemini 配額 429)
            sess_code_pre, _, _ = get_current_trading_session(now)
            if should_refresh_sentiment(now, last_sentiment_time, sess_code_pre):
                add_recent_log("🌐 正在調用雙柱情緒矩陣進行新聞與市場隱含情緒量化評估...")
                try:
                    current_sentiment = get_market_sentiment(persist_report=True)
                    risk_multiplier = float(current_sentiment.get("risk_multiplier", 1.0))
                    implied_score = current_sentiment.get("market_implied_score", "N/A")
                    last_sentiment_time = now
                    add_recent_log(f"✅ 雙柱情緒更新完成: 新聞得分 {current_sentiment.get('sentiment_score')} | 隱含得分 {implied_score} ({current_sentiment.get('regime_label')}) | 風控乘數: {risk_multiplier}x")
                except Exception as e:
                    add_recent_log(f"⚠️ 情緒引擎評估異常，降級為安全中性乘數 1.0x: {e}")
                    risk_multiplier = 1.0

            # 3. 定期更新產業研究與標的價格矩陣 (每 6 小時)
            if (now - last_industry_time).total_seconds() > 21600:
                add_recent_log("📊 正在更新 11 大產業板塊與標的價格雙軸研報...")
                try:
                    ind_res = update_and_generate_industry_report(persist_db=True)
                    last_industry_time = now
                    add_recent_log(f"✅ 產業與標的價格研報已持久化: {ind_res.get('summary')}")
                except Exception as e:
                    add_recent_log(f"⚠️ 產業價格掃描異常: {e}")

            # 3.2 定期更新 9 大多元資產 15M ATR 與 50EMA 趨勢體制快照 (每 10 分鐘)
            if (now - last_regime_time).total_seconds() > 600 or not cached_regimes:
                try:
                    cached_regimes = fetch_multi_asset_regimes_and_atr()
                    last_regime_time = now
                    bull_cnt = sum(1 for v in cached_regimes.values() if v.get("regime") == "BULL")
                    bear_cnt = sum(1 for v in cached_regimes.values() if v.get("regime") == "BEAR")
                    neutral_cnt = sum(1 for v in cached_regimes.values() if v.get("regime") == "NEUTRAL")
                    add_recent_log(f"📊 9 大資產體制快照更新: 多頭 BULL({bull_cnt}) | 空頭 BEAR({bear_cnt}) | 震盪 NEUTRAL({neutral_cnt})")
                except Exception as e:
                    logger.warning(f"ATR/Regime 批次更新失敗: {e}")

            # 3.5 每日定點 21:00 (TST) 派發量化交易與投研郵報至 Gmail (美股開盤前夕戰報，週日發週報，平日發日報)
            cur_d = get_taipei_datestr()
            is_report_time = (now.hour > 21) or (now.hour == 21 and now.minute >= 0)
            if is_report_time and last_daily_report_date != cur_d:
                try:
                    is_sunday = now.weekday() == 6
                    if is_sunday:
                        from scripts.daily_report_dispatcher import dispatch_weekly_report
                        add_recent_log(f"📧 正在生成並派發【每週量化交易總結週報】({cur_d} 21:00) 至 Gmail...")
                        dispatch_weekly_report(cur_d)
                        add_recent_log(f"✅ 【週報派發成功】{cur_d} weekly report and trading report 已送達！")
                    else:
                        from scripts.daily_report_dispatcher import dispatch_daily_report
                        add_recent_log(f"📧 正在生成並派發 21:00 每日交易日報 ({cur_d}) 至 Gmail...")
                        dispatch_daily_report(cur_d)
                        add_recent_log(f"✅ 【日報派發成功】{cur_d} daily report and trading report 已送達！")
                    last_daily_report_date = cur_d
                except Exception as mail_e:
                    add_recent_log(f"⚠️ 郵報派發異常: {mail_e}")

            # 3.9 跨日交易日判定與單日風控熔斷自動重置
            cur_date_str = get_taipei_datestr()
            if cur_date_str != current_trading_date:
                daily_trades_counter.clear()
                current_trading_date = cur_date_str
                if circuit_breaker_active:
                    circuit_breaker_active = False
                    add_recent_log(f"🌅 【新交易日開啟 ({cur_date_str})】重置單日回撤硬熔斷狀態，恢復正常風控監控權限。")

            # 4. 全域硬熔斷風控檢查 (雙重資料來源校驗：SQLite 實體成交 + IBKR 帳戶已實現損益)
            today_realized_db = get_today_realized_pnl()
            ibkr_realized = float(account_summary.get("realized_pnl", 0.0)) if is_connected else 0.0
            # 取保守值（兩者中虧損較大者），防止任何一方數據延遲漏報
            today_realized = min(today_realized_db, ibkr_realized) if (today_realized_db < 0 or ibkr_realized < 0) else today_realized_db
            daily_loss_limit = -(net_liq * MAX_DAILY_LOSS_PCT)

            if today_realized < daily_loss_limit:
                circuit_breaker_active = True
                add_recent_log(f"🚨 【重大風控警告】今日已實現虧損 ${today_realized:,.2f} (DB: ${today_realized_db:,.2f}, IBKR: ${ibkr_realized:,.2f}) 突破熔斷上限 (${daily_loss_limit:,.2f})！")
                add_recent_log("🛑 啟動單日硬熔斷：鎖死新開倉權限並撤銷所有現存委託！")
                if is_connected:
                    engine.ib.reqAllOpenOrders()
                    for t in engine.ib.openTrades():
                        engine.ib.cancelOrder(t.order)

            # 檢查當前時段代碼
            sess_code_check, _, _ = get_current_trading_session(now)

            # 5. 檢查現有委託與持倉 (防止重複下單，並識別母單)
            active_symbols = set()
            parent_orders = {}  # {symbol: Trade}
            open_trades_count = 0
            if is_connected and not circuit_breaker_active:
                engine.ib.reqAllOpenOrders()
                safe_sleep(0.5, engine)
                open_trades = engine.ib.openTrades()
                open_trades_count = len(open_trades)
                active_oids = {ot.order.orderId for ot in open_trades}
                # 清理已不在活躍委託清單中的舊 orderId 狀態，防止記憶體洩漏
                for stale_oid in list(stale_cancel_attempts.keys()):
                    if stale_oid not in active_oids:
                        del stale_cancel_attempts[stale_oid]
                for stale_oid in list(order_submission_times.keys()):
                    if stale_oid not in active_oids:
                        del order_submission_times[stale_oid]

                for ot in open_trades:
                    sym_clean = ot.contract.symbol
                    if ot.contract.secType == "CONTFUT" or ot.contract.secType == "FUT":
                        sym_clean = f"/{sym_clean}"
                    elif ot.contract.secType == "CASH":
                        sym_clean = f"{sym_clean}{ot.contract.currency}"
                    active_symbols.add(sym_clean)
                    active_symbols.add(sym_clean.replace("/", ""))
                    if "MJY" in sym_clean:
                        active_symbols.add("/M6J")
                        active_symbols.add("M6J")
                    elif "M6J" in sym_clean:
                        active_symbols.add("/MJY")
                        active_symbols.add("MJY")

                    # 僅登記本進程有權限管理、非 PendingCancel、且未達撤單上限的有效母單 (防跨 ClientId Error 10147)
                    if can_manage_stale_order(ot, engine.client_id, stale_cancel_attempts):
                        parent_orders[sym_clean] = ot
                        resolve_order_submission_time(
                            ot.order.orderId, sym_clean, now, order_submission_times, last_order_times
                        )

            # 5.5 陳舊訂單【時間(20分) + 空間偏離】雙重檢測與動態刷新 (Stale Order Dynamic Refresh, 週末休市時段暫停)
            if is_connected and not circuit_breaker_active and sess_code_check != "WEEKEND_CLOSED" and parent_orders:
                engine.ib.reqMarketDataType(3)
                for sym, ot in list(parent_orders.items()):
                    oid = ot.order.orderId
                    sub_time = resolve_order_submission_time(
                        oid, sym, now, order_submission_times, last_order_times
                    )
                    elapsed_min = max(0.0, (now - sub_time).total_seconds() / 60.0)

                    # 條件一：掛單時間 >= 20 分鐘
                    if elapsed_min >= (STALE_TIMEOUT_SECONDS / 60.0):
                        # 抓取該標的最新市場價格 (防禦性過濾 Bad-Tick)
                        c = ot.contract
                        ticker = engine.ib.reqMktData(c)
                        safe_sleep(0.8, engine)
                        lmt_ref = float(ot.order.lmtPrice) if ot.order.lmtPrice else None
                        curr_mkt = extract_safe_market_price(ticker, ref_price=lmt_ref, max_deviation_pct=0.20)

                        if curr_mkt and ot.order.lmtPrice:
                            lmt_price = float(ot.order.lmtPrice)
                            distance = abs(curr_mkt - lmt_price)
                            drift_limit = (
                                MES_DRIFT_THRESHOLD if "MES" in sym else
                                (MNQ_DRIFT_THRESHOLD if "MNQ" in sym else
                                (MGC_DRIFT_THRESHOLD if "MGC" in sym else
                                (MCL_DRIFT_THRESHOLD if "MCL" in sym else
                                (TLT_DRIFT_THRESHOLD if "TLT" in sym else
                                (M2K_DRIFT_THRESHOLD if "M2K" in sym else
                                (MBT_DRIFT_THRESHOLD if "MBT" in sym else
                                (M6E_DRIFT_THRESHOLD if ("M6E" in sym or "6E" in sym) else
                                (M6J_DRIFT_THRESHOLD if ("M6J" in sym or "MJY" in sym or "6J" in sym) else
                                (EUR_DRIFT_THRESHOLD if "EUR" in sym else FX_DRIFT_THRESHOLD)))))))))
                            )

                            # 條件二：現價偏離已拉開超過安全閾值 (市場重心已跑遠)
                            if distance >= drift_limit:
                                attempt_no = stale_cancel_attempts.get(oid, 0) + 1
                                stale_cancel_attempts[oid] = attempt_no
                                add_recent_log(f"🔄 【陳舊單動態刷新】{sym} 掛單已排隊 {elapsed_min:.1f} 分鐘且現價偏離 {distance:.5f} (閾值 {drift_limit})！")
                                add_recent_log(f"🛑 撤銷舊掛單 (Order ID {oid} @ {lmt_price}, 第 {attempt_no}/{MAX_STALE_CANCEL_ATTEMPTS} 次嘗試)，依最新現價 {curr_mkt} 重新計算佈局...")
                                engine.ib.cancelOrder(ot.order)
                                safe_sleep(1.0, engine)
                                if attempt_no >= MAX_STALE_CANCEL_ATTEMPTS:
                                    add_recent_log(f"⚠️ Order ID {oid} 已達撤單嘗試上限 ({MAX_STALE_CANCEL_ATTEMPTS} 次)，若未撤銷將停止重複送單以防日誌洗版。")
                                if sym in active_symbols:
                                    active_symbols.remove(sym)
                                if sym.replace("/", "") in active_symbols:
                                    active_symbols.remove(sym.replace("/", ""))
                                last_order_times[sym] = datetime.min

            # 5.6 裸倉停損守護 (Orphan Position Guard) + 動態 ATR 保本追蹤止損 (週末/結算休市暫停)
            if is_connected and not circuit_breaker_active and sess_code_check not in ("WEEKEND_CLOSED", "LULL"):
                try:
                    engine.ib.reqMarketDataType(3)
                    positions = engine.ib.positions()
                    open_pos_canonical = set()
                    for p_chk in positions:
                        if p_chk.position != 0:
                            ps = str(p_chk.contract.symbol).replace("/", "").strip().upper()
                            open_pos_canonical.add("MJY" if ps in ("M6J", "MJY") else ps)

                    stop_orders_by_sym = {}
                    for ot in engine.ib.openTrades():
                        # 5.6-pre 空倉殘留獨立 GTC 停損清掃：若該標的部位已歸零卻仍殘留獨立 STP/TRAIL 單，立即撤銷防意外反手開裸倉
                        if is_flat_orphan_standalone_stop(ot, open_pos_canonical, engine.client_id):
                            add_recent_log(
                                f"🧹 【殘留停損清掃】{ot.contract.symbol} 部位已歸零，撤銷殘留獨立停損單 "
                                f"(Order ID {ot.order.orderId}, {ot.order.action} {ot.order.totalQuantity} @ {ot.order.auxPrice})，防意外反向開倉！"
                            )
                            try:
                                engine.ib.cancelOrder(ot.order)
                            except Exception as ce:
                                logger.warning(f"撤銷殘留停損單失敗 (Order ID {ot.order.orderId}): {ce}")
                            continue
                        if ot.order.orderType in ["STP", "TRAIL"] and ot.orderStatus.status in ["Submitted", "PreSubmitted", "PendingSubmit"]:
                            s_clean = ot.contract.symbol
                            if ot.contract.secType in ["CONTFUT", "FUT"]:
                                s_clean = f"/{s_clean}"
                            elif ot.contract.secType == "CASH":
                                s_clean = f"{s_clean}{ot.contract.currency}"
                            stop_orders_by_sym.setdefault(s_clean, []).append(ot)
                            if "MJY" in s_clean:
                                stop_orders_by_sym.setdefault("/M6J", []).append(ot)
                                stop_orders_by_sym.setdefault("M6J", []).append(ot)
                            elif "M6J" in s_clean:
                                stop_orders_by_sym.setdefault("/MJY", []).append(ot)
                                stop_orders_by_sym.setdefault("MJY", []).append(ot)

                    for pos in positions:
                        if pos.position == 0:
                            continue
                        pos_sym = pos.contract.symbol
                        if pos.contract.secType in ["CONTFUT", "FUT"]:
                            pos_sym = f"/{pos_sym}"
                        elif pos.contract.secType == "CASH":
                            pos_sym = f"{pos_sym}{pos.contract.currency}"

                        clean_sym = pos_sym if pos_sym.startswith("/") else f"/{pos_sym}"
                        # 辨識所屬 ASSET_CONFIG 鍵值 (/MJY 對應 /M6J)
                        cfg_key = (
                            clean_sym if clean_sym in ASSET_CONFIG else
                            (pos_sym.replace("/", "") if pos_sym.replace("/", "") in ASSET_CONFIG else
                             ("/M6J" if any(k in pos_sym for k in ["M6J", "MJY", "6J"]) else None))
                        )
                        cfg_match = ASSET_CONFIG.get(cfg_key, {}) if cfg_key else {}
                        mult = float(cfg_match.get("multiplier", 1.0))
                        entry_price = float(pos.avgCost) / mult if mult > 0 else float(pos.avgCost)
                        is_long = pos.position > 0
                        close_action = "SELL" if is_long else "BUY"
                        dec = int(cfg_match.get("dec", 2))
                        tick_sz = float(cfg_match.get("tick", 0.01))
                        regime_atr = float(cached_regimes.get(cfg_key, {}).get("atr", 0.0)) if cfg_key else 0.0

                        # 僅承認「平倉方向正確且 conId 完全一致」之有效停損單
                        raw_stops = stop_orders_by_sym.get(pos_sym, []) or stop_orders_by_sym.get(clean_sym, [])
                        matching_stops = [
                            st for st in raw_stops
                            if is_matching_stop_for_position(st, pos.contract, close_action)
                        ]
                        pos_con_id = int(getattr(pos.contract, "conId", 0) or 0)
                        pos_local_sym = getattr(pos.contract, "localSymbol", "") or pos_sym

                        ticker = engine.ib.reqMktData(pos.contract)
                        safe_sleep(0.5, engine)
                        max_dev = 0.02 if any(k in pos_sym for k in ["EUR", "M6E", "JPY", "M6J", "MJY"]) else (0.03 if "TLT" in pos_sym else 0.15)
                        curr_mkt = extract_safe_market_price(ticker, ref_price=entry_price, max_deviation_pct=max_dev)

                        # 5.6a 裸倉停損守護：若部位無任何有效停損單，嚴格綁定原持倉合約 (conId) 補掛 GTC 保護停損
                        if not matching_stops:
                            if cfg_key and cfg_match:
                                guard_key = (cfg_key, pos_con_id)
                                last_att = orphan_stop_last_attempt.get(guard_key, datetime.min)
                                if is_contract_expiring_today_or_past(pos.contract, now):
                                    if (now - last_att).total_seconds() >= ORPHAN_STOP_COOLDOWN_SECONDS:
                                        orphan_stop_last_attempt[guard_key] = now
                                        add_recent_log(
                                            f"🚨 【到期合約警報】{pos_local_sym} (到期日 {getattr(pos.contract, 'lastTradeDateOrContractMonth', '?')}) "
                                            f"持有 {pos.position:+.0f} 口且今日到期，禁止自動補掛跨月 GTC 停損，請盡速人工平倉/展期！"
                                        )
                                    continue
                                if (now - last_att).total_seconds() >= ORPHAN_STOP_COOLDOWN_SECONDS:
                                    ref_mkt = curr_mkt or cached_regimes.get(cfg_key, {}).get("price") or entry_price
                                    prot_stop = compute_orphan_protective_stop(
                                        is_long=is_long,
                                        entry_price=entry_price,
                                        curr_mkt=ref_mkt,
                                        atr_val=regime_atr,
                                        cfg=cfg_match
                                    )
                                    orphan_stop_last_attempt[guard_key] = now
                                    add_recent_log(
                                        f"🚨 【裸倉停損守護 (Orphan Guard)】偵測到 {pos_local_sym} (conId={pos_con_id}) 持有 {pos.position:+.0f} 單位卻無有效 {close_action} 停損單！"
                                        f"立即依原合約補掛 GTC 保護停損 @ {prot_stop:.{dec}f} (成本 {entry_price:.{dec}f}, 現價 {ref_mkt:.{dec}f})..."
                                    )
                                    exact_contract = prepare_position_contract_for_order(engine, pos.contract, cfg_match)
                                    res_guard = engine.place_protective_stop_order(
                                        symbol=cfg_key,
                                        action=close_action,
                                        quantity=abs(pos.position),
                                        stop_price=prot_stop,
                                        sec_type=cfg_match["sec"],
                                        contract=exact_contract,
                                    )
                                    if res_guard.get("success"):
                                        add_recent_log(
                                            f"🛡️ 【裸倉守護完成】{pos_local_sym} 已掛妥 GTC 停損單 (Order ID {res_guard.get('order_id')} @ {res_guard.get('stop_price')}, outsideRth={res_guard.get('outsideRth')})"
                                        )
                            continue

                        if not curr_mkt:
                            continue

                        # 5.6b 動態 ATR 保本追蹤止損 (浮盈達 max(1.5*ATR, 0.85*min_sl) 才平推至成本 + max(0.25*ATR, 2*tick))
                        trigger_dist, be_buffer = compute_dynamic_breakeven_params(regime_atr, cfg_match)
                        gain = (curr_mkt - entry_price) if is_long else (entry_price - curr_mkt)
                        if gain >= trigger_dist:
                            raw_target_sl = (entry_price + be_buffer) if is_long else (entry_price - be_buffer)
                            target_sl = round_price_to_tick(raw_target_sl, tick_sz, dec)
                            is_fut_pos = str(cfg_match.get("sec", "")).upper() in ("FUT", "CONTFUT")
                            for st_trade in matching_stops:
                                cur_aux = float(st_trade.order.auxPrice or 0.0)
                                should_adjust = (cur_aux < target_sl) if is_long else (cur_aux > target_sl or cur_aux == 0.0)
                                if should_adjust and st_trade.order.orderId not in trailing_stop_triggered:
                                    # 嚴格檢查 clientId 權限，杜絕跨 Client 修改舊單觸發 Error 103 每 20 秒無限洗版
                                    if not can_modify_stop_order(st_trade, engine.client_id):
                                        add_recent_log(
                                            f"⚠️ 【保本改單跳過】{pos_sym} 停損單 (Order ID {st_trade.order.orderId}, clientId={st_trade.order.clientId}) "
                                            f"非本進程 clientId={engine.client_id} 所建，無法跨 Client 修改（避免 Error 103 無限重試）。"
                                        )
                                        trailing_stop_triggered.add(st_trade.order.orderId)
                                        continue
                                    dir_str = "多單" if is_long else "空單"
                                    action_str = "上修" if is_long else "下修"
                                    add_recent_log(
                                        f"🛡️ 【動態 ATR 保本止損】{pos_sym} ({dir_str}) 現價 {curr_mkt:.{dec}f} 已達動態獲利閾值 "
                                        f"(+{gain:.{dec}f} >= +{trigger_dist:.{dec}f}, ATR={regime_atr:.{dec}f})！"
                                    )
                                    add_recent_log(
                                        f"📈 將 GTC 停損單 (Order ID {st_trade.order.orderId}) 自 {cur_aux:.{dec}f} {action_str}至保本鎖利價 {target_sl:.{dec}f}！"
                                    )
                                    st_trade.order.auxPrice = target_sl
                                    st_trade.order.tif = "GTC"
                                    st_trade.order.outsideRth = is_fut_pos
                                    engine.ib.placeOrder(st_trade.contract, st_trade.order)
                                    trailing_stop_triggered.add(st_trade.order.orderId)
                except Exception as be_err:
                    logger.warning(f"裸倉守護與動態保本止損處理異常: {be_err}")

            # 6. 量化策略評估與自動發單
            if is_connected and not circuit_breaker_active and risk_multiplier > 0:
                # 請求延遲/即時市場數據
                engine.ib.reqMarketDataType(3)

                sess_code, sess_name, sess_id = get_current_trading_session(now)
                if sess_id != current_session_id:
                    session_trades_counter.clear()
                    trailing_stop_triggered.clear()
                    current_session_id = sess_id
                    current_session_name = sess_name
                    add_recent_log(f"🔄 【時段切換】進入【{sess_name}】(Session ID: {sess_id})！重置時段交易配額，解除鎖定！")

                # 週末休市時段保護：暫停一切新開倉與淨部位沖銷，杜絕無效重試死循環
                if sess_code == "WEEKEND_CLOSED":
                    if iterations % 15 == 1:
                        add_recent_log(f"⏸️ 當前處於【{sess_name}】，全球主流交易所休市維護中，暫停一切開倉與沖銷掛單。")
                else:
                    # 定期更新 /MNQ 15M ADX 體制指標 (每 10 分鐘計算一次)
                    if (now - last_adx_time).total_seconds() > 600:
                        try:
                            current_mnq_adx = get_mnq_15m_adx()
                            last_adx_time = now
                            add_recent_log(f"📐 /MNQ 15M ADX 體制更新: {current_mnq_adx:.2f} (濾網閾值 {ADX_MIN_THRESHOLD})")
                        except Exception as e:
                            logger.warning(f"ADX 定時更新失敗: {e}")

                    quiet_period = is_session_open_quiet_period(now)

                    # 抓取當前帳戶持倉字典與精確合約明細 (按 conId 隔離，防止跨月期貨覆寫與誤平)
                    pos_dict = {}
                    pos_entries_by_sym = {}
                    positions_fetch_ok = False
                    try:
                        current_positions = engine.ib.positions()
                        for p in current_positions:
                            if p.position == 0:
                                continue
                            p_sym = p.contract.symbol
                            qty_f = float(p.position)
                            keys_to_register = []
                            if p.contract.secType in ["CONTFUT", "FUT"]:
                                keys_to_register = [f"/{p_sym}", p_sym]
                                if p_sym == "MJY":
                                    keys_to_register.extend(["/M6J", "M6J"])
                                elif p_sym == "M6J":
                                    keys_to_register.extend(["/MJY", "MJY"])
                            elif p.contract.secType == "CASH":
                                keys_to_register = [f"{p_sym}{p.contract.currency}", p_sym]
                            else:
                                keys_to_register = [p_sym]
                            for k_reg in keys_to_register:
                                pos_dict[k_reg] = pos_dict.get(k_reg, 0.0) + qty_f
                                pos_entries_by_sym.setdefault(k_reg, []).append((p.contract, qty_f))
                        positions_fetch_ok = True
                    except Exception as pos_e:
                        logger.warning(f"持倉字典抓取異常: {pos_e}")

                    # v1.26.0 P0：追蹤 !=0 -> 0 部位平倉轉移，獨立啟動 45 分鐘平倉冷卻鎖
                    if positions_fetch_ok:
                        curr_asset_positions = {
                            s: float(pos_dict.get(s, 0.0) or pos_dict.get(s.replace("/", ""), 0.0))
                            for s in ASSET_CONFIG
                        }
                        if prev_positions_initialized:
                            newly_closed_syms = update_post_close_cooldowns(
                                prev_tracked_positions, curr_asset_positions, last_close_times, now
                            )
                            for c_sym in newly_closed_syms:
                                add_recent_log(
                                    f"🧊 【平倉冷卻鎖啟動】偵測到 {c_sym} 部位歸零，強制鎖定新開倉 {COOLDOWN_SECONDS // 60} 分鐘以杜絕報復性秒重進。"
                                )
                        else:
                            prev_positions_initialized = True
                        prev_tracked_positions.clear()
                        prev_tracked_positions.update(curr_asset_positions)

                    # 6. 多資產動態 ATR 訂價與多空體制狀態機執行迴圈
                    for sym, cfg in ASSET_CONFIG.items():
                        sym_clean = sym.replace("/", "").strip()

                        # 方案 3：活躍時段過濾器 (Active Hours Filter)
                        allowed_sessions = cfg.get("allowed_sessions", ["US_RTH"])
                        if sess_code not in allowed_sessions:
                            if is_symbol_enabled_for_new_entries(sym, cfg):
                                add_recent_log(f"⏸️ {sym} 非當前【{sess_name}】活躍標的 (策略僅限定在 {allowed_sessions} 開倉)，進入觀望。")
                            continue

                        # 體制判斷 (純技術面 50EMA ± 遲滯帶狀態機，廢除 NEUTRAL 情緒強推開倉)
                        regime_info = cached_regimes.get(sym, {})
                        asset_regime = regime_info.get("regime", "NEUTRAL")
                        atr_val = regime_info.get("atr", 1.0)
                        asset_adx = float(regime_info.get("adx", 25.0))
                        eff_adx = min(asset_adx, current_mnq_adx) if sym == "/MNQ" else asset_adx

                        action = evaluate_technical_direction(asset_regime)
                        if action is None:
                            # NEUTRAL 震盪體制：嚴禁以宏觀新聞情緒強行開倉 (情緒僅透過 risk_multiplier 調節規模)
                            continue

                        # 檢查當前實盤持倉（按精確合約 conId 逐筆檢視，杜絕跨月換倉日以次月合約重複沖銷舊月倉位）
                        sym_pos_entries = pos_entries_by_sym.get(sym) or pos_entries_by_sym.get(sym_clean) or []
                        curr_pos = pos_dict.get(sym, 0.0) or pos_dict.get(sym_clean, 0.0)

                        if sym_pos_entries:
                            # 依實際持倉合約逐筆判定：若存在逆勢合約，僅針對該精確 conId 合約沖銷；順勢則續抱不加倉
                            opposite_entries = [
                                (pc, pq) for (pc, pq) in sym_pos_entries
                                if (pq > 0 and action == "SELL") or (pq < 0 and action == "BUY")
                            ]
                            if opposite_entries:
                                if (now - last_netting_times.get(sym, datetime.min)).total_seconds() < NETTING_COOLDOWN_SECONDS:
                                    continue
                                max_safe_net_qty = float(cfg.get("q_max", 5)) * 2.0
                                for (pc, pq) in opposite_entries:
                                    pc_local = getattr(pc, "localSymbol", "") or sym
                                    pc_con_id = int(getattr(pc, "conId", 0) or 0)
                                    if is_contract_expiring_today_or_past(pc, now):
                                        add_recent_log(
                                            f"🚨 【到期合約禁自動沖銷】{pc_local} (持有 {pq:+.0f}) 今日到期，跳過自動沖銷以防跨月誤單，請人工平倉！"
                                        )
                                        continue
                                    if abs(pq) > max_safe_net_qty:
                                        add_recent_log(
                                            f"🚨 【異常大部位鎖定】{pc_local} (conId={pc_con_id}) 持有 {pq:+.0f} 遠超 q_max×2 ({max_safe_net_qty:.0f})，禁止自動市價沖銷，請人工處理！"
                                        )
                                        continue
                                    close_side = "SELL" if pq > 0 else "BUY"
                                    add_recent_log(
                                        f"⚠️ 【淨部位智能沖銷】{pc_local} (conId={pc_con_id}) 體制轉為 {asset_regime}，"
                                        f"撤銷該合約掛單並以原合約送出市價 {close_side} {abs(pq):.0f} 平倉！"
                                    )
                                    for ot in list(engine.ib.openTrades()):
                                        ot_cid_con = int(getattr(ot.contract, "conId", 0) or 0)
                                        con_match = (pc_con_id > 0 and ot_cid_con == pc_con_id) or (
                                            pc_con_id == 0 and (ot.contract.symbol == sym_clean or f"/{ot.contract.symbol}" == sym)
                                        )
                                        order_cid = getattr(ot.order, "clientId", None)
                                        cid_ok = (engine.client_id == 0 or order_cid is None or order_cid == engine.client_id)
                                        if con_match and cid_ok and ot.orderStatus.status in ("Submitted", "PreSubmitted"):
                                            engine.ib.cancelOrder(ot.order)
                                    safe_sleep(0.5, engine)
                                    c_close = prepare_position_contract_for_order(engine, pc, cfg)
                                    close_order = MarketOrder(close_side, abs(pq), tif="DAY")
                                    engine.ib.placeOrder(c_close, close_order)
                                    add_recent_log(
                                        f"✅ {pc_local} 原合約平倉單已送出 ({close_side} {abs(pq):.0f}, Order ID {close_order.orderId})。"
                                    )
                                last_order_times[sym] = now
                                last_close_times[sym] = now
                                last_netting_times[sym] = now
                            # 只要該標的仍有在倉部位（無論順勢續抱或剛處理完沖銷/異常鎖定），絕不進入新開倉邏輯
                            continue

                        # === 以下僅針對新開倉 (curr_pos == 0) 執行嚴格濾網 ===
                        # 0. 標的池收斂開關 (v1.25.0)：暫停高摩擦/顯著負期望標的開新倉，但在倉部位仍受上方淨部位沖銷與保本停損保護
                        if not is_symbol_enabled_for_new_entries(sym, cfg):
                            continue

                        # 0.5 美股現貨正規交易時段對齊 (v1.26.0 America/New_York 09:30-16:00，自動處理冬令/夏令切換)
                        if (cfg.get("is_index") or cfg.get("sec") == "STK") and not is_us_equity_cash_rth(now):
                            continue

                        # 0.6 美股指數期貨與美股現貨/ETF 開盤前 10 分鐘靜默期保護 (美東 09:30-09:40)
                        if (cfg.get("is_index") or cfg.get("sec") == "STK") and quiet_period:
                            add_recent_log(f"⏳ 美股開盤前 10 分鐘靜默期 (美東 09:30-09:40)，暫停 {sym} 開倉以規避流動性衝擊與滑價。")
                            continue

                        # 0.7 每週三 EIA 原油庫存數據保護窗 (美東週三 10:15-11:15，僅針對 /MCL 新開倉)
                        if sym == "/MCL" and is_eia_inventory_window(now):
                            add_recent_log("⏳ 進入每週三 EIA 原油庫存數據保護窗 (美東 10:15-11:15)，暫停 /MCL 新開倉以規避雙向掃損。")
                            continue

                        # 1. 全品種 15M ADX >= 20 震盪濾網 (阻斷無趨勢反覆洗盤失血)
                        if eff_adx < ADX_MIN_THRESHOLD:
                            add_recent_log(f"⚠️ {sym} 15M ADX ({eff_adx:.1f}) < {ADX_MIN_THRESHOLD}，處於無趨勢震盪區間，禁止新開倉！")
                            continue

                        # 2. 週末休市前夕禁開新倉保護窗 (美東週五 14:00 起至週六 05:00 TST)，防止抱倉承受 48 小時週末跳空風險
                        if is_weekend_entry_cutoff(now):
                            add_recent_log(f"⏳ 進入週末收盤前保護窗 (美東週五 14:00 起)，禁止 {sym} 開立新倉以規避週末跳空風險。")
                            continue

                        # 3. 美股現股/ETF (TLT) 收盤前 60 分鐘禁開新倉 (美東 15:00-16:00)，杜絕隔夜裸倉跳空
                        if cfg.get("sec") == "STK" and is_equity_close_cutoff(now):
                            add_recent_log(f"⏳ {sym} 進入美股收盤前 60 分鐘保護窗 (美東 15:00-16:00)，禁止新開現股倉以避免隔夜跳空。")
                            continue

                        # 4. 分時段配額上限檢查 (Session-Aware Quota)
                        session_quota = cfg.get("session_quotas", {}).get(sess_code, 3)
                        if session_trades_counter.get(sym, 0) >= session_quota:
                            add_recent_log(f"⏸️ {sym} 已達當前時段【{sess_name}】開倉上限 ({session_quota} 次)，啟動時段頻率節流。")
                            continue

                        # 5. 雙重冷卻時間檢查 (平倉冷卻鎖 + 下單冷卻期，不受陳舊未成交單撤單重置影響)
                        in_cd, cd_reason, cd_rem = is_in_entry_cooldown(
                            sym, now, last_order_times, last_close_times, COOLDOWN_SECONDS
                        )
                        if in_cd:
                            if cd_reason == "post_close" and iterations % 15 == 1:
                                add_recent_log(
                                    f"🧊 {sym} 處於平倉冷卻鎖定中 (剩餘 {cd_rem / 60.0:.1f} 分鐘)，阻擋報復性反覆進場。"
                                )
                            continue

                        # Case 5: curr_pos == 0 (無持倉淨敞口)，若已在活動委託名單中則不重複下單
                        if sym in active_symbols or sym_clean in active_symbols:
                            continue

                        # 模型 2：美股三大指數期貨 (/MES, /MNQ, /M2K) 組合總 Beta 敞口約束
                        if cfg.get("is_index"):
                            total_same_dir_index_qty = 0.0
                            for idx_sym in ["/MES", "/MNQ", "/M2K"]:
                                pos_val = pos_dict.get(idx_sym, 0.0) or pos_dict.get(idx_sym.replace("/", ""), 0.0)
                                if (action == "BUY" and pos_val > 0) or (action == "SELL" and pos_val < 0):
                                    total_same_dir_index_qty += abs(pos_val)

                            if total_same_dir_index_qty >= MAX_TOTAL_INDEX_CONTRACTS:
                                add_recent_log(f"🛡️ 【組合 Beta 風控約束】美股三大指數同向持倉已達 {total_same_dir_index_qty:.0f} 口 (上限 {MAX_TOTAL_INDEX_CONTRACTS} 口)，暫停 {sym} 開立同向新單！")
                                continue

                        # 抓取 TWS 即時或延遲市場現價 (防禦性過濾 Bad-Tick)
                        c = engine.make_contract(sym, cfg["sec"])
                        t = engine.ib.reqMktData(c)
                        safe_sleep(0.8, engine)
                        ref_p = regime_info.get("price", cfg["default_price"])
                        max_dev = 0.02 if any(k in sym for k in ["EUR", "M6E", "JPY", "M6J", "MJY"]) else (0.03 if "TLT" in sym else 0.15)
                        curr_mkt = extract_safe_market_price(t, ref_price=ref_p, max_deviation_pct=max_dev)
                        if not curr_mkt:
                            curr_mkt = ref_p

                        if not curr_mkt or curr_mkt <= 0:
                            continue

                        # 依 14 期 Wilder ATR 與 ADX 動態計算進場緩衝、停損與停利空間 (Improvement 2)
                        dec = cfg["dec"]
                        k1_base, k2, k3 = cfg["k1"], cfg["k2"], cfg["k3"]
                        min_sl = cfg["min_sl"]

                        # 模型 3：自適應 ADX 進場因子與超強單邊雙模突破 (Dual-Mode Entry)
                        asset_adx = regime_info.get("adx", 25.0)
                        ema_val = regime_info.get("ema50", curr_mkt)
                        is_super_momentum = (asset_adx >= 32.0 and abs(curr_mkt - ema_val) >= 1.0 * atr_val) or (sym == "/MNQ" and current_mnq_adx >= 32.0)

                        if is_super_momentum:
                            # 超強單邊噴發/破位：啟動動態突破雙模，壓縮進場緩衝至 0.15 ATR，激進跟隨避免踏空
                            eff_k1 = 0.15
                            k1_tag = f"🔥 超強單邊動態突破 (ADX {asset_adx:.1f}, k1=0.15)"
                        elif asset_adx >= 30.0:
                            eff_k1 = max(0.20, round(k1_base * 0.50, 2))
                            k1_tag = f"⚡ 強動量貼緊 (ADX {asset_adx:.1f} >= 30, k1={eff_k1})"
                        elif asset_adx <= 20.0:
                            eff_k1 = min(0.90, round(k1_base * 1.35, 2))
                            k1_tag = f"弱震盪深幅 (ADX {asset_adx:.1f} <= 20, k1={eff_k1})"
                        else:
                            eff_k1 = k1_base
                            k1_tag = f"常態體制 (ADX {asset_adx:.1f}, k1={eff_k1})"

                        buffer_dist = round(eff_k1 * atr_val, dec)
                        sl_dist = round(max(k2 * atr_val, min_sl), dec)
                        tp_dist = round(max(k3 * atr_val, min_sl * 1.5), dec)

                        # 模型 1：波動度平價動態定規模 (Risk Parity Volatility Sizing) 結合市場隱含風控乘數
                        eff_risk_budget = TARGET_DOLLAR_RISK * risk_multiplier
                        order_qty = compute_volatility_sized_quantity(sym, cfg, atr_val, eff_risk_budget)

                        tick_size = cfg.get("tick", 0.01)

                        def _to_tick(val: float) -> float:
                            if tick_size <= 0:
                                return round(val, dec)
                            return round(round(val / tick_size) * tick_size, dec)

                        if action == "BUY":
                            raw_entry = curr_mkt - buffer_dist
                            entry_p = _to_tick(raw_entry)
                            sl_p = _to_tick(entry_p - sl_dist)
                            tp_p = _to_tick(entry_p + tp_dist)
                            action_desc = "回調做多 (BULL / 50EMA+遲滯帶上方)" if asset_regime == "BULL" else "宏觀偏多做多 (NEUTRAL 震盪)"
                        else:  # SELL
                            raw_entry = curr_mkt + buffer_dist
                            entry_p = _to_tick(raw_entry)
                            sl_p = _to_tick(entry_p + sl_dist)
                            tp_p = _to_tick(entry_p - tp_dist)
                            action_desc = "反彈做空 (BEAR / 50EMA-遲滯帶下方)" if asset_regime == "BEAR" else "宏觀偏空做空 (NEUTRAL 震盪)"

                        add_recent_log(
                            f"🎯 [{cfg['name']}] {action} 策略啟動 | 規模: {order_qty} 單位 | 體制: {asset_regime} (ATR: {atr_val}, {k1_tag}) | {action_desc} | "
                            f"現價 {curr_mkt:.{dec}f} -> 限價 {entry_p:.{dec}f} (SL {sl_p:.{dec}f}, TP {tp_p:.{dec}f})"
                        )

                        res = engine.place_bracket_order(sym, action, order_qty, entry_p, sl_p, tp_p, cfg["sec"])
                        if res.get("success"):
                            last_order_times[sym] = now
                            session_trades_counter[sym] = session_trades_counter.get(sym, 0) + 1
                            daily_trades_counter[sym] = daily_trades_counter.get(sym, 0) + 1
                            add_recent_log(f"✅ {sym} ({cfg['name']}) 括號單發送成功: {action} {order_qty} 單位 @ {entry_p:.{dec}f} (Order ID {res.get('parent_id')}, 時段第 {session_trades_counter[sym]}/{session_quota} 次, 今日累計 {daily_trades_counter[sym]} 次)")

            # 7. 更新 daemon_status.json
            status_data = {
                "is_running": True,
                "pid": os.getpid(),
                "started_at": daemon_boot_time,
                "last_heartbeat": get_taipei_timestamp(),
                "tws_connected": is_connected,
                "account_id": account_id,
                "net_liquidation": net_liq,
                "iterations_count": iterations,
                "open_trades_count": open_trades_count,
                "today_realized_pnl": today_realized,
                "circuit_breaker_triggered": circuit_breaker_active,
                "sentiment_score": current_sentiment.get("sentiment_score", 0.0),
                "market_implied_score": current_sentiment.get("market_implied_score", 0.0),
                "regime_label": current_sentiment.get("regime_label", "中性觀望"),
                "implied_regime": current_sentiment.get("implied_regime", "中性平衡"),
                "risk_multiplier": risk_multiplier,
                "mnq_adx": round(current_mnq_adx, 2),
                "current_session": sess_name,
                "current_session_code": sess_code,
                "session_trades_counter": dict(session_trades_counter),
                "daily_trades_counter": dict(daily_trades_counter),
                "last_daily_report_date": last_daily_report_date,
                "is_quiet_period": is_session_open_quiet_period(now),
                "is_us_equity_cash_rth": is_us_equity_cash_rth(now),
                "is_eia_window": is_eia_inventory_window(now),
                "post_close_cooldown_symbols": {
                    k: round(max(0.0, COOLDOWN_SECONDS - (now - v).total_seconds()) / 60.0, 1)
                    for k, v in last_close_times.items()
                    if 0 <= (now - v).total_seconds() <= COOLDOWN_SECONDS
                },
                "asset_regimes": cached_regimes,
                "recent_logs": recent_logs[-10:]
            }
            update_status_file(status_data)

            if run_once:
                add_recent_log("單次測試模式結束 (--once)")
                break

            # 睡眠等待下一個輪詢循環 (優先透過 asyncio event loop safe_sleep)
            safe_sleep(interval_sec, engine)

        except (ConnectionError, OSError) as conn_err:
            add_recent_log(f"⚠️ 偵測到 TWS 通訊中斷 ({conn_err})，進程進入等待重連模式 (20秒後重試)...")
            logger.warning(f"TWS 通訊中斷: {conn_err}，將於 20 秒後嘗試重連...")
            try:
                engine.disconnect()
            except Exception:
                pass
            update_status_file({
                "is_running": True,
                "pid": os.getpid(),
                "last_heartbeat": get_taipei_timestamp(),
                "tws_connected": False,
                "circuit_breaker_triggered": circuit_breaker_active,
                "recent_logs": recent_logs[-10:]
            })
            if run_once:
                break
            time.sleep(20)
            continue
        except KeyboardInterrupt:
            logger.info("使用者中斷，正在關閉守護進程...")
            break
        except Exception as err:
            logger.error(f"守護進程主循環遭遇非致命例外: {err}", exc_info=True)
            if run_once:
                break
            time.sleep(interval_sec)
            continue

    # 標記狀態為停止 (保留體制快照與日誌)
    logger.info("正在退出守護進程並更新狀態檔案...")
    if "status_data" in locals() and isinstance(status_data, dict):
        status_data["is_running"] = False
        status_data["pid"] = None
        status_data["last_heartbeat"] = get_taipei_timestamp()
        status_data["tws_connected"] = False
        update_status_file(status_data)
    else:
        update_status_file({
            "is_running": False,
            "pid": None,
            "last_heartbeat": get_taipei_timestamp(),
            "tws_connected": False,
            "circuit_breaker_triggered": circuit_breaker_active,
            "recent_logs": recent_logs[-10:]
        })
    try:
        engine.disconnect()
    except Exception:
        pass
    logger.info("守護進程已安全離線。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Personal Quant Firm 自動交易守護進程")
    parser.add_argument("--once", action="store_true", help="執行單一循環後退出 (用於測試或定時任務)")
    parser.add_argument("--interval", type=int, default=20, help="輪詢間隔秒數 (預設 20 秒)")
    parser.add_argument("--port", type=int, default=7497, help="TWS / Gateway Socket 端口 (預設 7497)")
    args = parser.parse_args()

    run_daemon(interval_sec=args.interval, run_once=args.once, port=args.port)
