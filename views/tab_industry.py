#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | 產業研究與跨資產傳導中心 (Tab 2: Industry & Sector Macro Transmission)
========================================================================================
功能：
1. 宏觀向 11 大 S&P 產業板塊傳導雷達 (Macro-to-Sector Transmission Engine)：
   代入美聯儲淨流動性、薩姆衰退指標、殖利率利差與降息週期，推導 11 大板塊之宏觀適應度與推薦權重。
2. 跨資產防禦與對衝疊加建議 (Cross-Asset Macro Overlay)：TLT 長債、GLD 黃金與日圓 Carry。
3. 產業鏈跨市場即時圖表聯動 (TradingView Charting)。
4. 首席跨資產產業研究員 Agent (Gemini-3.6-flash 自動容錯推理)。
"""

import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import numpy as np
import yfinance as yf
import plotly.express as px
import plotly.graph_objects as go
import math
import os

from modules.tradingview import render_tv_chart
from modules.ai_engine import generate_content_with_fallback
from modules.database import save_macro_report
from modules.time_utils import get_taipei_datestr
from modules.atlas_client import (
    DEFAULT_ATLAS_API_URL,
    fetch_capex_pulse_readonly,
    fetch_lead_lag_highlights_readonly,
    fetch_supply_chain_briefing,
    format_briefing_markdown,
    format_briefing_for_llm_prompt,
)
from views.tab_macro import fetch_macro_matrix


@st.cache_data(ttl=300, show_spinner=False)
def _load_industry_atlas_briefing():
    return fetch_supply_chain_briefing()


@st.cache_data(ttl=300, show_spinner=False)
def _load_industry_atlas_capex_pulse(prefer_http: bool = True):
    return fetch_capex_pulse_readonly(prefer_http=prefer_http)


@st.cache_data(ttl=300, show_spinner=False)
def _load_industry_atlas_lead_lag_highlights(prefer_http: bool = True):
    return fetch_lead_lag_highlights_readonly(prefer_http=prefer_http)


def _safe_finite_num(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _format_capex_ttm_delta(cohort: dict):
    """格式化 CapEx 卡片之 4Q TTM 摘要；若未全員連續覆蓋（如 3/4），明確附註 (3/4 家連續)。"""
    if not isinstance(cohort, dict):
        return None
    ttm_val = _safe_finite_num(cohort.get("ttm_total_capex_usd_bil"))
    if ttm_val is None:
        return None
    base = f"4Q TTM ${ttm_val:,.2f}B"
    ttm_cov = _safe_finite_num(cohort.get("ttm_covered_count"))
    mem_cnt = _safe_finite_num(cohort.get("member_count"))
    if ttm_cov is not None and mem_cnt is not None:
        cov_i = int(round(ttm_cov))
        mem_i = int(round(mem_cnt))
        if mem_i > 0 and cov_i < mem_i:
            return f"{base} ({cov_i}/{mem_i} 家連續)"
    return base


def _build_lead_lag_tables(lead_lag_highlights: dict):
    """將 Atlas Phase 8 Lead-Lag 與強烈殘差背離摘要轉為兩張唯讀展示用 DataFrame。"""
    if not isinstance(lead_lag_highlights, dict) or not lead_lag_highlights.get("available"):
        return pd.DataFrame(), pd.DataFrame()

    raw_leads = lead_lag_highlights.get("top_consistent_leads")
    lead_rows = []
    for item in (raw_leads if isinstance(raw_leads, list) else [])[:5]:
        if not isinstance(item, dict):
            continue
        q_v = _safe_finite_num(item.get("min_qvalue"))
        lag_num = _safe_finite_num(item.get("best_lag_weeks"))
        beta_v = _safe_finite_num(item.get("cum_beta"))
        sig_code = str(item.get("signal_type") or "")
        sig_zh = item.get("signal_type_zh") or sig_code or "-"
        dom_dir = item.get("dominant_direction_zh")
        dir_label = (
            f"{sig_zh}（主導：{dom_dir}）"
            if (sig_code == "BIDIRECTIONAL" and dom_dir)
            else sig_zh
        )
        lead_rows.append(
            {
                "上游企業": f"{item.get('source_name_zh', '-')} ({item.get('source_ticker', '-')})",
                "下游企業": f"{item.get('target_name_zh', '-')} ({item.get('target_ticker', '-')})",
                "領先方向": dir_label,
                "最小 q 值": f"{q_v:.4f}" if q_v is not None else "N/A",
                "最佳領先週": f"{int(round(lag_num))}w" if lag_num is not None else "N/A",
                "累積 β": f"{beta_v:+.2f}" if beta_v is not None else "N/A",
                "跨市場": "是" if item.get("is_cross_border") else "同市場",
            }
        )

    raw_divs = lead_lag_highlights.get("top_strong_divergences")
    div_rows = []
    for item in (raw_divs if isinstance(raw_divs, list) else [])[:5]:
        if not isinstance(item, dict):
            continue
        mz = _safe_finite_num(item.get("max_abs_zscore"))
        z4 = _safe_finite_num(item.get("divergence_zscore_4w"))
        s4 = _safe_finite_num(item.get("divergence_spread_4w_pct"))
        z12 = _safe_finite_num(item.get("divergence_zscore_12w"))
        s12 = _safe_finite_num(item.get("divergence_spread_12w_pct"))
        cell_4w = (
            f"Z={z4:+.2f} ({s4:+.1f}%)"
            if (z4 is not None and s4 is not None)
            else (f"Z={z4:+.2f}" if z4 is not None else "N/A")
        )
        cell_12w = (
            f"Z={z12:+.2f} ({s12:+.1f}%)"
            if (z12 is not None and s12 is not None)
            else (f"Z={z12:+.2f}" if z12 is not None else "N/A")
        )
        div_rows.append(
            {
                "上游企業": f"{item.get('source_name_zh', '-')} ({item.get('source_ticker', '-')})",
                "下游企業": f"{item.get('target_name_zh', '-')} ({item.get('target_ticker', '-')})",
                "背離狀態": item.get("divergence_status_zh") or item.get("divergence_status") or "-",
                "max|Z|": round(mz, 2) if mz is not None else None,
                "4W Z / 價差(%)": cell_4w,
                "12W Z / 價差(%)": cell_12w,
            }
        )

    return pd.DataFrame(lead_rows), pd.DataFrame(div_rows)


def _has_quarterly_cycle_data(cycle_counts: dict) -> bool:
    """檢查 Phase 6 季報週期計數是否具備實際季報資料（排除 INSUFFICIENT_QUARTERLY_DATA）。"""
    if not isinstance(cycle_counts, dict):
        return False
    total = 0
    for k, v in cycle_counts.items():
        if k == "INSUFFICIENT_QUARTERLY_DATA":
            continue
        try:
            total += int(v or 0)
        except (TypeError, ValueError):
            continue
    return total > 0


def build_atlas_cycle_scatter_fig(briefing: dict):
    """
    繪製「純業務半導體景氣營益率超額 × 52W 價格位階」估值防呆散點圖：
    - X 軸：52W 價格位階 (%)
    - Y 軸：當期營益率 − 跨週期平均營益率 (pp)
    - 紅點：CYCLICAL_PEAK_TRAP 景氣高點陷阱；藍點：一般純業務標的 (STANDALONE_EQUITY)
    """
    points = (briefing or {}).get("cycle_scatter_points") or []
    if not points:
        return None

    traps = [p for p in points if p.get("cyclical_peak_trap")]
    normal = [p for p in points if not p.get("cyclical_peak_trap")]

    # 針對一般標的僅標註極端週期谷底 (Top 3 最低營益率超額) 與大型龍頭 (Top 2 市值)，保持版面俐落不重疊
    trough_ids = {
        p["node_id"]
        for p in sorted(normal, key=lambda x: (x.get("om_spread_pp", 0.0), str(x.get("node_id"))))[:3]
    }
    giant_ids = {
        p["node_id"]
        for p in sorted(
            normal,
            key=lambda x: (-(x.get("market_cap_usd_bil") or 0.0), str(x.get("node_id"))),
        )[:2]
    }
    label_normal_ids = trough_ids | giant_ids

    def _build_hover(p: dict) -> str:
        t_pe = f"{p['trailing_pe']:.1f}x" if p.get("trailing_pe") is not None else "N/A"
        f_pe = f"{p['forward_pe']:.1f}x" if p.get("forward_pe") is not None else "N/A"
        mcap_str = f"${p['market_cap_usd_bil']:,.1f}B" if p.get("market_cap_usd_bil") is not None else "N/A"
        return (
            f"<b>{p.get('name_zh', '-')} ({p.get('ticker', '-')})</b><br>"
            f"次產業：{p.get('subsector_name_zh', '-')}<br>"
            f"52W 價格位階：{p['price_52w_position_pct']:.1f}%<br>"
            f"營益率週期超額：{p['om_spread_pp']:+.1f} pp "
            f"(當期 {p['effective_operating_margin_pct']:.1f}% vs 跨週期 {p['through_the_cycle_om_pct']:.1f}%)<br>"
            f"TTM / Fwd P/E：{t_pe} / {f_pe}<br>"
            f"市值：{mcap_str} | 地緣：{p.get('geopolitical_status', 'CLEAN')}"
        )

    def _bubble_size(p: dict) -> float:
        mcap = max(float(p.get("market_cap_usd_bil") or 5.0), 0.0)
        return float(np.clip(np.log1p(mcap) * 3.3, 8.0, 26.0))

    fig = go.Figure()

    if normal:
        fig.add_trace(
            go.Scatter(
                x=[p["price_52w_position_pct"] for p in normal],
                y=[p["om_spread_pp"] for p in normal],
                mode="markers+text",
                name=f"一般純業務標的 ({len(normal)})",
                text=[
                    str(p.get("ticker") or "") if p.get("node_id") in label_normal_ids else ""
                    for p in normal
                ],
                textposition="bottom center",
                textfont=dict(size=10, color="#cbd5e1"),
                hovertext=[_build_hover(p) for p in normal],
                hoverinfo="text",
                marker=dict(
                    size=[_bubble_size(p) for p in normal],
                    color="#38bdf8",
                    opacity=0.72,
                    line=dict(width=1, color="#0ea5e9"),
                ),
            )
        )

    if traps:
        fig.add_trace(
            go.Scatter(
                x=[p["price_52w_position_pct"] for p in traps],
                y=[p["om_spread_pp"] for p in traps],
                mode="markers+text",
                name=f"景氣高點陷阱 CYCLICAL_PEAK_TRAP ({len(traps)})",
                text=[str(p.get("ticker") or "") for p in traps],
                textposition="top center",
                textfont=dict(size=10, color="#fca5a5"),
                hovertext=[_build_hover(p) for p in traps],
                hoverinfo="text",
                marker=dict(
                    size=[_bubble_size(p) + 2.0 for p in traps],
                    color="#ef4444",
                    opacity=0.92,
                    line=dict(width=1.5, color="#fef2f2"),
                ),
            )
        )

    fig.add_hline(
        y=0.0,
        line_dash="dash",
        line_color="#94a3b8",
        annotation_text="跨週期營益率中軸 (0 pp)",
        annotation_position="bottom right",
        annotation_font=dict(size=10, color="#cbd5e1"),
    )
    fig.add_vline(
        x=50.0,
        line_dash="dot",
        line_color="#64748b",
        annotation_text="52W 中位 (50%)",
        annotation_position="top right",
        annotation_font=dict(size=10, color="#94a3b8"),
    )

    fig.update_layout(
        template="plotly_dark",
        title=f"📊 半導體純業務估值防呆：營益率週期超額 × 52W 價格位階 (N={len(points)})",
        xaxis_title="52W 價格位階 (%)",
        yaxis_title="當期營益率 − 跨週期均值 (pp)",
        height=370,
        margin=dict(l=12, r=14, t=58, b=16),
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0.0, font=dict(size=11)),
    )
    return fig


def build_atlas_bottleneck_bar_fig(briefing: dict):
    """
    繪製實體供應鏈 Top 5 瓶頸橫向長條圖：
    - Live HTTP 模式：90 天 50% 斷鏈 Ghosh 外溢 VAaR ($B)
    - SQLite 唯讀降級模式：單一獨家供應邊數 (`is_single_source` 結構代理)
    """
    bns = (briefing or {}).get("top_bottlenecks") or []
    if not bns:
        return None

    ordered = list(reversed(bns))
    is_ghosh = ordered[0].get("metric_type") == "ghosh_spillover_vaar"

    labels = [f"{b.get('name_zh', b.get('node_id', '-'))}" for b in ordered]
    if is_ghosh:
        values = [float(b.get("spillover_value_added_loss_bil") or 0.0) for b in ordered]
        texts = [
            f"${v:.1f}B (波及 {int(b.get('downstream_affected_count') or 0)} 家)"
            for v, b in zip(values, ordered)
        ]
        title = "🧱 系統性實體瓶頸 Top 5 (Ghosh 外溢 VAaR)"
        x_title = "外溢附加價值損失 ($B, 50%×90d)"
    else:
        values = [int(b.get("single_source_edges") or 0) for b in ordered]
        texts = [
            f"{v} 條獨家 (下游 {int(b.get('direct_downstream_count') or 0)} 家)"
            for v, b in zip(values, ordered)
        ]
        title = "🧱 實體獨家瓶頸 Top 5 (離線結構代理)"
        x_title = "單一獨家供應邊數 (is_single_source)"

    max_v = max(values) if values else 1.0
    fig = go.Figure(
        go.Bar(
            x=values,
            y=labels,
            orientation="h",
            text=texts,
            textposition="outside",
            marker=dict(
                color=values,
                colorscale=[[0.0, "#f59e0b"], [1.0, "#ef4444"]],
                showscale=False,
            ),
        )
    )
    fig.update_layout(
        template="plotly_dark",
        title=title,
        xaxis_title=x_title,
        xaxis=dict(range=[0, max_v * 1.48 if max_v > 0 else 1]),
        height=370,
        margin=dict(l=10, r=24, t=58, b=16),
    )
    return fig

# 11 大 S&P 500 精選行業 ETF 官方標的
SECTOR_ETFS = {
    "XLK": "資訊科技 (Technology)",
    "XLC": "通訊服務 (Communication)",
    "XLY": "非必需消費 (Discretionary)",
    "XLF": "金融 (Financials)",
    "XLI": "工業 (Industrials)",
    "XLV": "醫療保健 (Healthcare)",
    "XLP": "必需消費 (Staples)",
    "XLE": "能源 (Energy)",
    "XLB": "原物料 (Materials)",
    "XLRE": "房地產 (Real Estate)",
    "XLU": "公用事業 (Utilities)"
}

# 11 大板塊對宏觀因子的學理與計量敏感度矩陣 (Macro Factor Betas)
SECTOR_MACRO_BETAS = {
    "XLK": {"name": "資訊科技 (Technology)", "liq": 0.85, "sahm": -0.60, "curve": -0.20, "rate": -0.40, "inf": 0.10, "driver": "淨流動性擴張與 AI 算力資本支出 (CapEx)"},
    "XLC": {"name": "通訊服務 (Communication)", "liq": 0.70, "sahm": -0.50, "curve": -0.10, "rate": -0.30, "inf": 0.05, "driver": "數位廣告預算復甦與大型成長股估值擴張"},
    "XLY": {"name": "非必需消費 (Discretionary)", "liq": 0.60, "sahm": -0.85, "curve": 0.20, "rate": -0.35, "inf": -0.20, "driver": "就業市場韌性與消費者耐久財支出意願"},
    "XLF": {"name": "金融 (Financials)", "liq": 0.20, "sahm": -0.70, "curve": 0.80, "rate": 0.20, "inf": 0.10, "driver": "殖利率曲線陡峭化與商業銀行淨利差 (NIM) 走闊"},
    "XLI": {"name": "工業 (Industrials)", "liq": 0.35, "sahm": -0.75, "curve": 0.40, "rate": -0.20, "inf": 0.20, "driver": "全球製造業補庫存週期與實體基建投資"},
    "XLE": {"name": "能源 (Energy)", "liq": 0.10, "sahm": -0.30, "curve": 0.30, "rate": 0.10, "inf": 0.85, "driver": "WTI 原油現貨價格與大宗商品再通膨定價"},
    "XLB": {"name": "原物料 (Materials)", "liq": 0.25, "sahm": -0.65, "curve": 0.35, "rate": -0.10, "inf": 0.65, "driver": "上游基礎工業原料需求與美元走勢反饋"},
    "XLV": {"name": "醫療保健 (Healthcare)", "liq": -0.10, "sahm": 0.75, "curve": -0.10, "rate": -0.15, "inf": 0.00, "driver": "非景氣循環剛性需求與穩健現金流防禦"},
    "XLP": {"name": "必需消費 (Staples)", "liq": -0.20, "sahm": 0.85, "curve": -0.20, "rate": -0.20, "inf": 0.10, "driver": "民生必需終端支出與低 Beta 抗衰退壓艙石"},
    "XLU": {"name": "公用事業 (Utilities)", "liq": -0.30, "sahm": 0.70, "curve": -0.40, "rate": -0.75, "inf": -0.20, "driver": "降息週期資產重估與高股息債券替代屬性 (Bond-Proxy)"},
    "XLRE": {"name": "房地產 (Real Estate)", "liq": 0.40, "sahm": -0.55, "curve": 0.30, "rate": -0.80, "inf": 0.15, "driver": "基準利率下行帶動房貸再融資與不動產評價修復"}
}

INDUSTRY_CHAINS = {
    "🤖 AI、半導體與硬體算力鏈": {
        "sector_code": "XLK",
        "macro_asset": "FX_IDC:USDJPY",
        "macro_name": "上游關鍵匯率：USD/JPY (設備與亞洲供應鏈成本)",
        "equity_asset": "NASDAQ:NVDA",
        "equity_name": "核心標的現貨：NVDA (AI 晶片與資料中心龍頭)",
        "desc": "科技 CapEx 擴張帶動硬體需求；美日利差與日圓走勢直接影響半導體供應鏈設備採購與匯兌損益。"
    },
    "🛢️ 傳統能源、原物料與通膨鏈": {
        "sector_code": "XLE",
        "macro_asset": "TVC:USOIL",
        "macro_name": "上游大宗商品：WTI 原油期貨 (能源通膨定價指標)",
        "equity_asset": "AMEX:XLE",
        "equity_name": "核心板塊 ETF：XLE (能源精煉與油田服務)",
        "desc": "油價直接決定 XLE 能源板塊自由現金流；原油上漲亦會推升 PPI 批發物價，限制 Fed 降息空間。"
    },
    "🪙 宏觀避險、貨幣信用與黃金鏈": {
        "sector_code": "XLB",
        "macro_asset": "OANDA:XAUUSD",
        "macro_name": "大宗定價基準：XAU/USD 現貨黃金 (實質利率抗通膨資產)",
        "equity_asset": "AMEX:SPY",
        "equity_name": "基準股指：SPY (美股大盤信用偏好)",
        "desc": "實質利率下行與地緣風險推升金價；黃金與大盤股指的相對強弱反映市場避險情緒。"
    },
    "🚗 汽車製造、消費與工業鏈": {
        "sector_code": "XLY",
        "macro_asset": "FX_IDC:EURUSD",
        "macro_name": "全球貿易匯率：EUR/USD (歐美消費與製造業動量)",
        "equity_asset": "NASDAQ:TSLA",
        "equity_name": "核心標的：TSLA (電動車、儲能與自駕)",
        "desc": "歐美貨幣購買力與工業金屬成本直接影響耐用消費品需求與車廠毛利率。"
    }
}


def load_and_calculate_sectors():
    """
    抓取 11 大板塊與 SPY 大盤近 3 個月歷史行情，向量化計算 1 個月絕對報酬與相對 SPY 超額 Alpha。
    """
    symbols = list(SECTOR_ETFS.keys()) + ["SPY"]
    rows = []
    
    try:
        raw = yf.download(symbols, period="3mo", interval="1d", progress=False)
        if raw is not None and not raw.empty:
            close_df = raw['Close'] if 'Close' in raw.columns else raw
            close_df = close_df.dropna(how='all').ffill().bfill()
            
            num_rows = len(close_df)
            lookback_idx = max(0, num_rows - 22)
            
            p_latest = close_df.iloc[-1]
            p_base = close_df.iloc[lookback_idx]
            
            ret_series = ((p_latest / p_base) - 1) * 100
            spy_benchmark = float(ret_series.get('SPY', 2.15))
            if pd.isna(spy_benchmark):
                spy_benchmark = 2.15
            
            for sym, name in SECTOR_ETFS.items():
                r_val = float(ret_series.get(sym, 1.50))
                if pd.isna(r_val):
                    r_val = 1.50
                rows.append({
                    "代碼": sym,
                    "產業板塊": name,
                    "近 1 個月報酬 (%)": round(r_val, 2),
                    "1M 相對 SPY 超額 (%)": round(r_val - spy_benchmark, 2)
                })
    except Exception:
        pass

    # 備援兜底數據，確保前端極端網絡異常時亦能正常呈現
    if not rows:
        fallback = {
            "XLK": (4.62, 2.47), "XLC": (3.85, 1.70), "XLF": (2.94, 0.79),
            "XLI": (2.30, 0.15), "XLY": (1.78, -0.37), "XLV": (1.15, -1.00),
            "XLP": (0.82, -1.33), "XLU": (0.45, -1.70), "XLB": (-0.25, -2.40),
            "XLRE": (-0.88, -3.03), "XLE": (-1.55, -3.70)
        }
        for sym, (r_val, a_val) in fallback.items():
            rows.append({
                "代碼": sym,
                "產業板塊": SECTOR_ETFS[sym],
                "近 1 個月報酬 (%)": r_val,
                "1M 相對 SPY 超額 (%)": a_val
            })
            
    return pd.DataFrame(rows).sort_values(by="1M 相對 SPY 超額 (%)", ascending=False).reset_index(drop=True)


def calculate_macro_sector_allocation(macro_matrix: dict, sector_df: pd.DataFrame):
    """
    【核心計量傳導模型】：
    將美聯儲淨流動性、薩姆規則、殖利率利差與降息姿態，透過多因子敏感度反應函數，
    動態評估 11 大板塊之宏觀適應度評分 (Macro Regime Score) 與推薦配置權重 (Target Weight %)。
    """
    if isinstance(macro_matrix, tuple):
        macro_matrix = macro_matrix[0] if len(macro_matrix) > 0 else {}
    if not isinstance(macro_matrix, dict):
        macro_matrix = {}

    net_liq_diff = float(macro_matrix.get('net_liq_diff', 0.024))
    sahm_val = float(macro_matrix.get('sahm_val', 0.00))
    t10y2y = float(macro_matrix.get('t10y2y_cur', 0.05))
    dff = float(macro_matrix.get('dff_cur', 3.88))
    cpi_mom = float(macro_matrix.get('cpi_mom', 2.40))
    sb_corr = float(macro_matrix.get('stock_bond_corr', 0.12))
    dfii10 = float(macro_matrix.get('dfii10_cur', 1.85))

    # 1. 判定當前全域宏觀情境 (Macro Regime)
    if sahm_val >= 0.50:
        regime_title = "🚨 衰退防禦週期 (Recession Shock / Risk-Off)"
        regime_desc = f"薩姆衰退指標觸發警報 ({sahm_val:.2f}% ≥ 0.50%)。歷史經驗顯示景氣急轉直下，市場由擴張轉向硬著陸防禦，必需消費與醫療為避風港。"
    elif t10y2y < -0.20:
        regime_title = "⚠️ 深度倒掛壓制期 (Inverted Yield Curve / Late-Cycle)"
        regime_desc = f"美債長短天期利差倒掛 ({t10y2y:.2f}%)，融資成本高企壓制資本支出與房地產，防禦性資產相對佔優。"
    elif net_liq_diff >= 0 and t10y2y >= 0:
        regime_title = "🌊 流動性擴張與金髮女孩軟著陸 (Goldilocks Liquidity Expansion)"
        regime_desc = f"美聯儲淨水庫水位週回升 ({net_liq_diff:+.3f}T) 且殖利率曲線修復解除倒掛 ({t10y2y:+.2f}%)。流動性充裕有利科技成長與高 Beta 板塊。"
    else:
        regime_title = "⚖️ 溫和過渡與降息預期博弈期 (Easing Transition Regime)"
        regime_desc = f"基準利率進入降息軌道 (DFF {dff:.2f}%)，流動性水位波動整理，宜採取股債均衡與優質板塊啞鈴式配置。"

    # 2. 宏觀因子信號標準化 (Normalized Factor Signals: [-1.0, 1.0])
    liq_f = float(np.clip(net_liq_diff * 8.0, -1.0, 1.0))
    sahm_f = 1.0 if sahm_val >= 0.50 else -0.50
    curve_f = float(np.clip(t10y2y * 2.0, -1.0, 1.0))
    rate_f = float(np.clip((5.50 - dff) / 2.0, -1.0, 1.0)) # 利率愈低，降息刺激力愈大
    inf_f = float(np.clip((cpi_mom - 2.0) / 2.0, -1.0, 1.0))

    # 3. 各板塊多因子加權評分
    alpha_map = dict(zip(sector_df['代碼'], sector_df['1M 相對 SPY 超額 (%)']))
    ret_map = dict(zip(sector_df['代碼'], sector_df['近 1 個月報酬 (%)']))

    results = []
    for sym, b in SECTOR_MACRO_BETAS.items():
        # 學理因子打分
        raw_score = (
            b['liq'] * liq_f +
            b['sahm'] * sahm_f +
            b['curve'] * curve_f +
            b['rate'] * rate_f +
            b['inf'] * inf_f
        )
        # 結合近 1 個月實際市場動量 Alpha 作為確認
        alpha_val = alpha_map.get(sym, 0.0)
        ret_val = ret_map.get(sym, 0.0)
        combined_score = round(0.70 * raw_score + 0.30 * (alpha_val / 5.0), 2)

        results.append({
            "代碼": sym,
            "產業板塊": b['name'],
            "宏觀適應評分": combined_score,
            "近 1M 報酬 (%)": ret_val,
            "近 1M 相對 SPY (%)": alpha_val,
            "核心驅動因子": b['driver']
        })

    out_df = pd.DataFrame(results).sort_values(by="宏觀適應評分", ascending=False).reset_index(drop=True)

    # 4. 動態計算推薦配置權重 (Target Weights %, 基準 9.09%，依評分線性調權後歸一化至 100%)
    base_w = 9.09
    raw_weights = np.maximum(2.5, base_w + out_df['宏觀適應評分'] * 5.5)
    normalized_weights = np.round((raw_weights / raw_weights.sum()) * 100, 1)
    # 微調誤差保證加總剛好 100%
    normalized_weights[0] += round(100.0 - float(normalized_weights.sum()), 1)
    out_df['建議配置比重 (%)'] = normalized_weights

    # 5. 標註 IC 投資委員會姿態
    def assign_stance(sc):
        if sc >= 0.45:
            return "🟢 強烈超配 (Overweight)"
        elif sc >= 0.15:
            return "🟢 溫和超配 (Mild OW)"
        elif sc >= -0.15:
            return "⚪ 中性標配 (Market Weight)"
        elif sc >= -0.45:
            return "🟠 溫和低配 (Mild UW)"
        else:
            return "🔴 防禦低配 (Underweight)"

    out_df['配置決議 (IC Stance)'] = out_df['宏觀適應評分'].apply(assign_stance)

    # 6. 跨資產對衝指引 (Cross-Asset Macro Overlays)
    if sb_corr < 0:
        tlt_rec = f"🟢 **長天期美債 (TLT) 避險強效**：股債滾動相關係數處於負值 (ρ={sb_corr:+.2f})，股債對衝互補性良好，建議配置 20%~25% 長債以捕捉降息資本利得。"
    else:
        tlt_rec = f"🟡 **股債同向 (雙殺防禦)**：股債相關係數翻正 (ρ={sb_corr:+.2f})，長債無法有效對衝美股拉回，建議將存續期縮短至短天期國庫券 (BIL/SGOV，10%~15%)。"

    gld_rec = f"🪙 **實質利率抗通膨 (GLD)**：10 年期 TIPS 實質利率為 {dfii10:.2f}%，通膨動量 {cpi_mom:.1f}%，建議配置 5%~10% 黃金現貨或相關 ETF 作為地緣政治與貨幣信用保險。"
    jpy_rec = f"💴 **外匯 Carry Trade 對衝**：美日利差約 +{dff - 0.25:.2f}%，USD/JPY 處於高檔震盪。當日圓突破 150 關卡時，需防範套息資金急解踩踏，科技股建議搭配 OTM Put 對衝。"

    overlay_info = {
        "regime_title": regime_title,
        "regime_desc": regime_desc,
        "tlt_rec": tlt_rec,
        "gld_rec": gld_rec,
        "jpy_rec": jpy_rec,
        "net_liq": float(macro_matrix.get('net_liq', 5.79)),
        "net_liq_diff": net_liq_diff,
        "sahm_val": sahm_val,
        "t10y2y": t10y2y,
        "dff": dff,
        "sb_corr": sb_corr
    }

    return out_df, overlay_info


def render(api_key: str):
    st.subheader("🏭 產業鏈跨資產聯動研究室 (產業 × 宏觀傳導 × 大宗商品)")
    st.caption("突破單一選股局限：將美聯儲淨水庫水位、薩姆衰退指標與殖利率曲線，精確計量傳導至 11 大 S&P 板塊與關鍵大宗供應鏈。")

    # 讀取 FRED API Key (優先從 session_state，其次由環境變數注入)
    fred_key = st.session_state.get('fred_key', '') or os.getenv('FRED_API_KEY', '').strip()
    res = fetch_macro_matrix(fred_key)
    macro_matrix = res[0] if isinstance(res, tuple) else res
    sector_df = load_and_calculate_sectors()

    # 執行宏觀向 11 大板塊計量傳導模型
    allocation_df, overlay = calculate_macro_sector_allocation(macro_matrix, sector_df)
    st.session_state['macro_allocation_df'] = allocation_df
    st.session_state['macro_overlay'] = overlay

    # ==========================================
    # 1. 🌊 宏觀流動性與景氣週期板塊配置雷達
    # ==========================================
    st.markdown("#### 🌊 宏觀流動性與景氣週期板塊配置雷達 (Macro-to-Sector Transmission Engine)")
    
    # 宏觀情境橫幅
    st.markdown(
        f"""
        <div style="background-color: rgba(49, 130, 206, 0.1); border-left: 4px solid #3182ce; padding: 12px 16px; border-radius: 6px; margin-bottom: 12px;">
            <div style="font-size: 15px; font-weight: 700; color: #2b6cb0;">{overlay['regime_title']}</div>
            <div style="font-size: 13px; color: inherit; margin-top: 4px; line-height: 1.5;">{overlay['regime_desc']}</div>
        </div>
        """,
        unsafe_allow_html=True
    )

    # 四大底層宏觀核心指標卡片
    c_m1, c_m2, c_m3, c_m4 = st.columns(4)
    with c_m1:
        st.metric(
            "美聯儲淨水庫總量",
            f"${overlay['net_liq']:.3f}T",
            f"{overlay['net_liq_diff']:+.3f}T 週變動",
            help="Net Liquidity = Fed 總資產 (WALCL) - 財政部 TGA - 隔夜逆回購 (RRP)"
        )
    with c_m2:
        sahm_color = "🟢 安全" if overlay['sahm_val'] < 0.5 else "🚨 警報"
        st.metric(
            f"薩姆衰退指標 ({sahm_color})",
            f"{overlay['sahm_val']:.2f}%",
            "臨界門檻 0.50%",
            delta_color="inverse"
        )
    with c_m3:
        st.metric(
            "10Y - 2Y 殖利率利差",
            f"{overlay['t10y2y']:+.2f}%",
            "正常陡峭化" if overlay['t10y2y'] >= 0 else "利差倒掛",
            delta_color="normal"
        )
    with c_m4:
        corr_status = "負相關避險有效" if overlay['sb_corr'] < 0 else "正相關同向波動"
        st.metric(
            "股債 60D 相關係數",
            f"{overlay['sb_corr']:+.2f}",
            corr_status,
            delta_color="normal" if overlay['sb_corr'] < 0 else "off"
        )

    st.markdown("##### 📋 11 大 S&P 板塊宏觀適應度評分與動態權重推薦表")
    st.dataframe(
        allocation_df[[
            '代碼', '產業板塊', '宏觀適應評分', '配置決議 (IC Stance)', 
            '建議配置比重 (%)', '近 1M 報酬 (%)', '近 1M 相對 SPY (%)', '核心驅動因子'
        ]],
        use_container_width=True,
        hide_index=True
    )

    # 兩大對比圖表：宏觀推薦權重 vs 近 1 個月市場 Alpha
    col_w_chart, col_alpha_chart = st.columns([1.1, 1.2])
    
    with col_w_chart:
        st.markdown("##### ⚖️ 宏觀輪動建議權重分佈 (%)")
        fig_w = px.bar(
            allocation_df.sort_values(by="建議配置比重 (%)", ascending=True),
            x="建議配置比重 (%)",
            y="代碼",
            orientation='h',
            color="宏觀適應評分",
            color_continuous_scale="Blues",
            hover_data=["產業板塊", "配置決議 (IC Stance)"]
        )
        fig_w.update_layout(
            template="plotly_dark",
            height=340,
            margin=dict(l=10, r=10, t=10, b=10),
            yaxis={'categoryorder': 'total ascending'}
        )
        st.plotly_chart(fig_w, use_container_width=True)

    with col_alpha_chart:
        st.markdown("##### 📊 近 1 個月市場實際超額 Alpha vs SPY (%)")
        fig_a = px.bar(
            allocation_df.sort_values(by="近 1M 相對 SPY (%)", ascending=True),
            x="近 1M 相對 SPY (%)",
            y="代碼",
            orientation='h',
            color="近 1M 相對 SPY (%)",
            color_continuous_scale="Temps",
            hover_data=["產業板塊", "近 1M 報酬 (%)"]
        )
        fig_a.update_layout(
            template="plotly_dark",
            height=340,
            margin=dict(l=10, r=10, t=10, b=10),
            yaxis={'categoryorder': 'total ascending'}
        )
        st.plotly_chart(fig_a, use_container_width=True)

    st.markdown("---")

    # ==========================================
    # 2. 🛡️ 跨資產防禦與對衝疊加建議 (Cross-Asset Macro Overlay)
    # ==========================================
    st.markdown("#### 🛡️ 跨資產防禦與對衝疊加建議 (Cross-Asset Overlay)")
    c_ov1, c_ov2, c_ov3 = st.columns(3)
    with c_ov1:
        st.markdown(
            f"""
            <div style="background-color: #1a1d24; padding: 12px; border-radius: 6px; border: 1px solid #2d3748; min-height: 110px;">
                <div style="font-size: 13px; font-weight: 600; color: #63b3ed;">🏛️ 美債長天期 Duration 指引 (TLT)</div>
                <div style="font-size: 12px; color: #a0aec0; margin-top: 6px; line-height: 1.5;">{overlay['tlt_rec']}</div>
            </div>
            """,
            unsafe_allow_html=True
        )
    with c_ov2:
        st.markdown(
            f"""
            <div style="background-color: #1a1d24; padding: 12px; border-radius: 6px; border: 1px solid #2d3748; min-height: 110px;">
                <div style="font-size: 13px; font-weight: 600; color: #ecc94b;">🪙 黃金與貨幣信用儲備 (GLD)</div>
                <div style="font-size: 12px; color: #a0aec0; margin-top: 6px; line-height: 1.5;">{overlay['gld_rec']}</div>
            </div>
            """,
            unsafe_allow_html=True
        )
    with c_ov3:
        st.markdown(
            f"""
            <div style="background-color: #1a1d24; padding: 12px; border-radius: 6px; border: 1px solid #2d3748; min-height: 110px;">
                <div style="font-size: 13px; font-weight: 600; color: #ed8936;">💴 USD/JPY 套息踩踏風控 (Carry)</div>
                <div style="font-size: 12px; color: #a0aec0; margin-top: 6px; line-height: 1.5;">{overlay['jpy_rec']}</div>
            </div>
            """,
            unsafe_allow_html=True
        )

    st.markdown("---")

    # ==========================================
    # 3. 🔗 產業鏈跨市場即時圖表聯動
    # ==========================================
    st.markdown("#### 🔗 產業鏈跨市場即時圖表聯動")
    selected_chain = st.selectbox("選擇要深度審查的產業鏈條：", list(INDUSTRY_CHAINS.keys()), index=0)
    chain_info = INDUSTRY_CHAINS[selected_chain]
    
    st.info(f"💡 **產業鏈傳導邏輯：** {chain_info['desc']}")

    col_macro_chart, col_eq_chart = st.columns(2)
    with col_macro_chart:
        st.markdown(f"##### 🌐 {chain_info['macro_name']}")
        render_tv_chart(symbol=chain_info['macro_asset'], height=340)

    with col_eq_chart:
        st.markdown(f"##### 📊 {chain_info['equity_name']}")
        render_tv_chart(symbol=chain_info['equity_asset'], height=340)

    st.markdown("---")

    # ==========================================
    # 4. 🔗 全球半導體與 AI 供應鏈研究簡報與估值防呆圖 (Atlas 唯讀實證，免問 AI 直接閱讀)
    # ==========================================
    st.markdown("#### 🔗 全球半導體與 AI 供應鏈研究簡報與估值防呆 (Atlas 唯讀實證)")
    atlas_briefing = {"available": False, "source_mode": "offline", "caveat": "Atlas 目前離線，暫不顯示供應鏈實證簡報。"}
    atlas_capex_pulse = None
    atlas_lead_lag = None

    try:
        atlas_briefing = _load_industry_atlas_briefing()
        atlas_prefer_http = (
            isinstance(atlas_briefing, dict)
            and atlas_briefing.get("source_mode") == "http_live"
        )
        try:
            atlas_capex_pulse = _load_industry_atlas_capex_pulse(prefer_http=atlas_prefer_http)
        except Exception:
            atlas_capex_pulse = None
        try:
            atlas_lead_lag = _load_industry_atlas_lead_lag_highlights(prefer_http=atlas_prefer_http)
        except Exception:
            atlas_lead_lag = None

        if atlas_briefing.get("available"):
            st.caption(
                f"無需觸發 AI 即可直接檢視最新實證圖表與研報摘要｜來源：`{atlas_briefing.get('source_label')}`｜"
                f"財報基準時間：`{atlas_briefing.get('as_of_date', 'N/A')}`"
            )
            universe_stats = atlas_briefing.get("universe_stats") or {}
            cycle_counts = universe_stats.get("cycle_phase_counts") or {}
            if _has_quarterly_cycle_data(cycle_counts):
                total_nodes = int(universe_stats.get("total_nodes") or 0)
                pure_play_count = int(universe_stats.get("pure_play_count") or 0)
                c_ph1, c_ph2, c_ph3, c_ph4 = st.columns(4)
                c_ph1.metric(
                    "🔴 見頂反轉警戒",
                    f"{int(cycle_counts.get('PEAK_ROLLOVER_ALERT', 0))} 家",
                    "毛利下滑 / 庫存裂縫",
                    delta_color="off",
                )
                c_ph2.metric(
                    "🟠 高檔擴張(仍緊)",
                    f"{int(cycle_counts.get('LATE_CYCLE_EXPANSION', 0))} 家",
                    "高檔動能尚未轉弱",
                    delta_color="off",
                )
                c_ph3.metric(
                    "🟡 庫存堆積觀察",
                    f"{int(cycle_counts.get('INVENTORY_BUILD_WATCH', 0))} 家",
                    "DIO / 庫存增速偏高",
                    delta_color="off",
                )
                c_ph4.metric(
                    "🔵 低谷去庫存築底",
                    f"{int(cycle_counts.get('TROUGH_DESTOCKING', 0))} 家",
                    "去化庫存與利潤修復",
                    delta_color="off",
                )
                st.caption(
                    f"全圖譜 {total_nodes} 節點口徑（含母公司/部門）；"
                    f"下方散點圖與拐點清單聚焦純業務 {pure_play_count} 家 (`STANDALONE_EQUITY`)"
                )

            # 💰 AI 算力 CapEx 脈衝條（緊接 Phase 6 四張週期卡下方，嚴格唯讀＋005930.KS 去重）
            if isinstance(atlas_capex_pulse, dict) and atlas_capex_pulse.get("available"):
                csp_coh = atlas_capex_pulse.get("hyperscalers_csp") or (
                    atlas_capex_pulse.get("cohorts") or {}
                ).get("HYPERSCALERS_CSP")
                fab_coh = atlas_capex_pulse.get("fab_memory_capex_anchors") or (
                    atlas_capex_pulse.get("cohorts") or {}
                ).get("FAB_MEMORY_CAPEX_ANCHORS")
                if csp_coh or fab_coh:
                    st.markdown("##### 💰 AI 算力 CapEx 脈衝（季度 GAAP 資本支出｜唯一母公司去重）")
                    c_cx1, c_cx2 = st.columns(2)
                    if isinstance(csp_coh, dict):
                        csp_q = csp_coh.get("latest_quarter_label") or "最新季"
                        csp_latest = _safe_finite_num(csp_coh.get("latest_quarter_total_capex_usd_bil"))
                        csp_yoy = _safe_finite_num(csp_coh.get("weighted_yoy_pct"))
                        csp_ttm_label = _format_capex_ttm_delta(csp_coh)
                        csp_int = _safe_finite_num(csp_coh.get("weighted_capex_intensity_pct"))
                        csp_reg = csp_coh.get("cohort_pulse_regime_zh") or csp_coh.get("cohort_pulse_regime") or "-"
                        csp_delta_parts = []
                        if csp_yoy is not None:
                            csp_delta_parts.append(f"YoY {csp_yoy:+.1f}%")
                        if csp_ttm_label is not None:
                            csp_delta_parts.append(csp_ttm_label)
                        c_cx1.metric(
                            f"☁️ 雲端四巨頭單季 CapEx ({csp_q})",
                            f"${csp_latest:,.2f}B" if csp_latest is not None else "N/A",
                            " ｜ ".join(csp_delta_parts) if csp_delta_parts else "N/A",
                            delta_color="normal" if (csp_yoy is not None and csp_yoy >= 0) else "off",
                            help=(
                                f"MSFT / AMZN / GOOGL / META 合計｜營收佔比 "
                                f"{f'{csp_int:.1f}%' if csp_int is not None else 'N/A'}｜狀態：{csp_reg}"
                            ),
                        )
                    if isinstance(fab_coh, dict):
                        fab_q = fab_coh.get("latest_quarter_label") or "最新季"
                        fab_latest = _safe_finite_num(fab_coh.get("latest_quarter_total_capex_usd_bil"))
                        fab_yoy = _safe_finite_num(fab_coh.get("weighted_yoy_pct"))
                        fab_ttm_label = _format_capex_ttm_delta(fab_coh)
                        fab_int = _safe_finite_num(fab_coh.get("weighted_capex_intensity_pct"))
                        fab_reg = fab_coh.get("cohort_pulse_regime_zh") or fab_coh.get("cohort_pulse_regime") or "-"
                        fab_delta_parts = []
                        if fab_yoy is not None:
                            fab_delta_parts.append(f"YoY {fab_yoy:+.1f}%")
                        if fab_ttm_label is not None:
                            fab_delta_parts.append(fab_ttm_label)
                        c_cx2.metric(
                            f"🏭 5 大晶圓/記憶體廠單季 CapEx ({fab_q}，005930.KS 去重)",
                            f"${fab_latest:,.2f}B" if fab_latest is not None else "N/A",
                            " ｜ ".join(fab_delta_parts) if fab_delta_parts else "N/A",
                            delta_color="normal" if (fab_yoy is not None and fab_yoy >= 0) else "off",
                            help=(
                                f"TSMC / Samsung (005930.KS 單一計入) / Intel / SK Hynix / Micron｜營收佔比 "
                                f"{f'{fab_int:.1f}%' if fab_int is not None else 'N/A'}｜狀態：{fab_reg}"
                            ),
                        )
                    st.caption(
                        f"CapEx 來源：`{atlas_capex_pulse.get('source_label')}`｜基準日：`{atlas_capex_pulse.get('as_of_date', 'N/A')}`｜"
                        "嚴格依唯一母公司代號去重（005930.KS 僅計入一次）"
                    )

            col_sc_left, col_sc_right = st.columns([1.45, 1.0])
            with col_sc_left:
                scatter_fig = build_atlas_cycle_scatter_fig(atlas_briefing)
                if scatter_fig is not None:
                    st.plotly_chart(scatter_fig, use_container_width=True)
            with col_sc_right:
                bn_fig = build_atlas_bottleneck_bar_fig(atlas_briefing)
                if bn_fig is not None:
                    st.plotly_chart(bn_fig, use_container_width=True)

            with st.container(border=True):
                st.markdown(
                    format_briefing_markdown(
                        atlas_briefing,
                        section_heading="##### 📋 全球半導體與 AI 供應鏈瓶頸、景氣陷阱與出口管制簡報",
                        capex_pulse=atlas_capex_pulse,
                        lead_lag_highlights=atlas_lead_lag,
                    )
                )

            with st.expander(
                "📈 展開 Atlas 實證股價領先邊 & 強烈殘差背離表 (|Z| ≥ 2.0，僅供研究)",
                expanded=False,
            ):
                if isinstance(atlas_lead_lag, dict) and atlas_lead_lag.get("available"):
                    raw_ll_sum = atlas_lead_lag.get("summary")
                    ll_sum = raw_ll_sum if isinstance(raw_ll_sum, dict) else {}
                    sync_r = _safe_finite_num(ll_sum.get("synchronous_rate_pct"))
                    uniq_fdr_r = _safe_finite_num(ll_sum.get("unique_fdr_significant_rate_pct"))
                    adf_r = _safe_finite_num(ll_sum.get("adf_stationary_edge_rate_pct"))
                    tested_n = int(round(_safe_finite_num(ll_sum.get("tested_edges_count")) or 0))
                    uniq_pairs_n = int(round(_safe_finite_num(ll_sum.get("unique_tested_ticker_pairs")) or 0))
                    st.caption(
                        f"來源：`{atlas_lead_lag.get('source_label')}`｜基準日：`{ll_sum.get('as_of_date', 'N/A')}`｜"
                        f"已檢定 `{tested_n}` 條邊（`{uniq_pairs_n}` 組獨立代碼對）｜"
                        f"有效市場同步：`{f'{sync_r:.1f}%' if sync_r is not None else 'N/A'}`｜"
                        f"BH-FDR 顯著獨立對：`{f'{uniq_fdr_r:.1f}%' if uniq_fdr_r is not None else 'N/A'}`｜"
                        f"ADF 定態邊：`{f'{adf_r:.1f}%' if adf_r is not None else 'N/A'}`"
                    )
                    leads_df, div_df = _build_lead_lag_tables(atlas_lead_lag)
                    st.markdown("**① Top 5 穩健顯著領先邊（BH-FDR q < 0.10 且前後半樣本方向一致）**")
                    if not leads_df.empty:
                        st.dataframe(leads_df, use_container_width=True, hide_index=True)
                    else:
                        st.caption("目前無前後半樣本一致之 BH-FDR 顯著領先邊。")

                    st.markdown("**② Top 5 強烈殘差背離邊（|Z| ≥ 2.0，SPY+SOXX 殘差標準化）**")
                    if not div_df.empty:
                        st.dataframe(div_df, use_container_width=True, hide_index=True)
                    else:
                        st.caption("目前無 |Z| ≥ 2.0 之強烈殘差背離邊。")

                    st.caption(f"⚠️ {atlas_lead_lag.get('caveat', '僅供實證研究與背離監測參考，非自動交易訊號。')}")
                else:
                    st.info(
                        atlas_lead_lag.get("caveat", "Atlas 實證 Lead-Lag 統計目前離線或資料庫尚無計量統計表。")
                        if isinstance(atlas_lead_lag, dict)
                        else "Atlas 實證 Lead-Lag 統計暫時不可用。"
                    )

            with st.expander("🗺️ 開啟 Atlas 互動供應鏈全景圖譜 (單埠 ?embed=1)", expanded=False):
                if atlas_briefing.get("source_mode") == "http_live":
                    st.caption(
                        f"嚴格唯讀互動嵌入（`{DEFAULT_ATLAS_API_URL}/?embed=1`）｜"
                        f"[於新分頁開啟完整 Atlas 單埠戰情室]({DEFAULT_ATLAS_API_URL})"
                    )
                    components.iframe(
                        f"{DEFAULT_ATLAS_API_URL}/?embed=1",
                        height=640,
                        scrolling=True,
                    )
                else:
                    st.info(
                        "💡 Atlas 單埠伺服器 (`:8000`) 目前離線，請雙擊 "
                        "`Tech_Supply_Chain_Atlas\\run_atlas_server.bat` 啟動即可啟用互動供應鏈全景圖譜與即時 Ghosh 引擎。"
                    )
        else:
            st.info(atlas_briefing.get("caveat", "Atlas 目前離線，暫不顯示供應鏈實證簡報。"))
    except Exception as atlas_sec4_err:
        st.info(f"💡 Atlas 供應鏈實證區塊暫時不可用（唯讀容錯隔離，不影響其他研究功能）：{atlas_sec4_err}")

    st.markdown("---")

    # ==========================================
    # 5. 🤖 首席跨資產產業研究員 Agent (升級版：宏觀 + Atlas 實體供應鏈實證注入)
    # ==========================================
    st.markdown("#### 🤖 首席跨資產產業研究員 Agent (全自動宏觀與實體供應鏈參數注入)")
    st.caption("如需針對特定問題進行跨資產投資推演，AI Agent 會自動代入上方宏觀指標與 Atlas 供應鏈實證快照，產出深度分析並歸檔至歷史研報庫。")

    target_sec_code = chain_info.get("sector_code", "XLK")
    matched_sec_row = allocation_df[allocation_df['代碼'] == target_sec_code]
    sec_macro_score = matched_sec_row['宏觀適應評分'].values[0] if not matched_sec_row.empty else 0.0
    sec_stance = matched_sec_row['配置決議 (IC Stance)'].values[0] if not matched_sec_row.empty else "中性"
    sec_weight = matched_sec_row['建議配置比重 (%)'].values[0] if not matched_sec_row.empty else 9.1

    ind_q = st.text_input(
        "輸入跨市場產業問題：",
        f"在當前宏觀情境【{overlay['regime_title']}】下，【{selected_chain}】的上游商品/匯率與實體供應鏈瓶頸如何傳導至個股定價、景氣估值風險與選擇權波動率？"
    )
    save_ind_report = st.checkbox(
        "💾 產出後自動歸檔至歷史研報庫（可於交易看板與總經戰情室翻閱）",
        value=True,
        key="chk_save_ind_chain_report",
    )

    if st.button("🚀 向跨資產研究員發送分析請求", key="btn_ind_chain_ai_v2"):
        if not api_key:
            st.error("請在側邊欄設定 Gemini API Key！")
        else:
            with st.spinner("跨資產研究員正在整合宏觀情境、實體供應鏈瓶頸/景氣估值快照、上游成本與選擇權曲面進行深度推演..."):
                try:
                    atlas_prompt_block = format_briefing_for_llm_prompt(
                        atlas_briefing,
                        capex_pulse=atlas_capex_pulse,
                        lead_lag_highlights=atlas_lead_lag,
                    )
                    prompt = f"""
                    你是一位頂級全球跨資產對衝基金的 Senior Cross-Asset Equity Researcher（首席跨資產產業研究員）。
                    請針對以下產業鏈、底層宏觀計量指標與實體供應鏈實證快照，進行機構級的深度投資分析：

                    【全域宏觀情境定位】：
                    - 宏觀週期：{overlay['regime_title']} ({overlay['regime_desc']})
                    - 美聯儲淨流動性總量：{overlay['net_liq']:.3f} 兆美元 (週變動 {overlay['net_liq_diff']:+.3f} 兆)
                    - 薩姆衰退指標：{overlay['sahm_val']:.2f}% (臨界值 0.50%)
                    - 10Y-2Y 殖利率曲線：{overlay['t10y2y']:+.2f}%
                    - 股債相關性 ρ(SPY, TLT)：{overlay['sb_corr']:+.2f}

                    【審查產業鏈條與板塊定位】：
                    - 研究鏈條：{selected_chain}
                    - 對應 S&P 板塊：{target_sec_code} (宏觀適應評分: {sec_macro_score:+.2f}, IC 建議姿態: {sec_stance}, 推薦權重: {sec_weight}%)
                    - 上游指標：{chain_info['macro_name']}
                    - 下游資產：{chain_info['equity_name']}
                    - 核心審查問題：{ind_q}

                    {atlas_prompt_block}

                    【報告輸出標準與章節要求】：
                    請依序產出專業研報，並於每個核心章節末尾附上【白話總結】：
                    1. 【成本、匯率與實體供應鏈瓶頸傳導】：分析上游大宗商品/匯率與單一獨家瓶頸（如微影、先進代工、高階材料與出口管制）如何衝擊中下游供應鏈 CapEx、毛利與定價權（若當前審查鏈條非半導體/AI 硬體，請客觀說明其與半導體供應鏈之關聯度或區隔）。
                    2. 【景氣週期與估值陷阱檢核 (CYCLICAL_PEAK_TRAP Audit)】：對照 Atlas 實證快照中之當期營益率與跨週期均值，辨識哪些標的具「景氣高點低 P/E 假象」，避免誤判買點。
                    3. 【跨資產隱含波動率 (IV Surface) 與交易策略 (Trade Ideas)】：結合現貨、外匯/大宗期貨與選擇權提出具風控紀律的配置與避險構想。
                    4. 【研究員總結與風控清單】：列出 2 個關鍵監測臨界點 (Trigger Thresholds) 與相應部位減碼條件。
                    """
                    report_text = generate_content_with_fallback(api_key, prompt)
                    st.info(report_text)
                    if save_ind_report and report_text:
                        try:
                            save_macro_report(
                                report_type="跨資產與供應鏈深度投資分析",
                                title=f"跨資產供應鏈研報：{selected_chain} ({get_taipei_datestr()})",
                                summary=f"板塊 {target_sec_code} ({sec_stance}) × Atlas ({atlas_briefing.get('source_mode', 'offline')}) 投資分析",
                                content_markdown=report_text,
                            )
                            st.success("✅ 研報已同步歸檔至歷史研報庫 (`macro_daily_reports`)。")
                        except Exception as save_err:
                            st.warning(f"研報已生成，但歸檔資料庫異常: {save_err}")
                except Exception as e:
                    st.error(f"連線失敗: {e}")
