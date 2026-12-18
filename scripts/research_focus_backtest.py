#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | 4 檔正交主力標的 Walk-Forward 歷史回測研究引擎 (Phase A Research)
====================================================================================
研究標的：/MCL (CL=F), /M2K (RTY=F), /MGC (GC=F), TLT (TLT)
計量原則：
1. 嚴格無未來函數 (Zero Look-Ahead)：第 t 根 15M 收盤指標僅於第 t+1 根起掛單進場；
   1H 高時間框訊號嚴格使用「已收盤 1H K 線」向後對齊 (merge_asof direction='backward')。
2. 保守同根撮合假設：若同一根 15M K 線同時觸及停損與停利，一律保守判定「先掃停損」。
3. 真實交易摩擦：計入 IBKR 真實來回手續費 + 每邊 1 Tick（來回 2 Ticks）滑價。
4. 樣本內外切分 (IS/OOS Split)：將 60 日 15M 歷史數據依時間前後平分 50%/50%，
   檢驗各假說於樣本外 (OOS) 之穩健性與單樣本 t 檢定，杜絕事後過擬合。
"""

import math
import sys
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf
from scipy import stats

TARGET_DOLLAR_RISK = 200.0

FOCUS_SPECS: Dict[str, Dict[str, Any]] = {
    "/MCL": {
        "yf": "CL=F", "mult": 100.0, "tick": 0.01, "rt_comm_per_unit": 1.72,
        "k1": 0.6, "k2": 2.0, "k3": 3.0, "min_sl": 0.40,
        "q_min": 1, "q_max": 4, "lot_step": 1, "is_stk": False,
    },
    "/M2K": {
        "yf": "RTY=F", "mult": 5.0, "tick": 0.10, "rt_comm_per_unit": 1.22,
        "k1": 0.6, "k2": 1.8, "k3": 2.8, "min_sl": 4.0,
        "q_min": 1, "q_max": 5, "lot_step": 1, "is_stk": False,
    },
    "/MGC": {
        "yf": "GC=F", "mult": 10.0, "tick": 0.10, "rt_comm_per_unit": 1.92,
        "k1": 0.6, "k2": 1.8, "k3": 2.8, "min_sl": 4.0,
        "q_min": 1, "q_max": 3, "lot_step": 1, "is_stk": False,
    },
    "TLT": {
        "yf": "TLT", "mult": 1.0, "tick": 0.01, "rt_comm_per_unit": 0.01,
        "k1": 0.6, "k2": 2.0, "k3": 3.0, "min_sl": 0.40,
        "q_min": 100, "q_max": 300, "lot_step": 50, "is_stk": True,
    },
}


def compute_wilder_atr_adx(df: pd.DataFrame, period: int = 14) -> Tuple[pd.Series, pd.Series]:
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    close = df["Close"].astype(float)
    prev_close = close.shift(1)

    tr = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, adjust=False).mean()

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr.replace(0, np.nan)
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr.replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx = dx.ewm(alpha=1.0 / period, adjust=False).mean().fillna(0.0)
    return atr.bfill(), adx


def _clean_yf_ohlcv(raw: pd.DataFrame) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame()
    df = raw.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert("Asia/Taipei")
    return df.sort_index()


def fetch_symbol_data(yf_sym: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    raw_15m = yf.download(yf_sym, period="60d", interval="15m", progress=False, auto_adjust=False)
    raw_1h = yf.download(yf_sym, period="120d", interval="1h", progress=False, auto_adjust=False)
    df15 = _clean_yf_ohlcv(raw_15m)
    df1h = _clean_yf_ohlcv(raw_1h)
    if df15.empty:
        return df15, df1h

    df15["ema50"] = df15["Close"].ewm(span=50, adjust=False).mean()
    df15["atr"], df15["adx"] = compute_wilder_atr_adx(df15, 14)

    if not df1h.empty:
        df1h["ema50_1h"] = df1h["Close"].ewm(span=50, adjust=False).mean()
        # 嚴格使用已收盤之 1H K 線 (將 1H bar 時間戳向後平移 +60 分鐘作為「可觀測時間」)
        h_obs = pd.DataFrame(
            {
                "obs_ts": (df1h.index + pd.Timedelta(hours=1)).astype("datetime64[ns, Asia/Taipei]"),
                "close_1h": df1h["Close"].values,
                "ema50_1h": df1h["ema50_1h"].values,
            }
        ).sort_values("obs_ts")
        m_left = df15.reset_index().rename(columns={df15.index.name or "Datetime": "ts"})
        if "ts" not in m_left.columns:
            m_left = m_left.rename(columns={m_left.columns[0]: "ts"})
        m_left["ts"] = m_left["ts"].astype("datetime64[ns, Asia/Taipei]")
        merged = pd.merge_asof(
            m_left.sort_values("ts"),
            h_obs,
            left_on="ts",
            right_on="obs_ts",
            direction="backward",
        ).set_index("ts")
        df15["htf_dir"] = np.where(
            merged["close_1h"] > merged["ema50_1h"],
            1,
            np.where(merged["close_1h"] < merged["ema50_1h"], -1, 0),
        )
    else:
        df15["htf_dir"] = 0

    return df15, df1h


def is_us_rth_tpe(ts: pd.Timestamp) -> bool:
    """對齊 daemon_auto_trader.py：台北時間 21:30 ~ 05:00，並排除週六 >=05:00 與週日與週一 <07:00。"""
    wd = ts.weekday()
    mins = ts.hour * 60 + ts.minute
    if (wd == 5 and mins >= 300) or wd == 6 or (wd == 0 and mins < 420):
        return False
    return mins >= 1290 or mins < 300


def is_weekend_cutoff_tpe(ts: pd.Timestamp) -> bool:
    return ts.weekday() == 5 and (3 <= ts.hour < 5)


def is_friday_flatten_bar(ts: pd.Timestamp) -> bool:
    """週六 04:30 ~ 04:45 TST (美股週五收盤前最後 15~30 分鐘)。"""
    return ts.weekday() == 5 and ts.hour == 4 and ts.minute >= 30


def run_backtest(
    df: pd.DataFrame,
    spec: Dict[str, Any],
    adx_min: float = 20.0,
    require_htf_1h: bool = False,
    allow_chase: bool = True,
    k2_override: Optional[float] = None,
    k3_override: Optional[float] = None,
    flatten_friday_close: bool = False,
    avoid_eia_wed_2230: bool = False,
) -> pd.DataFrame:
    if df.empty or len(df) < 60:
        return pd.DataFrame()

    mult = spec["mult"]
    tick = spec["tick"]
    rt_comm = spec["rt_comm_per_unit"]
    k1_base = spec["k1"]
    k2 = k2_override if k2_override is not None else spec["k2"]
    k3 = k3_override if k3_override is not None else spec["k3"]
    min_sl = spec["min_sl"]
    q_min, q_max, lot_step = spec["q_min"], spec["q_max"], spec["lot_step"]
    is_stk = spec["is_stk"]

    def rtick(p: float) -> float:
        return round(round(p / tick) * tick, 6)

    trades: List[Dict[str, Any]] = []
    pos_dir = 0  # +1 LONG, -1 SHORT, 0 FLAT
    entry_px = 0.0
    sl_px = 0.0
    tp_px = 0.0
    qty = 0.0
    entry_ts: Optional[pd.Timestamp] = None
    entry_atr = 0.0
    be_triggered = False

    pending_dir = 0
    pending_limit = 0.0
    pending_sl_dist = 0.0
    pending_tp_dist = 0.0
    pending_qty = 0.0
    pending_atr = 0.0
    pending_bars_left = 0

    cooldown_until: Optional[pd.Timestamp] = None
    session_counts: Dict[str, int] = {}

    idxs = df.index
    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    ema50s = df["ema50"].values
    atrs = df["atr"].values
    adxs = df["adx"].values
    htf_dirs = df["htf_dir"].values

    for i in range(55, len(df)):
        ts = idxs[i]
        o, h, l, c = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i])
        atr = float(atrs[i])
        adx = float(adxs[i])
        ema = float(ema50s[i])
        htf_d = int(htf_dirs[i])

        # 1. 檢查既有部位是否觸及 SL / TP / 週五收盤強平 / 反向體制沖銷
        if pos_dir != 0:
            exit_px = None
            exit_reason = None

            if pos_dir == 1:
                hit_sl = l <= sl_px
                hit_tp = h >= tp_px
                if hit_sl:
                    exit_px = min(o, sl_px)  # 跳空穿越時依開盤價成交
                    exit_reason = "BE_SL" if be_triggered else "SL"
                elif hit_tp:
                    exit_px = max(o, tp_px)
                    exit_reason = "TP"
            else:
                hit_sl = h >= sl_px
                hit_tp = l <= tp_px
                if hit_sl:
                    exit_px = max(o, sl_px)
                    exit_reason = "BE_SL" if be_triggered else "SL"
                elif hit_tp:
                    exit_px = min(o, tp_px)
                    exit_reason = "TP"

            # 週五尾盤強制平倉（若啟用）
            if exit_px is None and flatten_friday_close and is_friday_flatten_bar(ts):
                exit_px = c
                exit_reason = "FRI_FLAT"

            # 體制反轉智能沖銷（同 daemon_auto_trader.py，於 US_RTH 檢查）
            if exit_px is None and is_us_rth_tpe(ts):
                band = 0.25 * atr
                reg_dir = 1 if c > ema + band else (-1 if c < ema - band else 0)
                if reg_dir != 0 and reg_dir == -pos_dir:
                    exit_px = c
                    exit_reason = "NET_REV"

            if exit_px is not None:
                gross = (exit_px - entry_px) * pos_dir * qty * mult
                # 保守雙邊滑價 (來回 2 ticks) + 真實來回手續費
                slippage = 2.0 * tick * qty * mult
                comm = rt_comm * qty
                net = gross - comm - slippage
                hold_min = (ts - entry_ts).total_seconds() / 60.0 if entry_ts is not None else 0.0
                trades.append(
                    {
                        "entry_ts": entry_ts,
                        "exit_ts": ts,
                        "dir": "LONG" if pos_dir == 1 else "SHORT",
                        "qty": qty,
                        "gross_pnl": gross,
                        "comm": comm,
                        "slippage": slippage,
                        "net_pnl": net,
                        "hold_min": hold_min,
                        "exit_reason": exit_reason,
                    }
                )
                pos_dir = 0
                be_triggered = False
                cooldown_until = ts + pd.Timedelta(minutes=45)
                continue

            # 若未平倉，依當根收盤檢查動態 ATR 保本（下根生效）
            if not be_triggered:
                trig_dist = max(1.5 * entry_atr, 0.85 * min_sl)
                be_buf = max(0.25 * entry_atr, 2.0 * tick)
                if pos_dir == 1 and (c - entry_px) >= trig_dist:
                    new_sl = rtick(entry_px + be_buf)
                    if new_sl > sl_px:
                        sl_px = new_sl
                        be_triggered = True
                elif pos_dir == -1 and (entry_px - c) >= trig_dist:
                    new_sl = rtick(entry_px - be_buf)
                    if new_sl < sl_px:
                        sl_px = new_sl
                        be_triggered = True
            continue

        # 2. 若有未成交限價母單（最長存活 20 分鐘 ≈ 2 根 15M bar）
        if pending_dir != 0:
            filled = False
            if pending_dir == 1 and l <= pending_limit:
                fill_px = min(o, pending_limit)
                filled = True
            elif pending_dir == -1 and h >= pending_limit:
                fill_px = max(o, pending_limit)
                filled = True

            if filled:
                pos_dir = pending_dir
                entry_px = fill_px
                qty = pending_qty
                entry_atr = pending_atr
                entry_ts = ts
                be_triggered = False
                if pos_dir == 1:
                    sl_px = rtick(entry_px - pending_sl_dist)
                    tp_px = rtick(entry_px + pending_tp_dist)
                else:
                    sl_px = rtick(entry_px + pending_sl_dist)
                    tp_px = rtick(entry_px - pending_tp_dist)
                pending_dir = 0
                pending_bars_left = 0
                continue
            else:
                pending_bars_left -= 1
                if pending_bars_left <= 0:
                    pending_dir = 0

        # 3. 產生新開倉限價訊號（於本根收盤決定，最快下一根撮合）
        if pos_dir == 0 and pending_dir == 0:
            if not is_us_rth_tpe(ts):
                continue
            if is_weekend_cutoff_tpe(ts):
                continue
            if is_stk and ts.hour == 4:
                continue
            if cooldown_until is not None and ts < cooldown_until:
                continue
            # 避開週三晚間 EIA 原油庫存公佈前後窗 (冬令 23:30 / 夏令 22:30 -> 22:15~23:45)
            if avoid_eia_wed_2230 and ts.weekday() == 2 and ((ts.hour == 22 and ts.minute >= 15) or ts.hour == 23):
                continue

            ref_date = (ts - pd.Timedelta(days=1)).strftime("%Y-%m-%d") if ts.hour < 5 else ts.strftime("%Y-%m-%d")
            max_sess = 2 if is_stk else 3
            if session_counts.get(ref_date, 0) >= max_sess:
                continue

            if adx < adx_min:
                continue

            band = 0.25 * atr
            sig_dir = 1 if c > ema + band else (-1 if c < ema - band else 0)
            if sig_dir == 0:
                continue
            if require_htf_1h and htf_d != sig_dir:
                continue

            # 進場緩衝計算（對齊 daemon_auto_trader.py）
            if allow_chase and adx >= 32.0 and abs(c - ema) >= 1.0 * atr:
                eff_k1 = 0.15
            elif allow_chase and adx >= 30.0:
                eff_k1 = max(0.20, round(k1_base * 0.50, 2))
            else:
                eff_k1 = k1_base

            buf = eff_k1 * atr
            sl_d = max(k2 * atr, min_sl)
            tp_d = max(k3 * atr, min_sl * 1.5)

            raw_q = math.floor(TARGET_DOLLAR_RISK / max(sl_d * mult, 1e-6))
            stepped_q = max(q_min, min(q_max, (raw_q // lot_step) * lot_step))
            if stepped_q < q_min:
                stepped_q = q_min

            pending_dir = sig_dir
            pending_limit = rtick(c - buf) if sig_dir == 1 else rtick(c + buf)
            pending_sl_dist = sl_d
            pending_tp_dist = tp_d
            pending_qty = float(stepped_q)
            pending_atr = atr
            pending_bars_left = 2
            session_counts[ref_date] = session_counts.get(ref_date, 0) + 1

    return pd.DataFrame(trades)


def summarize_trades(tdf: pd.DataFrame) -> Dict[str, Any]:
    if tdf is None or tdf.empty:
        return {"N": 0, "WR%": 0.0, "Net$": 0.0, "PF": 0.0, "Payoff": 0.0, "MaxDD$": 0.0, "p_val": 1.0, "lt60_Net$": 0.0}
    vals = tdf["net_pnl"].values
    n = len(vals)
    wins = vals[vals > 0]
    losses = vals[vals < 0]
    wr = len(wins) / n * 100.0
    net = float(vals.sum())
    gw = float(wins.sum()) if len(wins) else 0.0
    gl = float(abs(losses.sum())) if len(losses) else 0.0
    pf = gw / gl if gl > 0 else (99.0 if gw > 0 else 0.0)
    aw = float(wins.mean()) if len(wins) else 0.0
    al = float(abs(losses.mean())) if len(losses) else 0.0
    payoff = aw / al if al > 0 else 0.0
    eq = np.cumsum(vals)
    peak = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    max_dd = float(np.min(eq - peak))
    _, p_val = stats.ttest_1samp(vals, 0.0) if (n > 2 and vals.std(ddof=1) > 0) else (np.nan, 1.0)
    lt60 = float(tdf[tdf["hold_min"] < 60.0]["net_pnl"].sum())
    return {
        "N": n, "WR%": round(wr, 1), "Net$": round(net, 1),
        "PF": round(pf, 2), "Payoff": round(payoff, 2),
        "MaxDD$": round(max_dd, 1), "p_val": round(float(p_val), 3),
        "lt60_Net$": round(lt60, 1),
    }


def main():
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")

    hypotheses = [
        ("H0_Baseline", dict(adx_min=20.0, require_htf_1h=False, allow_chase=True)),
        ("H1_HTF_1H", dict(adx_min=20.0, require_htf_1h=True, allow_chase=True)),
        ("H2_ADX25", dict(adx_min=25.0, require_htf_1h=False, allow_chase=True)),
        ("H3_NoChase", dict(adx_min=20.0, require_htf_1h=False, allow_chase=False)),
        ("H4_WideSL2.4", dict(adx_min=20.0, require_htf_1h=False, allow_chase=True, k2_override=2.4, k3_override=3.6)),
        ("H5_1H+NoChase", dict(adx_min=20.0, require_htf_1h=True, allow_chase=False)),
        ("H6_FriFlatten", dict(adx_min=20.0, require_htf_1h=False, allow_chase=True, flatten_friday_close=True)),
    ]

    for sym, spec in FOCUS_SPECS.items():
        df15, _ = fetch_symbol_data(spec["yf"])
        if df15.empty:
            print(f"[{sym}] NO DATA")
            continue
        mid_ts = df15.index[len(df15) // 2]
        print(f"\n==================== {sym} ({spec['yf']}) | 15M bars={len(df15)} ({df15.index[0].strftime('%Y-%m-%d')} ~ {df15.index[-1].strftime('%Y-%m-%d')}) | Split={mid_ts.strftime('%Y-%m-%d')} ====================")
        rows = []
        extra = [("H7_NoEIA_Wed", dict(adx_min=20.0, require_htf_1h=False, allow_chase=True, avoid_eia_wed_2230=True))] if sym == "/MCL" else []
        for h_name, kwargs in hypotheses + extra:
            tdf = run_backtest(df15, spec, **kwargs)
            full_s = summarize_trades(tdf)
            is_s = summarize_trades(tdf[tdf["entry_ts"] < mid_ts]) if not tdf.empty else summarize_trades(tdf)
            oos_s = summarize_trades(tdf[tdf["entry_ts"] >= mid_ts]) if not tdf.empty else summarize_trades(tdf)
            rows.append(
                {
                    "Hypothesis": h_name,
                    "N": full_s["N"],
                    "WR%": full_s["WR%"],
                    "Full_Net$": full_s["Net$"],
                    "Full_PF": full_s["PF"],
                    "Payoff": full_s["Payoff"],
                    "MaxDD$": full_s["MaxDD$"],
                    "p_val": full_s["p_val"],
                    "IS_Net$": is_s["Net$"],
                    "IS_PF": is_s["PF"],
                    "OOS_N": oos_s["N"],
                    "OOS_Net$": oos_s["Net$"],
                    "OOS_PF": oos_s["PF"],
                    "<60m_Net$": full_s["lt60_Net$"],
                }
            )
        print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
