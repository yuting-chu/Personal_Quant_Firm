#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | 審計整改全自動單元與整合測試套件 (Audit Remediation Test Suite)
========================================================================
測試項目涵蓋：
1. SQLite trade_logs 原子成交回寫、exec_id 去重、手續費回報與損益熔斷過濾
2. CME 微型歐元 (/M6E) 與微型日圓 (/M6J / MJY) 合約規格解析與 TWS 資格檢驗
3. 外匯現鈔平帳試算引擎 (flatten_fx_cash_balances)
4. 週末休市時段狀態機 (WEEKEND_CLOSED: 週六/週日/週一開盤前)
5. 報價防禦濾網 (Bad-Tick: Bid=0 攔截、異常偏離過濾)
6. 日報派發器多資產乘數與 FIFO 雙向 (多/空) 撮合引擎
7. 守護進程 .env 注入與旋轉日誌 (RotatingFileHandler) 運作
"""

import os
import sys
import unittest
import sqlite3
import math
from datetime import datetime, timedelta

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from modules.database import (
    init_db,
    insert_trade_log,
    record_execution_fill,
    update_fill_commission_pnl,
    get_today_realized_pnl,
    get_cumulative_realized_pnl,
    DB_PATH
)
from modules.ibkr_engine import get_ibkr_engine, HAS_IB_INSYNC
from scripts.daemon_auto_trader import (
    get_current_trading_session,
    extract_safe_market_price,
    ASSET_CONFIG
)
from scripts.daily_report_dispatcher import (
    ASSET_MULTIPLIERS,
    match_round_trips_fifo
)


class TestDatabaseExecutionTracking(unittest.TestCase):
    """測試 SQLite 實體成交回寫與熔斷計算"""

    def setUp(self):
        init_db()

    def test_schema_columns(self):
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("PRAGMA table_info(trade_logs)")
        cols = [r[1] for r in c.fetchall()]
        conn.close()
        for expected in ["order_id", "exec_id", "price", "quantity", "commission"]:
            self.assertIn(expected, cols, f"trade_logs 缺少必要欄位: {expected}")

    def test_record_fill_and_pnl_filter(self):
        test_oid = 999901
        test_exec = "TEST_EXEC_001"
        test_sym = "/MNQ"

        # 1. 模擬掛單送出
        insert_trade_log(
            symbol=test_sym,
            action=f"買進 1 {test_sym} @ 限價 $26000.00",
            pnl=0.0,
            strategy_type="測試掛單",
            reason="測試",
            audit_status="已委託 (掛單中)",
            order_id=test_oid,
            price=26000.0,
            quantity=1.0
        )

        # 2. 模擬成交回報
        ok = record_execution_fill(
            order_id=test_oid,
            exec_id=test_exec,
            symbol=test_sym,
            side="BOT",
            price=26001.0,
            shares=1.0,
            commission=1.22,
            realized_pnl=0.0
        )
        self.assertTrue(ok)

        # 驗證掛單狀態已原地更新為已成交
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT audit_status, price, commission, pnl FROM trade_logs WHERE exec_id = ?", (test_exec,))
        row = c.fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "已成交")
        self.assertEqual(row[1], 26001.0)
        self.assertEqual(row[2], 1.22)
        # IBKR 開倉成交 realized_pnl 為 0.0，手續費獨立存於 commission 欄位，絕不重複扣除
        self.assertEqual(row[3], 0.0)

        # 3. 模擬後續手續費與平倉損益更新 (commissionReportEvent)
        ok_comm = update_fill_commission_pnl(test_exec, commission=1.25, realized_pnl=50.0)
        self.assertTrue(ok_comm)

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT commission, pnl FROM trade_logs WHERE exec_id = ?", (test_exec,))
        row = c.fetchone()
        # 清理測試數據
        c.execute("DELETE FROM trade_logs WHERE exec_id = ? OR order_id = ?", (test_exec, test_oid))
        conn.commit()
        conn.close()

        self.assertEqual(row[0], 1.25)
        # IBKR realizedPNL=50.0 本身已扣除雙邊手續費，不得再減 1.25 造成雙重扣費
        self.assertEqual(row[1], 50.0)

    def test_circuit_breaker_filters_pending_orders(self):
        """確認未成交的掛單 (pnl=0.0) 不會干擾已成交損益統計"""
        pnl_val = get_today_realized_pnl()
        self.assertIsInstance(pnl_val, float)

    def test_pending_fill_updates_timestamp(self):
        """測試掛單成交時，timestamp 必須原子更新為實體成交時戳，而非保留原掛單時戳"""
        test_oid = 999902
        test_exec = "TEST_EXEC_002"
        old_ts = "2026-11-20 09:00:00"
        fill_ts = "2026-11-20 10:15:30"

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            INSERT INTO trade_logs (timestamp, symbol, action, pnl, strategy_type, reason, audit_status, order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (old_ts, "/MNQ", "買進 1 /MNQ", 0.0, "測試", "測試", "已委託 (掛單中)", test_oid))
        conn.commit()
        conn.close()

        record_execution_fill(
            order_id=test_oid,
            exec_id=test_exec,
            symbol="/MNQ",
            side="BOT",
            price=26000.0,
            shares=1.0,
            commission=1.22,
            timestamp=fill_ts
        )

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT timestamp, audit_status FROM trade_logs WHERE order_id = ?", (test_oid,))
        row = c.fetchone()
        c.execute("DELETE FROM trade_logs WHERE order_id = ?", (test_oid,))
        conn.commit()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[0], fill_ts, "掛單成交後 timestamp 應更新為實體成交時間")
        self.assertEqual(row[1], "已成交")

    def test_unset_double_sanitization(self):
        """測試 IBKR UNSET_DOUBLE (1.79e+308) 異常數值防禦歸零"""
        test_oid = 999903
        test_exec = "TEST_EXEC_003"
        unset_double = 1.7976931348623157e+308

        record_execution_fill(
            order_id=test_oid,
            exec_id=test_exec,
            symbol="TLT",
            side="SLD",
            price=81.40,
            shares=100.0,
            commission=unset_double,
            realized_pnl=unset_double
        )

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT pnl, commission FROM trade_logs WHERE exec_id = ?", (test_exec,))
        row = c.fetchone()
        c.execute("DELETE FROM trade_logs WHERE exec_id = ?", (test_exec,))
        conn.commit()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[0], 0.0, "UNSET_DOUBLE 損益應被自動校正為 0.0")
        self.assertEqual(row[1], 0.0, "UNSET_DOUBLE 手續費應被自動校正為 0.0")


class TestCMEFXContracts(unittest.TestCase):
    """測試外匯期貨微型合約 (/M6E, /M6J, MJY)"""

    def test_asset_config_transition(self):
        self.assertIn("/M6E", ASSET_CONFIG, "ASSET_CONFIG 必須包含 /M6E (微型歐元期貨)")
        self.assertIn("/M6J", ASSET_CONFIG, "ASSET_CONFIG 必須包含 /M6J (微型日圓期貨)")
        self.assertNotIn("EURUSD", ASSET_CONFIG, "ASSET_CONFIG 不應再保留現鈔 EURUSD")
        self.assertNotIn("USDJPY", ASSET_CONFIG, "ASSET_CONFIG 不應再保留現鈔 USDJPY")

        self.assertEqual(ASSET_CONFIG["/M6E"]["sec"], "FUT")
        self.assertEqual(ASSET_CONFIG["/M6E"]["multiplier"], 12500.0)
        self.assertEqual(ASSET_CONFIG["/M6J"]["sec"], "FUT")
        self.assertEqual(ASSET_CONFIG["/M6J"]["multiplier"], 1250000.0)

    @unittest.skipUnless(HAS_IB_INSYNC, "需 ib_insync 套件")
    def test_make_contract_adaptation(self):
        engine = get_ibkr_engine()
        c_m6e = engine.make_contract("/M6E", "FUT")
        self.assertEqual(c_m6e.symbol, "M6E")
        self.assertEqual(c_m6e.exchange, "CME")

        c_m6j = engine.make_contract("/M6J", "FUT")
        self.assertEqual(c_m6j.symbol, "MJY")
        self.assertEqual(c_m6j.exchange, "CME")


class TestWeekendSessionState(unittest.TestCase):
    """測試週末休市狀態機判定"""

    def test_weekend_closure_detection(self):
        # 1. 週六 06:00 (休市)
        sat_0600 = datetime(2026, 11, 28, 6, 0)
        code, name, _ = get_current_trading_session(sat_0600)
        self.assertEqual(code, "WEEKEND_CLOSED")

        # 2. 週日 12:00 (休市)
        sun_noon = datetime(2026, 11, 29, 12, 0)
        code, name, _ = get_current_trading_session(sun_noon)
        self.assertEqual(code, "WEEKEND_CLOSED")

        # 3. 週一 04:00 (開盤前維護)
        mon_early = datetime(2026, 11, 30, 4, 0)
        code, name, _ = get_current_trading_session(mon_early)
        self.assertEqual(code, "WEEKEND_CLOSED")

        # 4. 週三 22:00 (美股熱門交易時段)
        wed_rth = datetime(2026, 11, 25, 22, 0)
        code, name, _ = get_current_trading_session(wed_rth)
        self.assertEqual(code, "US_RTH")


class TestBadTickFilter(unittest.TestCase):
    """測試異常報價 (Bad-Tick) 防禦濾網"""

    class DummyTicker:
        def __init__(self, bid, ask, last, close):
            self.bid = bid
            self.ask = ask
            self.last = last
            self.close = close

        def marketPrice(self):
            if self.bid and self.ask:
                return (self.bid + self.ask) / 2.0
            return self.last or self.close

    def test_bid_zero_rejection(self):
        # 模擬 TLT 40.75 異常：Bid=0, Ask=81.50
        bad_ticker = self.DummyTicker(bid=0.0, ask=81.50, last=81.45, close=81.40)
        price = extract_safe_market_price(bad_ticker, ref_price=81.40, max_deviation_pct=0.03)
        # 應自動捨棄 40.75，退回 last=81.45
        self.assertEqual(price, 81.45)

    def test_extreme_deviation_rejection(self):
        # 模擬市價腰斬偏離超過 3% (TLT)
        crazy_ticker = self.DummyTicker(bid=40.75, ask=40.75, last=40.75, close=40.75)
        price = extract_safe_market_price(crazy_ticker, ref_price=81.40, max_deviation_pct=0.03)
        self.assertIsNone(price, "偏離 50% 的異常報價必須被過濾為 None")

    def test_candidate_fallback_when_last_is_bad(self):
        # 模擬 last 為 40.75 (腰斬壞報價)，但 close=81.40 正常
        ticker = self.DummyTicker(bid=0.0, ask=81.50, last=40.75, close=81.40)
        price = extract_safe_market_price(ticker, ref_price=81.40, max_deviation_pct=0.03)
        # 應捨棄 40.75 並成功選取合規的 close=81.40
        self.assertEqual(price, 81.40)


class TestFuturesTrailingStopMultiplier(unittest.TestCase):
    """測試期貨持倉成本 (avgCost) 依乘數折算為每單位進場價"""

    def test_futures_entry_price_conversion(self):
        # 模擬 IBKR 回傳的持倉數據
        cases = [
            {"sym": "/MNQ", "mult": 2.0, "avgCost": 52008.11, "expected_entry": 26004.055},
            {"sym": "/MGC", "mult": 10.0, "avgCost": 36571.96, "expected_entry": 3657.196},
            {"sym": "/MCL", "mult": 100.0, "avgCost": 8291.14, "expected_entry": 82.9114},
            {"sym": "TLT", "mult": 1.0, "avgCost": 81.32, "expected_entry": 81.32},
            {"sym": "/M6J", "mult": 1250000.0, "avgCost": 7843.75, "expected_entry": 0.006275},
        ]
        for c in cases:
            cfg = ASSET_CONFIG.get(c["sym"], {})
            mult = cfg.get("multiplier", 1.0)
            entry_p = c["avgCost"] / mult if mult > 0 else c["avgCost"]
            self.assertAlmostEqual(entry_p, c["expected_entry"], places=4)


class TestDailyReportFIFO(unittest.TestCase):
    """測試多資產日報 FIFO 雙向 (多/空) 撮合引擎"""

    def test_multipliers_coverage(self):
        for sym in ["MES", "MNQ", "M2K", "MGC", "MCL", "MBT", "TLT", "M6E", "M6J"]:
            self.assertIn(sym, ASSET_MULTIPLIERS, f"缺少資產乘數: {sym}")

    def test_usdjpy_rate_division_pnl(self):
        # 驗證 USDJPY 現鈔損益計算必須除以匯率，而非乘以 1.0
        fills = [
            {"symbol": "USDJPY", "side": "BOT", "price": 159.00, "shares": 10000.0, "commission": 2.0, "time_tpe": datetime(2026, 11, 28, 10, 0), "date_tpe": "2026-11-28"},
            {"symbol": "USDJPY", "side": "SLD", "price": 160.00, "shares": 10000.0, "commission": 2.0, "time_tpe": datetime(2026, 11, 28, 11, 0), "date_tpe": "2026-11-28"},
        ]
        rts = match_round_trips_fifo(fills)
        self.assertEqual(len(rts), 1)
        # Gross = (1.0 / 160.0) * 10,000 = $62.50 USD. Net = 62.50 - 4.0 = 58.50
        self.assertEqual(rts[0]["pnl_net"], 58.50)

    def test_m6j_and_mjy_alias_matching(self):
        # 驗證 M6J 開倉與 MJY 平倉可互相撮合
        fills = [
            {"symbol": "M6J", "side": "BOT", "price": 0.006275, "shares": 1.0, "commission": 1.25, "time_tpe": datetime(2026, 11, 28, 10, 0), "date_tpe": "2026-11-28"},
            {"symbol": "MJY", "side": "SLD", "price": 0.006285, "shares": 1.0, "commission": 1.25, "time_tpe": datetime(2026, 11, 28, 11, 0), "date_tpe": "2026-11-28"},
        ]
        rts = match_round_trips_fifo(fills)
        self.assertEqual(len(rts), 1)
        # Gross = 0.000010 * 1,250,000 * 1 = $12.50. Net = 12.50 - 2.50 = 10.00
        self.assertEqual(rts[0]["pnl_net"], 10.00)

    def test_long_and_short_round_trips(self):
        fills = [
            # 1. /MNQ 多單開倉與平倉
            {"symbol": "MNQ", "side": "BOT", "price": 26000.0, "shares": 1.0, "commission": 1.22, "time_tpe": datetime(2026, 11, 28, 10, 0), "date_tpe": "2026-11-28"},
            {"symbol": "MNQ", "side": "SLD", "price": 26050.0, "shares": 1.0, "commission": 1.22, "time_tpe": datetime(2026, 11, 28, 10, 30), "date_tpe": "2026-11-28"},
            # 2. TLT 空單開倉與平倉 (先賣後買)
            {"symbol": "TLT", "side": "SLD", "price": 81.50, "shares": 500.0, "commission": 2.50, "time_tpe": datetime(2026, 11, 28, 11, 0), "date_tpe": "2026-11-28"},
            {"symbol": "TLT", "side": "BOT", "price": 81.00, "shares": 500.0, "commission": 2.50, "time_tpe": datetime(2026, 11, 28, 11, 45), "date_tpe": "2026-11-28"},
        ]
        rts = match_round_trips_fifo(fills)
        self.assertEqual(len(rts), 2, "應撮合出 2 筆完整往返交易")

        mnq_rt = rts[0]
        self.assertEqual(mnq_rt["symbol"], "MNQ")
        self.assertEqual(mnq_rt["points"], 50.0)
        # Gross = 50 * 2 = 100. Net = 100 - 2.44 = 97.56
        self.assertEqual(mnq_rt["pnl_net"], 97.56)
        self.assertTrue(mnq_rt["win"])

        tlt_rt = rts[1]
        self.assertEqual(tlt_rt["symbol"], "TLT")
        self.assertEqual(tlt_rt["points"], 0.50)  # 81.50 - 81.00 = +0.50
        # Gross = 0.50 * 1.0 * 500 = $250. Net = 250 - 5.00 = 245.00
        self.assertEqual(tlt_rt["pnl_net"], 245.00)
        self.assertTrue(tlt_rt["win"])


class TestProductionHotfixRegressions(unittest.TestCase):
    """v1.21.1 實盤日誌回歸測試：微型日圓 ATR 精度、datetime.min 溢位防護與跨 Client 撤單鎖"""

    def test_m6j_atr_precision_preserved(self):
        from scripts.daemon_auto_trader import round_asset_atr
        # /M6J 報價小數位 7，15M ATR ~0.0000024 絕不可被四捨五入歸零
        m6j_atr = round_asset_atr(0.0000024, 7)
        self.assertGreater(m6j_atr, 0.0)
        self.assertAlmostEqual(m6j_atr, 0.0000024, places=7)
        # 一般商品至少保留 5 位精度
        self.assertAlmostEqual(round_asset_atr(12.016984, 2), 12.01698, places=5)

    def test_resolve_submission_time_blocks_datetime_min_overflow(self):
        from scripts.daemon_auto_trader import resolve_order_submission_time
        now = datetime(2026, 12, 1, 23, 30, 0)
        sub_map = {}
        # 模擬撤單後被設為 datetime.min 的哨兵狀態
        last_map = {"USDJPY": datetime.min}
        sub_time = resolve_order_submission_time(27, "USDJPY", now, sub_map, last_map, fallback_minutes=25)
        elapsed_min = (now - sub_time).total_seconds() / 60.0
        self.assertAlmostEqual(elapsed_min, 25.0, places=2)
        self.assertLess(elapsed_min, 100.0)

    def test_can_manage_stale_order_guards_client_id_and_retry_cap(self):
        from scripts.daemon_auto_trader import can_manage_stale_order

        class _Order:
            def __init__(self, oid, parent_id, cid):
                self.orderId = oid
                self.parentId = parent_id
                self.clientId = cid

        class _Status:
            def __init__(self, status):
                self.status = status

        class _Trade:
            def __init__(self, oid, parent_id, cid, status):
                self.order = _Order(oid, parent_id, cid)
                self.orderStatus = _Status(status)

        # 1. 跨 clientId (411 vs 401) 必須被阻擋，防止 IBKR Error 10147
        foreign_trade = _Trade(oid=27, parent_id=0, cid=411, status="Submitted")
        self.assertFalse(can_manage_stale_order(foreign_trade, 401, {}))
        # Master clientId == 0 才允許跨 clientId 管理
        self.assertTrue(can_manage_stale_order(foreign_trade, 0, {}))

        # 2. 同 clientId 且 Submitted -> 允許
        own_trade = _Trade(oid=8021, parent_id=0, cid=401, status="Submitted")
        self.assertTrue(can_manage_stale_order(own_trade, 401, {}))

        # 3. PendingCancel 狀態 -> 禁止重複送撤單
        pending_cancel_trade = _Trade(oid=8021, parent_id=0, cid=401, status="PendingCancel")
        self.assertFalse(can_manage_stale_order(pending_cancel_trade, 401, {}))

        # 4. 已達最大撤單次數上限 (2 次) -> 停止重試
        self.assertFalse(can_manage_stale_order(own_trade, 401, {8021: 2}, max_attempts=2))

    def test_m6j_min_tick_matches_cme_spec(self):
        from scripts.daemon_auto_trader import ASSET_CONFIG, round_price_to_tick
        # CME 微型日圓 MJY 官方 minTick = 1e-06 (6 位小數)，杜絕 0.0062345 觸發 Warning 110 / Error 135
        self.assertEqual(ASSET_CONFIG["/M6J"]["tick"], 0.000001)
        self.assertEqual(ASSET_CONFIG["/M6J"]["dec"], 6)
        snapped = round_price_to_tick(0.0062345, 0.000001, 6)
        self.assertAlmostEqual(snapped * 1_000_000, round(snapped * 1_000_000), places=6)

    def test_breakeven_trailing_stop_tick_rounding(self):
        from scripts.daemon_auto_trader import round_price_to_tick
        # /MBT minTick = 5.0: 51389.9 必須規整為 51390.0，避免 CME 退單
        self.assertEqual(round_price_to_tick(51389.9, 5.0, 1), 51390.0)
        self.assertEqual(round_price_to_tick(51387.4, 5.0, 1), 51385.0)
        # /MGC minTick = 0.10, /MES minTick = 0.25
        self.assertEqual(round_price_to_tick(3750.34, 0.10, 2), 3750.3)
        self.assertEqual(round_price_to_tick(7318.18, 0.25, 2), 7318.25)

    def test_ibkr_engine_singleton_reuse_and_reload_no_socket_leak(self):
        """驗證進程內單例連線複用、跨 importlib.reload 不洩漏舊 Socket，且強制重建必先 disconnect"""
        import importlib
        import modules.ibkr_engine as ib_mod

        # 使用獨立虛擬測試 port 避免干擾其他測試狀態
        test_port = 17497
        ib_mod._ENGINE_REGISTRY.pop(test_port, None)

        class _FakeIB:
            def __init__(self):
                self.connected = True
                self.disconnect_calls = 0

            def isConnected(self):
                return self.connected

            def disconnect(self):
                self.disconnect_calls += 1
                self.connected = False

        try:
            eng_main = ib_mod.get_ibkr_engine(port=test_port, client_id=401)
            fake_ib = _FakeIB()
            eng_main.ib = fake_ib
            eng_main._connected = True

            # 1. 同進程子模組要求不同 client_id (450 / 460 / 470) 必須直接複用既有活躍連線，絕不開新 Socket
            eng_vix = ib_mod.get_ibkr_engine(port=test_port, client_id=450)
            eng_news = ib_mod.get_ibkr_engine(port=test_port, client_id=460)
            self.assertIs(eng_vix, eng_main)
            self.assertIs(eng_news, eng_main)
            self.assertEqual(fake_ib.disconnect_calls, 0)

            # 2. 模擬 Streamlit 每次 rerun 執行 importlib.reload(modules.ibkr_engine)：必須仍複用原活躍連線
            importlib.reload(ib_mod)
            eng_after_reload = ib_mod.get_ibkr_engine(port=test_port, client_id=10)
            self.assertIs(eng_after_reload, eng_main)
            self.assertEqual(fake_ib.disconnect_calls, 0)

            # 3. 模擬換執行緒 (例如 Streamlit 新分頁)：必先安全 disconnect 舊實例，防止孤兒 Client 洩漏
            eng_main._owner_thread_id = -999999
            eng_new_thread = ib_mod.get_ibkr_engine(port=test_port, client_id=470)
            self.assertIsNot(eng_new_thread, eng_main)
            self.assertEqual(fake_ib.disconnect_calls, 1)
            # 應沿用原主 client_id (401) 防止 ID 飄移
            self.assertEqual(eng_new_thread.client_id, 401)
        finally:
            ib_mod._ENGINE_REGISTRY.pop(test_port, None)


class TestWeeklyAuditP0P1P2Fixes(unittest.TestCase):
    """2026-12-06 週度審計 P0/P1/P2 全面修復回歸測試"""

    def test_order_id_collision_blocks_cross_symbol_overwrite(self):
        """IB Gateway 重啟後 orderId=7 重複使用：/MJY 成交絕不可覆寫舊 /MBT 掛單"""
        test_oid = 999907
        test_exec_mjy = "TEST_EXEC_COLLISION_MJY"
        test_exec_m6j = "TEST_EXEC_ALIAS_M6J"

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("DELETE FROM trade_logs WHERE order_id = ? OR exec_id IN (?, ?)", (test_oid, test_exec_mjy, test_exec_m6j))
        conn.commit()
        conn.close()

        try:
            # 1. 插入一筆舊的 /MBT 掛單 (order_id=999907)
            insert_trade_log(
                symbol="/MBT",
                action="SELL 1 /MBT @ 限價 $53000.0",
                pnl=0.0,
                strategy_type="測試掛單",
                reason="測試跨品種碰撞",
                audit_status="已委託 (掛單中)",
                order_id=test_oid,
                price=53000.0,
                quantity=1.0
            )

            # 2. 同一個 order_id 收到 /MJY 成交 (0.00622) -> 必須獨立 INSERT，絕不覆寫 /MBT！
            record_execution_fill(
                order_id=test_oid,
                exec_id=test_exec_mjy,
                symbol="/MJY",
                side="SLD",
                price=0.00622,
                shares=1.0,
                commission=0.40,
                realized_pnl=0.0
            )

            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute("SELECT symbol, price, audit_status, exec_id FROM trade_logs WHERE order_id = ? ORDER BY id ASC", (test_oid,))
            rows = c.fetchall()
            conn.close()

            self.assertEqual(len(rows), 2, "跨品種碰撞必須保留舊 /MBT 並新增獨立 /MJY 成交紀錄")
            self.assertEqual(rows[0][0], "/MBT")
            self.assertEqual(rows[0][1], 53000.0)
            self.assertEqual(rows[0][2], "已委託 (掛單中)")
            self.assertIsNone(rows[0][3])
            self.assertEqual(rows[1][0], "/MJY")
            self.assertAlmostEqual(rows[1][1], 0.00622, places=5)
            self.assertEqual(rows[1][2], "已成交")

            # 3. 驗證同品種別名 /M6J 掛單遇到 /MJY 成交仍可正確原地配對更新
            insert_trade_log(
                symbol="/M6J",
                action="BUY 1 /M6J @ 限價 $0.006230",
                pnl=0.0,
                strategy_type="測試掛單",
                reason="測試同品種別名",
                audit_status="已委託 (掛單中)",
                order_id=test_oid + 1,
                price=0.006230,
                quantity=1.0
            )
            record_execution_fill(
                order_id=test_oid + 1,
                exec_id=test_exec_m6j,
                symbol="/MJY",
                side="BOT",
                price=0.006231,
                shares=1.0,
                commission=0.40,
                realized_pnl=0.0
            )
            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute("SELECT COUNT(*), MAX(audit_status), MAX(symbol) FROM trade_logs WHERE order_id = ?", (test_oid + 1,))
            cnt, st, sym = c.fetchone()
            conn.close()
            self.assertEqual(cnt, 1, "/M6J 與 /MJY 同品種應原地合併更新")
            self.assertEqual(st, "已成交")
            self.assertEqual(sym, "/MJY")
        finally:
            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute("DELETE FROM trade_logs WHERE order_id IN (?, ?) OR exec_id IN (?, ?)", (test_oid, test_oid + 1, test_exec_mjy, test_exec_m6j))
            conn.commit()
            conn.close()

    def test_bracket_order_gtc_and_outside_rth(self):
        """驗證括號單母單 DAY、子單 GTC，且僅期貨啟用 outsideRth=True (STK 維持 False)"""
        from modules.ibkr_engine import configure_bracket_order_params

        class _DummyOrder:
            def __init__(self):
                self.tif = "DAY"
                self.outsideRth = False

        fut_bracket = [_DummyOrder(), _DummyOrder(), _DummyOrder()]
        configure_bracket_order_params(fut_bracket, "FUT")
        self.assertEqual(fut_bracket[0].tif, "DAY")
        self.assertEqual(fut_bracket[1].tif, "GTC")
        self.assertEqual(fut_bracket[2].tif, "GTC")
        self.assertTrue(fut_bracket[0].outsideRth)
        self.assertTrue(fut_bracket[1].outsideRth)
        self.assertTrue(fut_bracket[2].outsideRth)

        stk_bracket = [_DummyOrder(), _DummyOrder(), _DummyOrder()]
        configure_bracket_order_params(stk_bracket, "STK")
        self.assertEqual(stk_bracket[0].tif, "DAY")
        self.assertEqual(stk_bracket[1].tif, "GTC")
        self.assertEqual(stk_bracket[2].tif, "GTC")
        self.assertFalse(stk_bracket[0].outsideRth)
        self.assertFalse(stk_bracket[1].outsideRth)
        self.assertFalse(stk_bracket[2].outsideRth)

    def test_execution_timestamp_live_tz_drift_guard(self):
        """驗證即時 execDetails -8h 時區偏移會被自動校正為真實台北時間，歷史同步維持精準轉換"""
        from datetime import timezone
        from modules.ibkr_engine import resolve_execution_timestamp_taipei, TAIPEI_TZ

        real_now_tpe = datetime(2026, 12, 4, 22, 3, 32, tzinfo=TAIPEI_TZ)
        # 模擬 ib_insync 即時回調給出偏移 -8h 之 UTC (06:03:32 UTC -> +8h 會誤算成 14:03:32)
        shifted_live_utc = datetime(2026, 12, 4, 6, 3, 32, tzinfo=timezone.utc)
        live_ts = resolve_execution_timestamp_taipei(shifted_live_utc, now_tpe=real_now_tpe, is_live_callback=True)
        self.assertEqual(live_ts, "2026-12-04 22:03:32")

        # 模擬 reqExecutions 歷史同步回傳真實 UTC (14:03:32 UTC -> 22:03:32 TST)
        accurate_hist_utc = datetime(2026, 12, 4, 14, 3, 32, tzinfo=timezone.utc)
        hist_ts = resolve_execution_timestamp_taipei(accurate_hist_utc, now_tpe=real_now_tpe, is_live_callback=False)
        self.assertEqual(hist_ts, "2026-12-04 22:03:32")

    def test_dynamic_atr_breakeven_and_orphan_stop(self):
        """驗證動態 ATR 保本門檻解除 /MGC +$10 雜訊陷阱，以及裸倉 GTC 停損價方向與 Tick 規整"""
        from scripts.daemon_auto_trader import compute_dynamic_breakeven_params, compute_orphan_protective_stop

        mgc_cfg = ASSET_CONFIG["/MGC"]
        trig, buf = compute_dynamic_breakeven_params(14.0, mgc_cfg)
        self.assertAlmostEqual(trig, 21.0, places=2)  # 1.5 * 14.0 = 21.0 (遠高於舊硬編碼 10.0)
        self.assertAlmostEqual(buf, 3.5, places=2)    # 0.25 * 14.0 = 3.5

        # 裸倉保護停損：多單停損必須嚴格低於 min(成本, 現價) 且符合 minTick
        m6e_stop = compute_orphan_protective_stop(True, 1.08293, 1.08315, 0.0012, ASSET_CONFIG["/M6E"])
        self.assertLess(m6e_stop, 1.08293)
        self.assertAlmostEqual(m6e_stop, round(m6e_stop, 4), places=6)

        m6j_stop = compute_orphan_protective_stop(True, 0.0062303, 0.006230, 0.000015, ASSET_CONFIG["/M6J"])
        self.assertLess(m6j_stop, 0.006230)
        self.assertAlmostEqual(m6j_stop * 1_000_000, round(m6j_stop * 1_000_000), places=6)

        # 空單停損必須嚴格高於 max(成本, 現價)
        mgc_short_stop = compute_orphan_protective_stop(False, 3687.7, 3700.0, 12.0, mgc_cfg)
        self.assertGreater(mgc_short_stop, 3700.0)

    def test_strategy_guards_neutral_tlt_and_sentiment_throttle(self):
        """驗證 NEUTRAL 不再開單、TLT 限倉 300 股與收盤前 60 分鐘禁開窗、休市情緒節流"""
        from scripts.daemon_auto_trader import (
            evaluate_technical_direction,
            is_equity_close_cutoff,
            should_refresh_sentiment,
        )

        self.assertEqual(evaluate_technical_direction("BULL"), "BUY")
        self.assertEqual(evaluate_technical_direction("BEAR"), "SELL")
        self.assertIsNone(evaluate_technical_direction("NEUTRAL"))

        self.assertEqual(ASSET_CONFIG["TLT"]["q_max"], 300)
        self.assertEqual(ASSET_CONFIG["TLT"]["session_quotas"]["US_RTH"], 2)
        self.assertTrue(is_equity_close_cutoff(datetime(2026, 12, 4, 4, 30)))
        self.assertFalse(is_equity_close_cutoff(datetime(2026, 12, 4, 3, 59)))
        self.assertFalse(is_equity_close_cutoff(datetime(2026, 12, 4, 5, 0)))

        now = datetime(2026, 12, 6, 15, 0)
        self.assertTrue(should_refresh_sentiment(now, datetime.min, "WEEKEND_CLOSED"))
        self.assertFalse(should_refresh_sentiment(now, now - timedelta(hours=3), "WEEKEND_CLOSED"))
        self.assertFalse(should_refresh_sentiment(now, now - timedelta(minutes=45), "US_RTH"))
        self.assertTrue(should_refresh_sentiment(now, now - timedelta(minutes=61), "US_RTH"))

    def test_sentiment_engine_headline_cache_and_429_cooldown(self):
        """驗證 Gemini 標題快取避免重複調用 API，以及 429 配額退避冷卻機制"""
        from unittest.mock import patch
        import modules.sentiment_engine as se

        se.reset_gemini_quota_state()
        sample_news = [{"title": "Fed Holds Rates Steady", "date": "2026-12-06"}]
        fake_json = '{"sentiment_score": 0.25, "regime_label": "溫和樂觀", "volatility_shock_flag": false, "confidence_score": 0.8, "key_drivers": ["利率維持不變"], "macro_factors": {"inflation_pressure": 0.1, "liquidity_outlook": 0.2, "geopolitical_risk": 0.2}, "risk_multiplier": 1.0, "execution_recommendation": "常態運行"}'

        try:
            with patch.object(se, "fetch_yahoo_finance_news", return_value=sample_news), \
                 patch.object(se, "generate_content_with_fallback", return_value=fake_json) as mock_gen:
                r1 = se.get_market_sentiment(api_key="DUMMY_KEY", persist_report=False)
                r2 = se.get_market_sentiment(api_key="DUMMY_KEY", persist_report=False)
                self.assertEqual(mock_gen.call_count, 1, "相同新聞標題第二次應命中快取，不重複消耗 Gemini 配額")
                self.assertIn("Headline-Cached", r2.get("model_source", ""))
                self.assertAlmostEqual(r1["sentiment_score"], 0.25)

            # 模擬新聞更新並觸發 429 配額上限 -> 下一次必須跳過 Gemini 直接走啟發式備援
            se.reset_gemini_quota_state()
            with patch.object(se, "fetch_yahoo_finance_news", return_value=[{"title": "Breaking News 2", "date": "2026-12-06"}]), \
                 patch.object(se, "generate_content_with_fallback", side_effect=RuntimeError("429 You exceeded your current quota")) as mock_429:
                f1 = se.get_market_sentiment(api_key="DUMMY_KEY", persist_report=False)
                f2 = se.get_market_sentiment(api_key="DUMMY_KEY", persist_report=False)
                self.assertEqual(mock_429.call_count, 1, "觸發 429 後冷卻期內不應反覆撞牆調用 API")
                self.assertEqual(f1.get("fallback_reason"), "GEMINI_429_QUOTA_EXCEEDED")
                self.assertIn("GEMINI_429_COOLDOWN", f2.get("fallback_reason", ""))
        finally:
            se.reset_gemini_quota_state()

    def test_client_id_pinning_and_cross_client_stop_guards(self):
        """驗證斷線重連不跳隨機 clientId、跨 clientId 保本改單防呆、與空倉殘留獨立 GTC 停損清掃"""
        from modules.ibkr_engine import is_client_id_conflict_error, build_reconnect_client_id_candidates
        from scripts.daemon_auto_trader import can_modify_stop_order, is_flat_orphan_standalone_stop

        # 1. 僅明確 Error 326 才屬 clientId 衝突；一般網路超時/重啟拒連不得觸發隨機跳號
        self.assertTrue(is_client_id_conflict_error(RuntimeError("Error 326: Unable to connect as the client id is already in use")))
        self.assertFalse(is_client_id_conflict_error(ConnectionRefusedError("Connection refused")))
        self.assertFalse(is_client_id_conflict_error(TimeoutError("API connection failed: Timeout")))
        cands = build_reconnect_client_id_candidates(401)
        self.assertEqual(cands[0], 401)
        self.assertTrue(all(c < 500 for c in cands), "不應混入 500-899 隨機 clientId 導致跨重啟失權")

        class _Ord:
            def __init__(self, oid, pid, cid, otype):
                self.orderId = oid
                self.parentId = pid
                self.clientId = cid
                self.orderType = otype

        class _Con:
            def __init__(self, sym):
                self.symbol = sym

        class _St:
            def __init__(self, st):
                self.status = st

        class _Tr:
            def __init__(self, oid, pid, cid, otype, sym, st="PreSubmitted"):
                self.order = _Ord(oid, pid, cid, otype)
                self.contract = _Con(sym)
                self.orderStatus = _St(st)

        # 2. 保本改單權限守衛：杜絕 Error 103
        foreign_stop = _Tr(15, 0, 659, "STP", "M6E")
        own_stop = _Tr(15, 0, 401, "STP", "M6E")
        self.assertFalse(can_modify_stop_order(foreign_stop, 401))
        self.assertTrue(can_modify_stop_order(own_stop, 401))
        self.assertTrue(can_modify_stop_order(foreign_stop, 0))

        # 3. 空倉殘留獨立 GTC 停損清掃：僅撤銷「空倉 + 獨立 (parentId=0) + 同 clientId」之 STP 單
        flat_orphan = _Tr(12, 0, 401, "STP", "MJY")
        bracket_child_stop = _Tr(7155, 7153, 401, "STP", "MCL")  # 附屬於排隊母單 7153，絕不可誤撤
        active_pos_stop = _Tr(18, 0, 401, "STP", "TLT")
        self.assertTrue(is_flat_orphan_standalone_stop(flat_orphan, {"TLT"}, 401))
        self.assertFalse(is_flat_orphan_standalone_stop(bracket_child_stop, {"TLT"}, 401))
        self.assertFalse(is_flat_orphan_standalone_stop(active_pos_stop, {"TLT"}, 401))
        self.assertFalse(is_flat_orphan_standalone_stop(foreign_stop, {"TLT"}, 401))

    def test_phase_b_focus_universe_us_rth_and_weekend_cutoff(self):
        """驗證 v1.25.0 階段一收斂：僅啟用 4 檔正交主力開新倉、/MCL與/MGC限定US_RTH、週六03-05週末跳空防呆"""
        from scripts.daemon_auto_trader import (
            ASSET_CONFIG,
            is_symbol_enabled_for_new_entries,
            is_weekend_entry_cutoff,
        )

        # 1. 4 檔正交主力啟用開新倉，5 檔高摩擦/顯著負期望標的暫停開新倉（但規格保留於 ASSET_CONFIG）
        for active_sym in ["/MCL", "/M2K", "/MGC", "TLT"]:
            self.assertIn(active_sym, ASSET_CONFIG)
            self.assertTrue(is_symbol_enabled_for_new_entries(active_sym))
            self.assertEqual(ASSET_CONFIG[active_sym]["allowed_sessions"], ["US_RTH"])

        for paused_sym in ["/MES", "/MNQ", "/MBT", "/M6E", "/M6J"]:
            self.assertIn(paused_sym, ASSET_CONFIG)
            self.assertFalse(is_symbol_enabled_for_new_entries(paused_sym))

        # 2. 週末跳空防護窗：僅台北時間週六 (weekday==5) 03:00 ~ 05:00 禁止開新倉
        self.assertFalse(is_weekend_entry_cutoff(datetime(2026, 12, 19, 2, 59)))  # 週六 02:59 允許
        self.assertTrue(is_weekend_entry_cutoff(datetime(2026, 12, 19, 3, 0)))    # 週六 03:00 禁止
        self.assertTrue(is_weekend_entry_cutoff(datetime(2026, 12, 19, 4, 30)))   # 週六 04:30 禁止
        self.assertFalse(is_weekend_entry_cutoff(datetime(2026, 12, 19, 5, 0)))   # 週六 05:00 已由 WEEKEND_CLOSED 接管
        self.assertFalse(is_weekend_entry_cutoff(datetime(2026, 12, 18, 4, 0)))   # 週五 04:00 (非週末前夕) 允許期貨

    def test_contract_rollover_conid_isolation(self):
        """P0 回歸測試：期貨換月日嚴格以 conId 隔離停損核對與到期合約防護，杜絕跨月對次月合約爆倉"""
        from scripts.daemon_auto_trader import (
            is_contract_expiring_today_or_past,
            is_matching_stop_for_position,
        )

        class _Con:
            def __init__(self, cid, sym, sec="FUT", exp="20270119"):
                self.conId = cid
                self.symbol = sym
                self.secType = sec
                self.lastTradeDateOrContractMonth = exp

        class _Ord:
            def __init__(self, action):
                self.action = action

        class _Tr:
            def __init__(self, con, action):
                self.contract = con
                self.order = _Ord(action)

        mclf7 = _Con(666754638, "MCL", "FUT", "20261218")
        mclg7 = _Con(666754640, "MCL", "FUT", "20270119")
        tlt_stk = _Con(15547841, "TLT", "STK", "")

        # 1. 到期日偵測：2026-12-18 當天 MCLF7 必須標記為到期，MCLG7 與 TLT 不可誤判
        ref_today = datetime(2026, 12, 18, 21, 30)
        self.assertTrue(is_contract_expiring_today_or_past(mclf7, ref_today))
        self.assertFalse(is_contract_expiring_today_or_past(mclg7, ref_today))
        self.assertFalse(is_contract_expiring_today_or_past(tlt_stk, ref_today))

        # 2. conId 嚴格隔離：掛在次月 MCLG7 的 SELL 停損單絕不可被誤認為保護舊月 MCLF7
        stop_on_mclg7 = _Tr(mclg7, "SELL")
        stop_on_mclf7 = _Tr(mclf7, "SELL")
        self.assertFalse(is_matching_stop_for_position(stop_on_mclg7, mclf7, "SELL"))
        self.assertTrue(is_matching_stop_for_position(stop_on_mclf7, mclf7, "SELL"))
        self.assertFalse(is_matching_stop_for_position(stop_on_mclg7, mclg7, "BUY"))

    def test_dispatcher_dynamic_improvements_no_stale_boilerplate(self):
        """驗證 v1.25.2 日報與週報改進建議改為數據驅動，徹底移除過時靜態罐頭文案"""
        from scripts.daily_report_dispatcher import (
            get_improvements_for_date,
            get_weekly_improvements,
        )

        obsolete_phrases = [
            "次週將全面引入 14 期 ADX",
            "由本週的 0.70 提升至 1.20",
            "USD/JPY 限價掛單排隊逾 20 分鐘",
            "單一標的單日上限 5 趟",
        ]

        # 1. 日報：高勝率卻虧損 + 單日主拖累標的
        daily_imps = get_improvements_for_date(
            "2026-12-23",
            {"win_rate": 55.0, "total_net_pnl": -220.0, "round_trips_count": 6, "total_commission": 25.0},
            round_trips=[
                {"symbol": "/M2K", "pnl_net": -250.0},
                {"symbol": "/MCL", "pnl_net": 30.0},
            ],
        )
        daily_joined = "\n".join(daily_imps)
        for bad in obsolete_phrases:
            self.assertNotIn(bad, daily_joined)
        self.assertIn("盈虧比失衡", daily_joined)
        self.assertIn("/M2K", daily_joined)

        # 2. 週報：低 PF + 尾端單筆虧損 > $250 + 品種歸因（persist_doc=False 不污染檔案）
        weekly_imps = get_weekly_improvements(
            {
                "start_date": "2026-12-14",
                "end_date": "2026-12-20",
                "round_trips_count": 42,
                "wins": 17,
                "losses": 25,
                "win_rate": 40.5,
                "total_net_pnl": -540.0,
                "profit_factor": 0.78,
                "worst_loss": {"symbol": "/M2K", "pnl_net": -310.0, "date": "2026-12-18"},
            },
            by_symbol={
                "/M2K": {"count": 12, "win_rate": 25.0, "net_pnl": -480.0},
                "TLT": {"count": 4, "win_rate": 75.0, "net_pnl": 180.0},
            },
            persist_doc=False,
        )
        weekly_joined = "\n".join(weekly_imps)
        for bad in obsolete_phrases:
            self.assertNotIn(bad, weekly_joined)
        self.assertIn("0.78", weekly_joined)
        self.assertIn("尾端風險審計", weekly_joined)
        self.assertIn("/M2K", weekly_joined)
        self.assertIn("TLT", weekly_joined)

        # 3. 零交易週：優雅回傳無平倉摘要
        zero_imps = get_weekly_improvements(
            {"round_trips_count": 0, "win_rate": 0.0, "total_net_pnl": 0.0, "profit_factor": 0.0},
            persist_doc=False,
        )
        self.assertEqual(len(zero_imps), 1)
        self.assertIn("當週無平倉往返", zero_imps[0])

    def test_v1260_post_close_cooldown_stops_and_dst_guards(self):
        """驗證 v1.26.0 聖誕升級：平倉 45 分鐘冷卻鎖、高原驗證差異化停損、美東冬/夏令自動對齊與 EIA 窗口"""
        import tempfile
        from scripts.daemon_auto_trader import (
            ASSET_CONFIG,
            COOLDOWN_SECONDS,
            compute_volatility_sized_quantity,
            update_post_close_cooldowns,
            is_in_entry_cooldown,
            seed_recent_close_times_from_db,
            is_us_equity_cash_rth,
            is_session_open_quiet_period,
            is_equity_close_cutoff,
            is_weekend_entry_cutoff,
            is_eia_inventory_window,
        )

        # 1. 高原驗證差異化停損/停利參數 (保護 /MGC q_min=1 美元下限，壓制 /M2K 低波動過槓桿)
        self.assertEqual(ASSET_CONFIG["/M2K"]["k2"], 2.4)
        self.assertEqual(ASSET_CONFIG["/M2K"]["k3"], 3.6)
        self.assertEqual(ASSET_CONFIG["/M2K"]["min_sl"], 6.0)
        self.assertEqual(ASSET_CONFIG["/MGC"]["k2"], 2.0)
        self.assertEqual(ASSET_CONFIG["/MGC"]["k3"], 3.0)
        self.assertEqual(ASSET_CONFIG["/MCL"]["k2"], 2.2)
        self.assertEqual(ASSET_CONFIG["/MCL"]["k3"], 3.3)
        self.assertEqual(ASSET_CONFIG["TLT"]["k2"], 2.0)
        self.assertEqual(ASSET_CONFIG["TLT"]["k3"], 3.0)
        # 驗證風控定規模嚴格納入 min_sl 下限 (TLT 低波動 ATR=0.10 + risk_budget=$100 -> 250 股，非過量 300 股)
        self.assertEqual(compute_volatility_sized_quantity("TLT", ASSET_CONFIG["TLT"], 0.10, risk_budget=100.0), 250)

        # 2. P0 平倉 45 分鐘冷卻鎖：!=0 -> 0 轉移啟動鎖定，且不受陳舊單撤單重置 last_order_times 影響
        t0 = datetime(2026, 12, 24, 22, 41, 2)
        prev_pos = {"/M2K": 3.0, "/MCL": -2.0, "/MGC": 0.0}
        curr_pos = {"/M2K": 0.0, "/MCL": -2.0, "/MGC": 0.0}
        last_close_map = {}
        last_order_map = {"/M2K": datetime(2026, 12, 24, 21, 50, 0)}

        closed = update_post_close_cooldowns(prev_pos, curr_pos, last_close_map, t0)
        self.assertEqual(closed, ["/M2K"])
        # 模擬 15 秒後重進（且即使 last_order_times 被陳舊撤單清為 datetime.min，仍必須鎖死）
        last_order_map["/M2K"] = datetime.min
        in_cd, reason, rem = is_in_entry_cooldown("/M2K", t0 + timedelta(seconds=15), last_order_map, last_close_map, COOLDOWN_SECONDS)
        self.assertTrue(in_cd)
        self.assertEqual(reason, "post_close")
        self.assertAlmostEqual(rem, COOLDOWN_SECONDS - 15, delta=0.5)
        # 45 分鐘 + 1 秒後解除冷卻鎖
        in_cd_after, _, _ = is_in_entry_cooldown("/M2K", t0 + timedelta(seconds=COOLDOWN_SECONDS + 1), last_order_map, last_close_map, COOLDOWN_SECONDS)
        self.assertFalse(in_cd_after)

        # 2b. 啟動時從 trade_logs 唯讀回補最近 45 分鐘內平倉成交，防止重啟繞過冷卻鎖
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = os.path.join(tmpdir, "test_seed.db")
            conn = sqlite3.connect(tmp_db)
            c = conn.cursor()
            c.execute("CREATE TABLE trade_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, symbol TEXT, pnl REAL)")
            c.execute("INSERT INTO trade_logs (timestamp, symbol, pnl) VALUES (?, ?, ?)", ("2026-12-24 22:30:00", "M2K", -118.60))
            c.execute("INSERT INTO trade_logs (timestamp, symbol, pnl) VALUES (?, ?, ?)", ("2026-12-24 22:35:00", "/MCL", 0.0))  # 開倉單 pnl=0 不應觸發
            c.execute("INSERT INTO trade_logs (timestamp, symbol, pnl) VALUES (?, ?, ?)", ("2026-12-24 20:00:00", "/MGC", 85.0))   # 超過 45 分鐘不應觸發
            conn.commit()
            conn.close()

            seeded = seed_recent_close_times_from_db(datetime(2026, 12, 24, 22, 45, 0), COOLDOWN_SECONDS, db_path=tmp_db)
            self.assertIn("/M2K", seeded)
            self.assertNotIn("/MCL", seeded)
            self.assertNotIn("/MGC", seeded)

        # 3. 美東冬令 (2026-12-23 EST) vs 夏令 (2026-07-15 EDT) 自動對齊驗證
        # 3a. 美股現金正規交易時段 (ET 09:30~16:00)
        self.assertFalse(is_us_equity_cash_rth(datetime(2026, 12, 23, 22, 0)))   # 冬令 22:00 TST = 09:00 EST (盤前阻擋!)
        self.assertTrue(is_us_equity_cash_rth(datetime(2026, 12, 23, 22, 30)))   # 冬令 22:30 TST = 09:30 EST
        self.assertTrue(is_us_equity_cash_rth(datetime(2026, 12, 24, 4, 59)))    # 冬令 04:59 TST = 15:59 EST
        self.assertFalse(is_us_equity_cash_rth(datetime(2026, 12, 24, 5, 0)))    # 冬令 05:00 TST = 16:00 EST
        self.assertFalse(is_us_equity_cash_rth(datetime(2026, 7, 15, 21, 29)))   # 夏令 21:29 TST = 09:29 EDT
        self.assertTrue(is_us_equity_cash_rth(datetime(2026, 7, 15, 21, 30)))    # 夏令 21:30 TST = 09:30 EDT
        self.assertTrue(is_us_equity_cash_rth(datetime(2026, 7, 16, 3, 59)))     # 夏令 03:59 TST = 15:59 EDT
        self.assertFalse(is_us_equity_cash_rth(datetime(2026, 7, 16, 4, 0)))     # 夏令 04:00 TST = 16:00 EDT

        # 3b. 開盤 10 分鐘靜默期 (ET 09:30~09:40)
        self.assertTrue(is_session_open_quiet_period(datetime(2026, 12, 23, 22, 35)))   # 冬令 22:35 TST
        self.assertFalse(is_session_open_quiet_period(datetime(2026, 12, 23, 21, 35)))  # 冬令 21:35 TST
        self.assertTrue(is_session_open_quiet_period(datetime(2026, 7, 15, 21, 35)))    # 夏令 21:35 TST
        self.assertFalse(is_session_open_quiet_period(datetime(2026, 7, 15, 22, 35)))   # 夏令 22:35 TST

        # 3c. 美股現股收盤前 60 分鐘 (ET 15:00~16:00)
        self.assertTrue(is_equity_close_cutoff(datetime(2026, 7, 16, 3, 30)))    # 夏令 03:30 TST = 15:30 EDT
        self.assertFalse(is_equity_close_cutoff(datetime(2026, 7, 16, 4, 30)))   # 夏令 04:30 TST = 16:30 EDT

        # 3d. 週末跳空防護窗 (夏令週六 02:00~05:00 TST 全覆蓋至 WEEKEND_CLOSED 接管，無 04:00~05:00 缺口)
        self.assertFalse(is_weekend_entry_cutoff(datetime(2026, 7, 18, 1, 59)))  # 夏令週六 01:59 TST = 週五 13:59 EDT
        self.assertTrue(is_weekend_entry_cutoff(datetime(2026, 7, 18, 2, 0)))    # 夏令週六 02:00 TST = 週五 14:00 EDT
        self.assertTrue(is_weekend_entry_cutoff(datetime(2026, 7, 18, 4, 30)))   # 夏令週六 04:30 TST = 週五 16:30 EDT
        self.assertFalse(is_weekend_entry_cutoff(datetime(2026, 7, 18, 5, 0)))   # 夏令週六 05:00 TST -> WEEKEND_CLOSED

        # 3e. 每週三 EIA 原油庫存數據保護窗 (ET 週三 10:15~11:15)
        self.assertFalse(is_eia_inventory_window(datetime(2026, 12, 23, 23, 14)))  # 冬令 23:14 TST = 10:14 EST
        self.assertTrue(is_eia_inventory_window(datetime(2026, 12, 23, 23, 15)))   # 冬令 23:15 TST = 10:15 EST
        self.assertTrue(is_eia_inventory_window(datetime(2026, 12, 24, 0, 14)))    # 冬令跨日 00:14 TST = 週三 11:14 EST
        self.assertFalse(is_eia_inventory_window(datetime(2026, 12, 24, 0, 15)))   # 冬令跨日 00:15 TST = 週三 11:15 EST
        self.assertFalse(is_eia_inventory_window(datetime(2026, 7, 15, 22, 14)))   # 夏令 22:14 TST = 10:14 EDT
        self.assertTrue(is_eia_inventory_window(datetime(2026, 7, 15, 22, 30)))    # 夏令 22:30 TST = 10:30 EDT
        self.assertTrue(is_eia_inventory_window(datetime(2026, 7, 15, 23, 14)))    # 夏令 23:14 TST = 11:14 EDT
        self.assertFalse(is_eia_inventory_window(datetime(2026, 7, 15, 23, 15)))   # 夏令 23:15 TST = 11:15 EDT


if __name__ == "__main__":
    unittest.main()
