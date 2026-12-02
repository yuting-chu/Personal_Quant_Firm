#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | 全自動量化守護進程與交易結果看板 (Autonomous Daemon & Results Tab)
====================================================================================
功能：
1. 守護進程狀態監控 (Active / Inactive, PID, Heartbeat, TWS 連線)。
2. 一鍵啟動 / 停止背景進程，一鍵執行單次輪詢，一鍵緊急撤單。
3. 9 大多元資產多空體制 (50 EMA) 與 15M ATR 動態定價看板 (Multi-Asset Regime & ATR Matrix)。
4. 9 大多元資產 30 日滾動相關性熱圖 (30-Day Rolling Correlation Heatmap)。
5. 即時宏觀情緒核心監控 (Sentiment Index, Volatility Shock, Risk Multiplier)。
6. 11 大產業板塊與標的價格雙軸動態掃描表 (超買過熱懲罰指標)。
7. 今日自動交易結果審計明細與損益統計 (SQLite trade_logs)。
8. 自動產出之宏觀與產業研究報告歷史瀏覽器 (SQLite macro_daily_reports)。
"""

import os
import sys
import json
import time
import subprocess
import pandas as pd
import streamlit as st
import plotly.express as px
import plotly.graph_objects as go
from datetime import datetime

from modules.database import get_trade_logs, get_today_realized_pnl, get_macro_reports
from modules.ibkr_engine import get_ibkr_engine
from modules.sentiment_engine import get_market_sentiment
from modules.industry_engine import update_and_generate_industry_report

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STATUS_FILE = os.path.join(PROJECT_ROOT, "daemon_status.json")
WATCHDOG_STATUS_FILE = os.path.join(PROJECT_ROOT, "watchdog_status.json")
DAEMON_SCRIPT = os.path.join(PROJECT_ROOT, "scripts", "daemon_auto_trader.py")
WATCHDOG_SCRIPT = os.path.join(PROJECT_ROOT, "scripts", "watchdog_ibgateway.py")

# 9 大核心資產元數據配置
ASSET_METADATA = [
    {"sym": "/MES", "name": "微型標普 500 期貨", "asset_class": "美股指數核心 (Beta 1.0)", "yf": "ES=F"},
    {"sym": "/MNQ", "name": "微型那斯達克 100 期貨", "asset_class": "科技成長進攻 (High Beta)", "yf": "NQ=F"},
    {"sym": "/M2K", "name": "微型羅素 2000 期貨", "asset_class": "小型股規模因子 (SMB)", "yf": "RTY=F"},
    {"sym": "/MBT", "name": "微型比特幣期貨", "asset_class": "全球 M2 流動性衛星", "yf": "BTC-USD"},
    {"sym": "/M6J", "name": "微型日圓期貨 (CME)", "asset_class": "全球利差交易與日圓流動性", "yf": "6J=F"},
    {"sym": "/MGC", "name": "微型黃金期貨 (COMEX)", "asset_class": "實質利率與抗通膨避險", "yf": "GC=F"},
    {"sym": "TLT", "name": "美國 20+ 年期公債 ETF", "asset_class": "存續期間與通縮衰退避險", "yf": "TLT"},
    {"sym": "/M6E", "name": "微型歐元期貨 (CME)", "asset_class": "跨大西洋央行政策差 (EUR/USD)", "yf": "6E=F"},
    {"sym": "/MCL", "name": "微型輕原油期貨 (NYMEX)", "asset_class": "大宗商品與供給側避險", "yf": "CL=F"}
]


def clean_html(html_str: str) -> str:
    """
    去除每行多餘前導縮排與註解，防止 Markdown 將 4 格以上縮排誤判為代碼區塊 (<pre><code>)。
    """
    return "\n".join(
        line.strip()
        for line in html_str.strip().splitlines()
        if line.strip() and not line.strip().startswith("<!--")
    )


def read_daemon_status() -> dict:
    """讀取守護進程狀態檔案"""
    if os.path.exists(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"is_running": False, "pid": None, "last_heartbeat": "未知", "tws_connected": False}


def read_watchdog_status() -> dict:
    """讀取 IB Gateway 外層守護進程 (Watchdog) 狀態檔案"""
    if os.path.exists(WATCHDOG_STATUS_FILE):
        try:
            with open(WATCHDOG_STATUS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "watchdog_running": False,
        "watchdog_pid": None,
        "last_heartbeat": "未啟動",
        "is_healthy": False,
        "port_7497_listening": False,
        "is_in_lockout_cooldown": False,
        "cooldown_remaining_sec": 0,
        "total_dismissed_popups": 0,
        "last_dismissed_popups": 0
    }


def is_pid_alive(pid: int) -> bool:
    """檢測 PID 是否在 Windows 系統中處於真實存活狀態 (STILL_ACTIVE == 259)"""
    if not pid:
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if handle:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == STILL_ACTIVE)
        return False
    except Exception:
        return False


@st.cache_data(ttl=900)
def fetch_multi_asset_correlation():
    """
    計算 9 大多元資產近 30 天之日報酬相關係數矩陣 (Pearson Correlation Matrix)
    """
    import yfinance as yf
    tickers_map = {item["sym"]: item["yf"] for item in ASSET_METADATA}
    try:
        raw = yf.download(list(tickers_map.values()), period="1mo", interval="1d", progress=False)["Close"]
        if isinstance(raw.columns, pd.MultiIndex):
            raw.columns = raw.columns.get_level_values(0)
        reverse_map = {v: k for k, v in tickers_map.items()}
        raw = raw.rename(columns=reverse_map)
        rets = raw.pct_change().dropna()
        cols = [item["sym"] for item in ASSET_METADATA]
        valid_cols = [c for c in cols if c in rets.columns]
        corr = rets[valid_cols].corr().round(2)
        return corr
    except Exception as e:
        return pd.DataFrame()


def render(api_key: str = ""):
    col_head1, col_head2 = st.columns([3, 1.2])
    with col_head1:
        st.markdown("## 🤖 全自動量化守護進程與多資產中心")
        st.caption("Autonomous Multi-Asset Quant Engine, Dynamic ATR Sizing & Execution Audit")
    with col_head2:
        auto_refresh = st.toggle("🔄 啟用 15 秒實時自動更新", value=False, help="開啟後網頁將每隔 15 秒非同步拉取最新心跳、委託與損益數據")

    @st.fragment(run_every=15 if auto_refresh else None)
    def render_live_sections():
        status_data = read_daemon_status()
        raw_running = status_data.get("is_running", False)
        pid = status_data.get("pid")
        is_active = raw_running and is_pid_alive(pid) if pid else False

        # 1. 頂部狀態橫幅與關鍵績效指標
        col_stat1, col_stat2, col_stat3, col_stat4 = st.columns([1.5, 1.2, 1.2, 1.5])

        with col_stat1:
            if is_active:
                st.success(f"🟢 **守護進程運行中** (PID: `{pid}`)")
            else:
                st.warning("⚪ **守護進程處於離線狀態**")
            st.caption(f"最後心跳: `{status_data.get('last_heartbeat', '無紀錄')}`")

        with col_stat2:
            tws_conn = status_data.get("tws_connected", False)
            if tws_conn:
                st.info(f"🔌 **TWS 模擬帳戶**: `{status_data.get('account_id', 'DUR346381')}`")
            else:
                st.error("🔌 **TWS 連線離線**")

        with col_stat3:
            today_pnl = status_data.get("today_realized_pnl", 0.0) or get_today_realized_pnl()
            net_liq = float(status_data.get("net_liquidation", 1000000.0))
            if net_liq > 0 and today_pnl == 0.0:
                today_pnl = round(net_liq - 1000000.0, 2)

            cb_triggered = status_data.get("circuit_breaker_triggered", False)
            if cb_triggered:
                st.error(f"🚨 **硬熔斷已觸發**: 損益 ${today_pnl:+,.2f}")
            else:
                pnl_color = "green" if today_pnl >= 0 else "red"
                st.markdown(f"💰 **今日已實現損益**<br><span style='color:{pnl_color}; font-weight:bold; font-size:16px;'>${today_pnl:+,.2f} USD</span>", unsafe_allow_html=True)

        with col_stat4:
            active_orders = status_data.get("open_trades_count", 0)
            st.metric("TWS 活躍委託數", f"{active_orders} 筆", f"風控乘數: {status_data.get('risk_multiplier', 1.0)}x")

        # 1.5 IB Gateway 外層守護進程 (Outer Watchdog) 狀態監控列
        wd_status = read_watchdog_status()
        wd_pid = wd_status.get("watchdog_pid")
        wd_alive = bool(wd_status.get("watchdog_running", False) and is_pid_alive(wd_pid)) if wd_pid else False
        wd_port_ok = wd_status.get("port_7497_listening", False)
        wd_cooldown = wd_status.get("is_in_lockout_cooldown", False)
        wd_cooldown_sec = wd_status.get("cooldown_remaining_sec", 0)
        wd_popups = wd_status.get("total_dismissed_popups", wd_status.get("last_dismissed_popups", 0))
        wd_grace = wd_status.get("in_scheduled_grace_period", False)
        wd_hb = wd_status.get("last_heartbeat", "無紀錄")
        wd_daily_t = wd_status.get("daily_cold_restart_time", "13:15")
        wd_restarts = wd_status.get("total_cold_restarts", 0)
        wd_zombie = wd_status.get("zombie_reason", "")

        wd_c1, wd_c2 = st.columns([4.2, 1.0])
        with wd_c1:
            if wd_alive:
                if wd_cooldown:
                    st.error(
                        f"🛡️ **Watchdog 外層守護 (PID `{wd_pid}`)**: 🛑 防鎖號冷卻中（剩餘 `{wd_cooldown_sec}s`）"
                        f" ｜ Port 7497: `{'開啟' if wd_port_ok else '關閉'}` ｜ 累計冷重啟: `{wd_restarts}` 次 ｜ 心跳: `{wd_hb}`"
                    )
                elif wd_grace:
                    st.info(
                        f"🛡️ **Watchdog 外層守護 (PID `{wd_pid}`)**: ⏸️ 06:28–06:33 IBC 排程重啟靜默窗口"
                        f" ｜ 平日定時刷新: `{wd_daily_t}` ｜ 心跳: `{wd_hb}`"
                    )
                elif wd_zombie:
                    st.warning(
                        f"🛡️ **Watchdog 外層守護 (PID `{wd_pid}`)**: 🧟 偵測異常自癒中（`{wd_zombie}`）"
                        f" ｜ 累計冷重啟: `{wd_restarts}` 次 ｜ 心跳: `{wd_hb}`"
                    )
                elif wd_port_ok:
                    st.success(
                        f"🛡️ **Watchdog 外層守護 (PID `{wd_pid}`)**: 🟢 正常運作 ｜ Port 7497: `監聽中`"
                        f" ｜ 平日定時冷重啟: `{wd_daily_t}` ｜ 攔截彈窗: `{wd_popups}` ｜ 冷重啟: `{wd_restarts}` ｜ 心跳: `{wd_hb}`"
                    )
                else:
                    st.warning(
                        f"🛡️ **Watchdog 外層守護 (PID `{wd_pid}`)**: 🟡 偵測到 Port 7497 未開放，監控自癒中"
                        f" ｜ 連續重試: `{wd_status.get('consecutive_failures', 0)}/3` ｜ 心跳: `{wd_hb}`"
                    )
            else:
                st.warning(f"🛡️ **Watchdog 外層守護**: ⚪ 離線（上次心跳: `{wd_hb}`）— 建議啟動以啟用平日 13:15 定時刷新與假死自癒。")

        with wd_c2:
            if not wd_alive:
                if st.button("🛡️ 啟動 Watchdog", use_container_width=True):
                    try:
                        proc = subprocess.Popen(
                            [sys.executable, WATCHDOG_SCRIPT, "--port", "7497", "--interval", "10", "--tolerance", "45", "--daily-restart", "13:15"],
                            cwd=PROJECT_ROOT,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                        )
                        st.toast(f"✅ Watchdog 外層守護已啟動！(PID: {proc.pid})")
                        time.sleep(1)
                        st.rerun()
                    except Exception as e:
                        st.error(f"啟動 Watchdog 失敗: {e}")
            else:
                st.button("🛡️ 守護中", disabled=True, use_container_width=True)

        st.markdown("---")

        # 2. 控制按鈕組
        btn_c1, btn_c2, btn_c3, btn_c4, btn_c5 = st.columns([1, 1, 1, 1.1, 1.3])

        with btn_c1:
            if not is_active:
                if st.button("▶️ 啟動背景進程", use_container_width=True, type="primary"):
                    try:
                        proc = subprocess.Popen(
                            [sys.executable, DAEMON_SCRIPT, "--interval", "20", "--port", "7497"],
                            cwd=PROJECT_ROOT,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                        )
                        st.toast(f"✅ 守護進程已成功啟動！(PID: {proc.pid})")
                        time.sleep(1)
                        st.rerun()
                    except Exception as e:
                        st.error(f"啟動進程失敗: {e}")
            else:
                st.button("🟢 進程運行中", disabled=True, use_container_width=True)

        with btn_c2:
            if is_active:
                if st.button("⏹️ 停止守護進程", use_container_width=True):
                    try:
                        if pid:
                            import signal
                            os.kill(pid, signal.SIGTERM)
                        st.toast("🛑 已發送終止信號，進程正在退出...")
                        time.sleep(1.5)
                        st.rerun()
                    except Exception as e:
                        st.error(f"停止失敗: {e}")
            else:
                st.button("⚪ 已停止", disabled=True, use_container_width=True)

        with btn_c3:
            if st.button("🔄 立即單次輪詢", use_container_width=True):
                with st.spinner("正在執行單次即時輪詢 (--once)..."):
                    try:
                        res = subprocess.run(
                            [sys.executable, DAEMON_SCRIPT, "--once", "--port", "7497"],
                            cwd=PROJECT_ROOT,
                            capture_output=True,
                            text=True,
                            timeout=45
                        )
                        st.toast("✅ 單次輪詢執行完畢！")
                        st.rerun()
                    except Exception as e:
                        st.error(f"單次執行異常: {e}")

        with btn_c4:
            if st.button("🚨 緊急全撤單", use_container_width=True):
                with st.spinner("正在向 TWS 發送全面撤單指令..."):
                    try:
                        engine = get_ibkr_engine(port=7497, client_id=99)
                        if engine.connect():
                            engine.ib.reqAllOpenOrders()
                            time.sleep(0.5)
                            trades = engine.ib.openTrades()
                            canceled_cnt = len(trades)
                            for t in trades:
                                engine.ib.cancelOrder(t.order)
                            engine.disconnect()
                            st.toast(f"🛑 已成功撤銷 {canceled_cnt} 筆活動委託！")
                            st.rerun()
                        else:
                            st.error("無法連線至 TWS (Port 7497)")
                    except Exception as e:
                        st.error(f"撤單失敗: {e}")

        with btn_c5:
            from datetime import datetime
            is_sun = datetime.now().weekday() == 6
            btn_label = "📧 寄送每週交易週報至 Gmail" if is_sun else "📧 寄送今日日報至 Gmail"
            if st.button(btn_label, use_container_width=True):
                report_kind = "每週量化交易週報" if is_sun else "每日量化交易郵報"
                with st.spinner(f"正在編譯並寄送 {report_kind}..."):
                    try:
                        from modules.time_utils import get_taipei_datestr
                        d_today = get_taipei_datestr()
                        if is_sun:
                            from scripts.daily_report_dispatcher import dispatch_weekly_report
                            ok = dispatch_weekly_report(d_today)
                        else:
                            from scripts.daily_report_dispatcher import dispatch_daily_report
                            ok = dispatch_daily_report(d_today)
                        if ok:
                            st.success(f"✅ 已成功寄出 {d_today} {report_kind}！")
                        else:
                            st.error("發送失敗，請確認 .env 之 Gmail 配置。")
                    except Exception as e:
                        st.error(f"發送異常: {e}")

        st.markdown("---")

        # 3. 📈 9 大多元資產多空體制與 15M ATR 動態定價看板
        st.subheader("📈 9 大多元資產多空體制與 15M ATR 動態定價看板 (Multi-Asset Regime & ATR Matrix)")
        
        cached_regimes = status_data.get("asset_regimes", {})
        daily_trades = status_data.get("daily_trades_counter", {})
        session_trades = status_data.get("session_trades_counter", {})
        current_session = status_data.get("current_session", "美盤熱門時段 (US RTH: 21:30-05:00)")
        current_session_code = status_data.get("current_session_code", "US_RTH")
        sentiment_score = status_data.get("sentiment_score", 0.0)

        st.caption(f"核心亮點：三大計量升級（1. 波動度平價動態規模 Risk Parity: 錨定單筆風險 $200 USD；2. 股指期貨組合 Beta 總口數約束 ≤ 4 口；3. 超強單邊雙模突破 Dual-Mode Entry）；當前時段：**{current_session}**")

        # 時段配置字典 (與 daemon_auto_trader 保持同構)
        SESSION_SPECS = {
            "/MES": {"allowed": ["US_RTH"], "quotas": {"US_RTH": 3}},
            "/MNQ": {"allowed": ["US_RTH"], "quotas": {"US_RTH": 3}},
            "/M6J": {"allowed": ["LONDON", "US_RTH"], "quotas": {"LONDON": 2, "US_RTH": 3}},
            "/MGC": {"allowed": ["LONDON", "US_RTH"], "quotas": {"LONDON": 2, "US_RTH": 3}},
            "/M6E": {"allowed": ["LONDON", "US_RTH"], "quotas": {"LONDON": 2, "US_RTH": 3}},
            "/MCL": {"allowed": ["LONDON", "US_RTH"], "quotas": {"LONDON": 2, "US_RTH": 3}},
            "TLT": {"allowed": ["US_RTH"], "quotas": {"US_RTH": 3}},
            "/M2K": {"allowed": ["US_RTH"], "quotas": {"US_RTH": 3}},
            "/MBT": {"allowed": ["ASIA", "LONDON", "US_RTH"], "quotas": {"ASIA": 1, "LONDON": 2, "US_RTH": 3}}
        }

        try:
            from scripts.daemon_auto_trader import ASSET_CONFIG, compute_volatility_sized_quantity
        except Exception:
            ASSET_CONFIG = {}
            compute_volatility_sized_quantity = lambda s, c, a: 1

        matrix_rows = []
        for item in ASSET_METADATA:
            sym = item["sym"]
            info = cached_regimes.get(sym, {})
            regime = info.get("regime", "NEUTRAL")
            atr = info.get("atr", 0.0)
            adx = info.get("adx", 25.0)
            price = info.get("price", 0.0)
            ema50 = info.get("ema50", 0.0)
            band = info.get("band", atr * 0.25 if atr > 0 else 0.0)
            cnt = daily_trades.get(sym, 0)
            sess_cnt = session_trades.get(sym, 0)

            cfg_item = ASSET_CONFIG.get(sym, {})
            dec = int(cfg_item.get("dec", 4 if (0 < price < 2) else 2))
            atr_dec = max(2, dec)
            sized_qty = compute_volatility_sized_quantity(sym, cfg_item, atr if atr > 0 else 1.0)

            spec = SESSION_SPECS.get(sym, {"allowed": ["US_RTH"], "quotas": {"US_RTH": 3}})
            is_active_session = current_session_code in spec["allowed"]
            quota = spec["quotas"].get(current_session_code, 3)
            
            if is_active_session:
                sess_display = f"{sess_cnt} / {quota} 次 (活躍中)"
            else:
                sess_display = f"休眠 (僅開倉於 {', '.join(spec['allowed'])})"

            if regime == "BULL":
                reg_display = "🟢 多頭 (BULL)"
                action_sugg = "🟢 回調做多 (BUY dips)"
            elif regime == "BEAR":
                reg_display = "🔴 空頭 (BEAR)"
                action_sugg = "🔴 反彈做空 (SELL rallies)"
            else:
                reg_display = "🟡 震盪 (NEUTRAL)"
                if sentiment_score >= 0.20:
                    action_sugg = "🟢 宏觀偏多 (BUY)"
                elif sentiment_score <= -0.20:
                    action_sugg = "🔴 宏觀偏空 (SELL)"
                else:
                    action_sugg = "⚪ 遲滯帶抑制 (HOLD)"

            matrix_rows.append({
                "標的代碼": sym,
                "資產名稱": item["name"],
                "資產屬性定位": item["asset_class"],
                "50 EMA 趨勢體制": reg_display,
                "風平動態規模": f"{sized_qty} 單位" if (atr > 0) else "計算中",
                "15M ATR 波動度": f"{atr:.{atr_dec}f}" if atr > 0 else "計算中",
                "14D ADX 強度": f"{adx:.1f}" if adx > 0 else "25.0",
                "遲滯帶 (±0.25 ATR)": f"±{band:.{atr_dec}f}" if band > 0 else "計算中",
                "最新參考價": f"{price:,.{dec}f}" if price > 0 else "連線中",
                "50 EMA 基準": f"{ema50:,.{dec}f}" if ema50 > 0 else "連線中",
                "當前策略建議動作": action_sugg,
                "時段開倉配額": sess_display,
                "今日累計開倉": f"{cnt} 次"
            })

        df_matrix = pd.DataFrame(matrix_rows)
        st.dataframe(df_matrix, use_container_width=True, hide_index=True)

        st.markdown("---")

        # 4. 雙欄布局：左側情緒核心與產業價格，右側交易結果與最新日誌
        col_left, col_right = st.columns([1.1, 0.9])

        with col_left:
            st.subheader("🌐 即時雙柱情緒與市場隱含矩陣 (Dual-Pillar Sentiment Matrix)")
            col_s1, col_s2, col_s3, col_s4 = st.columns([1, 1, 1, 1.2])
            score = status_data.get("sentiment_score", 0.0)
            implied_score = status_data.get("market_implied_score", 0.0)
            label = status_data.get("regime_label", "中性觀望")
            mult = status_data.get("risk_multiplier", 1.0)

            with col_s1:
                st.metric("新聞外電得分", f"{score:+.2f}", "NLP / Tick 292")
            with col_s2:
                st.metric("市場隱含得分", f"{implied_score:+.2f}", label)
            with col_s3:
                st.metric("動態風控乘數 (k_risk)", f"{mult}x", "依真實資本定價調節")
            with col_s4:
                shock_flag = status_data.get("volatility_shock_flag", False)
                if shock_flag:
                    st.error("⚠️ **突發黑天鵝高波動警告**")
                else:
                    st.success("🛡️ **宏觀流動性平穩**")

            # 展開市場隱含三維度資本指標細節
            try:
                from modules.database import get_recent_sentiment_matrix_logs
                df_sm = get_recent_sentiment_matrix_logs(1)
                if not df_sm.empty:
                    row_sm = df_sm.iloc[0]
                    with st.expander("🔍 檢視市場真實資本定價三維度細節 (VIX 期限結構 / 信用利差 / 尾部偏態)", expanded=False):
                        m_c1, m_c2, m_c3, m_c4 = st.columns(4)
                        m_c1.metric("VIX 30D / 90D 比值", f"{row_sm['vix_ratio_30_90']:.2f}x", f"現價 {row_sm['vix']:.1f} vs {row_sm['vix3m']:.1f}", delta_color="inverse" if row_sm['vix_ratio_30_90'] > 1.0 else "normal")
                        m_c2.metric("HY 信用利差 5D 加速度", f"{row_sm['hy_oas_5d_diff']:+.1f} bps", f"OAS {row_sm['hy_oas']:.2f}%", delta_color="inverse" if row_sm['hy_oas_5d_diff'] > 15 else "normal")
                        m_c3.metric("CBOE SKEW 尾部偏態", f"{row_sm['skew']:.1f}", "黑天鵝深度賣權需求")
                        m_c4.metric("CBOE VVIX 波動率不確定性", f"{row_sm['vvix']:.1f}", "二階波動率指數")
            except Exception as d_err:
                pass

            st.markdown(
                clean_html("""
                <div style="font-size:12px; color:#6b7280; margin-bottom:12px;">
                    💡 <b>雙柱計量架構</b>：整合「真實資本定價 (70%)」與「即時外電黑天鵝 (30%)」，嚴格在不侵犯策略進出場 Alpha 前提下動態調節開倉預算。
                </div>
                """),
                unsafe_allow_html=True
            )

            st.subheader("📊 11 大產業板塊與標的價格雙軸矩陣")
            st.caption("定期收盤掃描，整合 50MA 乖離 Z-Score、14D RSI 與『超買追高懲罰機制』")
            try:
                from modules.industry_engine import scan_industry_and_prices
                df_ind = scan_industry_and_prices()
                if not df_ind.empty:
                    st.dataframe(
                        df_ind[["代碼", "名稱", "最新價格 ($)", "單日漲跌 (%)", "相對 Alpha (%)", "14D RSI", "價格估值狀態"]],
                        use_container_width=True,
                        height=280
                    )
                else:
                    st.info("尚無即時產業價格快照，點擊單次輪詢即可生成。")
            except Exception as err:
                st.warning(f"產業價格矩陣加載異常: {err}")

        with col_right:
            st.subheader("📝 今日量化交易委託與成交結果 (Execution Blotter)")
            trade_logs = get_trade_logs()
            if not trade_logs.empty:
                st.dataframe(
                    trade_logs[["timestamp", "symbol", "action", "strategy_type", "audit_status"]].head(8),
                    use_container_width=True,
                    height=260
                )
            else:
                st.info("今日尚無自動交易成交紀錄。")

            st.subheader("📡 守護進程實時運行日誌 (Heartbeat Logs)")
            recent_logs = status_data.get("recent_logs", ["尚未收到日誌紀錄"])
            log_text = "\n".join(recent_logs)
            st.code(log_text if log_text else "暫無日誌", language="bash")

        st.markdown("---")

        # 5. 🌐 9 大多元資產 30 日滾動相關性熱圖 (30-Day Rolling Correlation Heatmap)
        st.subheader("🌐 9 大多元資產 30 日滾動相關性矩陣 (30-Day Rolling Correlation Heatmap)")
        st.caption("基於 Pearson 日收益率協方差：量化不同資產對 S&P 500 的避險對衝效果與分散化收益 (Diversification Benefits)")

        corr_df = fetch_multi_asset_correlation()
        if not corr_df.empty:
            col_heat, col_heat_desc = st.columns([1.6, 1.0])
            with col_heat:
                fig_corr = px.imshow(
                    corr_df,
                    text_auto=True,
                    color_continuous_scale="RdBu_r",
                    zmin=-1.0,
                    zmax=1.0,
                    aspect="auto",
                    labels=dict(color="相關係數 ρ")
                )
                fig_corr.update_layout(
                    template="plotly_dark",
                    height=400,
                    margin=dict(l=10, r=10, t=30, b=10),
                    xaxis=dict(tickangle=45)
                )
                st.plotly_chart(fig_corr, use_container_width=True)

            with col_heat_desc:
                st.markdown(
                    clean_html("""
                    <div style="background-color: #ffffff; border: 1px solid #e2e8f0; padding: 14px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                        <div style="font-size: 15px; font-weight: bold; color: #0f172a; margin-bottom: 10px; display: flex; align-items: center;">
                            📊 計量經濟學對衝解讀
                        </div>

                        <div style="background-color: #ecfdf5; border: 1px solid #d1fae5; border-left: 5px solid #10b981; padding: 10px 12px; border-radius: 6px; margin-bottom: 10px;">
                            <div style="font-weight: 700; color: #065f46; font-size: 13px; margin-bottom: 3px;">
                                🛡️ 負相關避險資產 (Negative Correlation)
                            </div>
                            <div style="font-size: 12px; color: #047857; line-height: 1.6;">
                                <code style="background:#d1fae5; color:#065f46; padding:1px 5px; border-radius:3px; font-weight:600;">TLT</code> (公債)、<code style="background:#d1fae5; color:#065f46; padding:1px 5px; border-radius:3px; font-weight:600;">/M6E</code> (微型歐元)、<code style="background:#d1fae5; color:#065f46; padding:1px 5px; border-radius:3px; font-weight:600;">/MCL</code> (原油) 與美股大盤呈顯著負相關或微弱負相關，在美股市場遭受流動性拋售時提供非對稱保護。
                            </div>
                        </div>

                        <div style="background-color: #fffbeb; border: 1px solid #fef3c7; border-left: 5px solid #f59e0b; padding: 10px 12px; border-radius: 6px; margin-bottom: 10px;">
                            <div style="font-weight: 700; color: #92400e; font-size: 13px; margin-bottom: 3px;">
                                ⚡ 高 Beta 進攻資產 (High Co-Movement)
                            </div>
                            <div style="font-size: 12px; color: #b45309; line-height: 1.6;">
                                <code style="background:#fef3c7; color:#92400e; padding:1px 5px; border-radius:3px; font-weight:600;">/MES</code>、<code style="background:#fef3c7; color:#92400e; padding:1px 5px; border-radius:3px; font-weight:600;">/MNQ</code>、<code style="background:#fef3c7; color:#92400e; padding:1px 5px; border-radius:3px; font-weight:600;">/M2K</code>、<code style="background:#fef3c7; color:#92400e; padding:1px 5px; border-radius:3px; font-weight:600;">/MBT</code> 彼此相關性高達 <b style="color:#78350f;">+0.70 ~ +0.95</b>，在牛市週期共振上漲，屬主要攻擊部位。
                            </div>
                        </div>

                        <div style="background-color: #f0f9ff; border: 1px solid #e0f2fe; border-left: 5px solid #0284c7; padding: 10px 12px; border-radius: 6px;">
                            <div style="font-weight: 700; color: #075985; font-size: 13px; margin-bottom: 3px;">
                                🪙 宏觀正交資產 (Orthogonal Diversifier)
                            </div>
                            <div style="font-size: 12px; color: #0369a1; line-height: 1.6;">
                                <code style="background:#e0f2fe; color:#075985; padding:1px 5px; border-radius:3px; font-weight:600;">/MGC</code> (微型黃金) 與股票指數相關性極低 (約 <b style="color:#0c4a6e;">+0.20</b>)，主要受實質利率 (TIPS) 與地緣政治主導，具備極佳資產配置分散化能力。
                            </div>
                        </div>
                    </div>
                    """),
                    unsafe_allow_html=True
                )
        else:
            st.info("相關性矩陣正在後台連線計算中，請稍候...")

        st.markdown("---")

        # 6. 下方：自動生成之研報庫歷史瀏覽器
        st.subheader("📚 自動研究報告與投研簡報庫 (Autonomous Research Archive)")
        st.caption("由守護進程每日/每小時定時分析、自動撰寫並存入資料庫的完整研究報告")

        reports_df = get_macro_reports(limit=20)
        if not reports_df.empty:
            report_options = [
                f"[{r['timestamp']}] {r['report_type']} - {r['title']}"
                for _, r in reports_df.iterrows()
            ]
            selected_rep_idx = st.selectbox("請選擇欲查閱之研究報告：", range(len(report_options)), format_func=lambda x: report_options[x])
            selected_row = reports_df.iloc[selected_rep_idx]

            with st.expander(f"📖 點擊展開研報全文：{selected_row['title']}", expanded=True):
                st.markdown(selected_row["content_markdown"])
                if selected_row.get("metrics_snapshot"):
                    with st.expander("🔍 檢視該報告結構化計量快照 (JSON)"):
                        try:
                            snap_json = json.loads(selected_row["metrics_snapshot"])
                            st.json(snap_json)
                        except Exception:
                            st.text(selected_row["metrics_snapshot"])
        else:
            st.info("資料庫中尚無歷史研報，守護進程定時輪詢後將自動產出。")

    render_live_sections()
