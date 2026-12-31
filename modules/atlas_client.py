#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | Tech Supply Chain Atlas 唯讀投研轉接器 (Read-Only Atlas Research Client)
=============================================================================================
架構定位與嚴格邊界：
1. 單一真相來源 (Single Source of Truth)：
   - 不在 Personal_Quant_Company 複製供應鏈資料表，亦不重寫共單調 Ghosh 斷鏈模擬器。
   - 優先透過 HTTP REST API (預設 http://127.0.0.1:8000, timeout=2.5s) 串接既有
     Tech_Supply_Chain_Atlas 後端；當 FastAPI 未啟動時，自動以 SQLite 嚴格唯讀模式
     (`mode=ro`) 讀取 `atlas.db` 既有落地欄位作為降級研報快照，並明確標註口徑差異。
2. 嚴格唯讀與交易隔離：
   - 絕不影響自動化交易守護進程、下單執行或既有風控熔斷規則。
   - 所有 HTTP 與檔案讀取皆具短逾時與例外捕獲，離線時優雅降級，絕不阻斷 Streamlit 或排程研報。
3. 計量與標的口徑防呆：
   - 嚴格排除總經期貨 (/MES, /MGC, /M6J 等)、外匯與公債 ETF (TLT)，僅映射半導體與 AI 硬體現貨。
   - 內建美股 ADR / 雙重上市 / 同代碼多事業部去重映射，並強制揭露「已覆蓋部位 % vs 未覆蓋資產 %」。
   - 估值摘要嚴格區分 `STANDALONE_EQUITY` 與母公司綜合體 (`PARENT_EQUITY`)，並主動標示
     `CYCLICAL_PEAK_TRAP`（景氣高點低本益比陷阱）與跨週期營益率對照。
"""

from datetime import datetime
import http.client
import json
import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from urllib import error as url_error
from urllib import parse as url_parse
from urllib import request as url_request

logger = logging.getLogger("AtlasResearchClient")

DEFAULT_ATLAS_API_URL: str = os.environ.get(
    "ATLAS_API_URL", "http://127.0.0.1:8000"
).rstrip("/")

DEFAULT_ATLAS_DB_PATH: str = os.environ.get(
    "ATLAS_DB_PATH",
    r"C:\Users\朱郁庭\github\Tech_Supply_Chain_Atlas\backend\atlas.db",
)

DEFAULT_HTTP_TIMEOUT_SEC: float = 2.5

# 明確排除之總經期貨、外匯、大宗商品、公債與寬基/板塊/主題 ETF（與 Atlas MACRO_EXCLUSION_SYMBOLS 同步，不可硬塞進實體供應鏈 X-Ray）
NON_SUPPLY_CHAIN_EXCLUSIONS = {
    # CME Micro & E-mini 期貨代碼
    "MES", "MNQ", "M2K", "MYM", "MGC", "MCL", "MBT", "MET",
    "M6J", "MJY", "M6E", "M6B", "M6A", "M6C", "M6S",
    "ES", "NQ", "RTY", "YM", "GC", "CL", "SI", "NG", "HG",
    "ZB", "ZN", "ZF", "ZT", "6J", "6E", "6B", "6A", "6C", "DX", "DXY", "VX", "VIX",
    # 外匯現貨與貨幣代碼
    "EURUSD", "USDJPY", "GBPUSD", "AUDUSD", "USDCNH",
    "USD", "TWD", "JPY", "EUR", "GBP", "CNY", "KRW",
    # 美國公債、信用債、貨幣市場與商品 ETF
    "TLT", "IEF", "IEI", "SHY", "BIL", "SGOV", "BND", "AGG", "LQD", "HYG", "TIP",
    "GLD", "IAU", "SLV", "USO", "UNG", "DBC", "PDBC", "UUP", "FXE", "FXY", "FXB",
    # 美股/全球寬基指數、產業、主題與槓桿 ETF
    "SPY", "IVV", "VOO", "VTI", "QQQ", "QQQM", "DIA", "IWM", "MDY",
    "VT", "VEA", "VWO", "EEM", "EFA", "EWJ", "EWT", "EWY", "FXI", "KWEB",
    "XLK", "XLC", "XLY", "XLF", "XLI", "XLV", "XLP", "XLE", "XLB", "XLRE", "XLU",
    "SMH", "SOXX", "SOXL", "SOXS", "TQQQ", "SQQQ", "SPXL", "SPXS", "UVXY", "VXX",
    # 加密貨幣現貨/ETF
    "IBIT", "FBTC", "BITO", "BTC", "ETH", "BTC-USD", "ETH-USD",
    # 台灣寬基/高股息 ETF
    "0050", "0050.TW", "0056", "0056.TW", "00878", "00878.TW", "006208", "006208.TW",
}

# 美股 ADR / 跨市場別名 / 多事業部主節點固定映射（避免重複代碼誤對內部部門）
US_ADR_AND_ALIAS_TO_NODE: Dict[str, str] = {
    "TSM": "COMP_TSMC",             # 2330.TW ADR
    "2330": "COMP_TSMC",
    "ASML": "COMP_ASML",            # ASML.AS ADR / NASDAQ
    "UMC": "COMP_UMC",              # 2303.TW ADR
    "2303": "COMP_UMC",
    "ASX": "COMP_ASE_GROUP",        # 3711.TW ADR
    "3711": "COMP_ASE_GROUP",
    "GOOG": "COMP_GOOGLE",          # Alphabet Class C -> GOOGL node
    "AAPL": "COMP_APPLE",           # 優先映射整機主體，避免誤配 COMP_APPLE_SILICON
    "005930.KS": "COMP_SAMSUNG_MEMORY",  # 同代碼多部門時預設映射記憶體主體（會於備註揭露）
    "SSNLF": "COMP_SAMSUNG_MEMORY",
    "TOELY": "COMP_TOKYO_ELECTRON", # 8035.T ADR
    "ATEYY": "COMP_ADVANTEST",      # 6857.T ADR
    "IFNNY": "COMP_INFINEON",       # IFX.DE ADR
    "ASMIY": "COMP_ASMI",           # ASM.AS ADR
    "SIEGY": "COMP_SIEMENS_EDA",    # SIE.DE ADR
    "SMICY": "COMP_SMIC",           # 0981.HK ADR
    "MRAAY": "COMP_MURATA",         # 6981.T ADR
    "HOYAF": "COMP_HOYA",           # 7741.T ADR
    "SHECY": "COMP_SHIN_ETSU",      # 4063.T ADR
    "DISPF": "COMP_DISCO",          # 6146.T ADR
    "2317": "COMP_FOXCONN",
    "2454": "COMP_MEDIATEK",
    "2308": "COMP_DELTA_ELEC",
    "2382": "COMP_QUANTA",
    "6669": "COMP_WIWYNN",
    "2059": "COMP_KING_SLIDE",
    "2383": "COMP_EMC",             # 台光電 2383.TW
    "2368": "COMP_GCE",             # 金像電 2368.TW
}

# 內建組合範本（與 Atlas /api/v1/portfolio/presets 完全一致，供離線降級或介面預選）
BUILTIN_PORTFOLIO_PRESETS: List[Dict[str, Any]] = [
    {
        "preset_id": "us_ai_big3",
        "title_zh": "美股 AI 核心三巨頭 (NVDA / AAPL / MSFT)",
        "description": "帳面 100% 美國本土巨頭，用於檢視深層台灣/日本/荷蘭間接供應鏈瓶頸曝險。",
        "holdings": [
            {"node_id": "COMP_NVIDIA", "symbol": "NVDA", "weight_pct": 40.0},
            {"node_id": "COMP_APPLE", "symbol": "AAPL", "weight_pct": 30.0},
            {"node_id": "COMP_MICROSOFT", "symbol": "MSFT", "weight_pct": 30.0},
        ],
    },
    {
        "preset_id": "phlx_semi_proxy",
        "title_zh": "費城半導體精選 (NVDA / AVGO / TSM / AMD / ASML / QCOM)",
        "description": "涵蓋 AI 晶片設計、晶圓代工與微影設備之費半核心配置，檢視上游材料與次系統共同瓶頸。",
        "holdings": [
            {"node_id": "COMP_NVIDIA", "symbol": "NVDA", "weight_pct": 20.0},
            {"node_id": "COMP_BROADCOM", "symbol": "AVGO", "weight_pct": 20.0},
            {"node_id": "COMP_TSMC", "symbol": "TSM", "weight_pct": 15.0},
            {"node_id": "COMP_AMD", "symbol": "AMD", "weight_pct": 15.0},
            {"node_id": "COMP_ASML", "symbol": "ASML", "weight_pct": 15.0},
            {"node_id": "COMP_QUALCOMM", "symbol": "QCOM", "weight_pct": 15.0},
        ],
    },
    {
        "preset_id": "taiwan_semi_core",
        "title_zh": "台灣半導體供應鏈核心 (台積電 / 聯發科 / 鴻海 / 日月光 / 台達電)",
        "description": "聚焦台灣晶圓代工、IC 設計、AI 伺服器與封測電源核心，檢視對歐美日設備材料之隱藏依賴。",
        "holdings": [
            {"node_id": "COMP_TSMC", "symbol": "2330.TW", "weight_pct": 45.0},
            {"node_id": "COMP_MEDIATEK", "symbol": "2454.TW", "weight_pct": 20.0},
            {"node_id": "COMP_FOXCONN", "symbol": "2317.TW", "weight_pct": 15.0},
            {"node_id": "COMP_ASE_GROUP", "symbol": "3711.TW", "weight_pct": 10.0},
            {"node_id": "COMP_DELTA_ELEC", "symbol": "2308.TW", "weight_pct": 10.0},
        ],
    },
]

_ENTITY_SCOPE_PRIORITY = {
    "CONSOLIDATED": 3,
    "BUSINESS_UNIT": 2,
    "INTERNAL_DIVISION": 1,
}

_ADVERSE_GEOPOLITICAL_STATUSES = {"EXPORT_CONTROLLED", "ENTITY_LIST"}

# Phase 6 動態季報景氣拐點分類優先序與中文標籤（與 Atlas /api/v1/briefing 完全對齊）
CYCLE_PHASE_PRIORITY: Tuple[str, ...] = (
    "PEAK_ROLLOVER_ALERT",
    "INVENTORY_BUILD_WATCH",
    "LATE_CYCLE_EXPANSION",
    "TROUGH_DESTOCKING",
    "HEALTHY_UPCYCLE",
    "NEUTRAL_STABLE",
    "INSUFFICIENT_QUARTERLY_DATA",
)

CYCLE_PHASE_ZH: Dict[str, str] = {
    "PEAK_ROLLOVER_ALERT": "見頂反轉警戒",
    "LATE_CYCLE_EXPANSION": "高檔擴張(仍緊)",
    "INVENTORY_BUILD_WATCH": "庫存堆積觀察",
    "TROUGH_DESTOCKING": "低谷去庫存築底",
    "HEALTHY_UPCYCLE": "健康成長擴張",
    "NEUTRAL_STABLE": "穩健常態",
    "INSUFFICIENT_QUARTERLY_DATA": "無季報資料",
}

# Phase 5/7 內建唯讀宏觀價格／關稅／匯率成本傳導預設情境（對應 POST /api/v1/simulate/price-shock）
BUILTIN_PRICE_SHOCK_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "jpy_carry_unwind_15pct": {
        "title_zh": "日圓急升 15%（USD/JPY 套息拆倉，30% 避險）",
        "payload": {
            "shock_mode": "fx_appreciation",
            "appreciating_currency_countries": ["JP"],
            "fx_appreciation_pct": 15.0,
            "fx_hedge_ratio": 0.30,
            "pass_through_regime": "pricing_power",
            "margin_basis": "ttm",
            "max_depth": 5,
            "scenario_label": "日圓急升 15%（USD/JPY 套息拆倉，30% 避險）",
            "log_to_db": False,
        },
    },
    "us_tariff_tw_semi_25pct": {
        "title_zh": "美國對台半導體 25% 關稅",
        "payload": {
            "shock_mode": "bilateral_tariff",
            "origin_countries": ["TW"],
            "destination_countries": ["US"],
            "tariff_rate_pct": 25.0,
            "pass_through_regime": "pricing_power",
            "margin_basis": "ttm",
            "max_depth": 5,
            "scenario_label": "美國對台半導體 25% 關稅",
            "log_to_db": False,
        },
    },
}

_PHASE6_OPTIONAL_COLUMNS: Tuple[str, ...] = (
    "cycle_phase",
    "om_qoq_bps",
    "gm_qoq_bps",
    "dio_qoq_delta_days",
    "inventory_rev_divergence_pp",
    "cycle_signal_note",
)

# Phase 7 內建唯讀非重疊複合「量 × 價」衝擊預設情境（對應 POST /api/v1/simulate/compound-shock，100% ZERO-WRITE）
BUILTIN_COMPOUND_SHOCK_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "taiwan_strait_blockade_plus_tariff": {
        "title_zh": "複合危機：台海受阻 30%/90d ＋ 美對台 25% 關稅（量×價正交拆解）",
        "payload": {
            "quantity_leg": {
                "triggers": [
                    {"node_id": "COMP_TSMC", "shock_magnitude_pct": 30.0},
                    {"node_id": "COMP_ASE_GROUP", "shock_magnitude_pct": 30.0},
                    {"node_id": "COMP_UMC", "shock_magnitude_pct": 30.0},
                ],
                "blocked_edges": [],
                "duration_days": 90,
                "correlation_mode": "common_factor",
            },
            "price_leg": {
                "shock_mode": "bilateral_tariff",
                "node_price_shocks": [],
                "origin_countries": ["TW"],
                "destination_countries": ["US"],
                "tariff_rate_pct": 25.0,
                "layer_filter": None,
                "appreciating_currency_countries": [],
                "fx_appreciation_pct": None,
                "fx_hedge_ratio": 0.30,
                "exporter_local_cost_ratio": 0.70,
                "pass_through_regime": "pricing_power",
            },
            "margin_basis": "ttm",
            "max_depth": 5,
            "scenario_label": "台海封鎖減產 (30%/90d) × 美對台 25% 關稅",
            "log_to_db": False,
        },
    },
    "jpy_carry_unwind_plus_jp_material_disruption": {
        "title_zh": "複合危機：日圓急升 15% ＋ 日本關鍵材料 20%/60d 瓶頸（量×價正交拆解）",
        "payload": {
            "quantity_leg": {
                "triggers": [
                    {"node_id": "COMP_SHIN_ETSU", "shock_magnitude_pct": 20.0},
                    {"node_id": "COMP_SUMCO", "shock_magnitude_pct": 20.0},
                    {"node_id": "COMP_HOYA", "shock_magnitude_pct": 20.0},
                    {"node_id": "COMP_TOK", "shock_magnitude_pct": 20.0},
                    {"node_id": "COMP_AJINOMOTO", "shock_magnitude_pct": 20.0},
                    {"node_id": "COMP_TOKYO_ELECTRON", "shock_magnitude_pct": 20.0},
                    {"node_id": "COMP_DISCO", "shock_magnitude_pct": 20.0},
                ],
                "blocked_edges": [],
                "duration_days": 60,
                "correlation_mode": "common_factor",
            },
            "price_leg": {
                "shock_mode": "fx_appreciation",
                "node_price_shocks": [],
                "origin_countries": [],
                "destination_countries": [],
                "tariff_rate_pct": None,
                "layer_filter": None,
                "appreciating_currency_countries": ["JP"],
                "fx_appreciation_pct": 15.0,
                "fx_hedge_ratio": 0.30,
                "exporter_local_cost_ratio": 0.70,
                "pass_through_regime": "pricing_power",
            },
            "margin_basis": "ttm",
            "max_depth": 5,
            "scenario_label": "日圓急升 +15% × 日本材料與設備減產 (20%/60d)",
            "log_to_db": False,
        },
    },
}

# Phase 9 季度 GAAP CapEx 脈衝群組規格（與 Atlas /api/v1/capex/pulse 嚴格 1:1 對齊，含 005930.KS 去重）
CAPEX_PULSE_REGIME_ZH: Dict[str, str] = {
    "SURGING_EXPANSION": "高速擴張 (≥+25%)",
    "STEADY_GROWTH": "穩健成長 (+5%~+25%)",
    "PLATEAUING": "高檔盤整 (-5%~+5%)",
    "CONTRACTING": "資本收縮 (≤-5%)",
    "INSUFFICIENT_CAPEX_DATA": "無季報 CapEx 資料",
}

_CAPEX_COHORT_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "cohort_id": "HYPERSCALERS_CSP",
        "title_zh": "四大北美超大規模雲端商 (Hyperscalers CSP)",
        "candidate_node_ids": (
            "COMP_MICROSOFT",
            "COMP_AMAZON",
            "COMP_GOOGLE",
            "COMP_META",
        ),
        "dedup_note": "4 家獨立上市母公司代號 (MSFT / AMZN / GOOGL / META) 嚴格一對一去重",
    },
    {
        "cohort_id": "FAB_MEMORY_CAPEX_ANCHORS",
        "title_zh": "五大先進晶圓代工與記憶體資本支出錨點 (Fab & Memory Anchors)",
        "candidate_node_ids": (
            "COMP_TSMC",
            "COMP_SAMSUNG_FOUNDRY",
            "COMP_SAMSUNG_MEMORY",
            "COMP_INTEL",
            "COMP_SK_HYNIX",
            "COMP_MICRON",
        ),
        "dedup_note": "嚴格依唯一母公司代號 (ticker) 去重：005930.KS 僅以 COMP_SAMSUNG_FOUNDRY 計入一次",
    },
)

_CAPEX_REQUIRED_COMPANY_COLS: Tuple[str, ...] = (
    "latest_quarter_end",
    "capex_latest_usd_bil",
    "capex_yoy_pct",
    "capex_pulse_regime",
)

_CAPEX_REQUIRED_QUARTERLY_COLS: Tuple[str, ...] = (
    "node_id",
    "period_end",
    "fiscal_quarter_label",
    "currency",
    "revenue_usd_bil",
    "capex_usd_bil",
    "capex_intensity_pct",
    "capex_yoy_pct",
)

# Phase 8 實證股價 Lead-Lag 與殘差背離標籤（僅供研究監測，非交易訊號）
LEAD_LAG_SIGNAL_ZH: Dict[str, str] = {
    "UPSTREAM_LEADS": "上游領先",
    "DOWNSTREAM_LEADS": "下游領先",
    "BIDIRECTIONAL": "雙向領先",
    "SYNCHRONOUS_EFFICIENT": "有效市場同步",
    "INSUFFICIENT_PRICE_HISTORY": "樣本不足",
}

DIVERGENCE_STATUS_ZH: Dict[str, str] = {
    "UPSTREAM_OUTPERFORMING": "上游顯著領漲",
    "DOWNSTREAM_OUTPERFORMING": "下游顯著領漲",
    "ALIGNED": "殘差對齊",
    "UNAVAILABLE": "無資料",
}

LEAD_LAG_RESEARCH_CAVEAT: str = (
    "僅供實證研究與背離監測參考，非自動交易訊號或投資建議（3Y 週頻 W-FRI、SPY+SOXX+AR(1) 控制、"
    "Newey-West HAC、唯一代碼對 BH-FDR q<0.10；跨時區 lag-1 具收盤時差效應）。"
)

_LEAD_LAG_REQUIRED_COLS: Tuple[str, ...] = (
    "edge_id",
    "source_node_id",
    "target_node_id",
    "source_ticker",
    "target_ticker",
    "both_standalone",
    "is_cross_border",
    "signal_type",
    "exclusion_reason",
    "source_adf_stationary",
    "target_adf_stationary",
    "forward_fdr_qvalue",
    "reverse_fdr_qvalue",
    "forward_best_lag_weeks",
    "reverse_best_lag_weeks",
    "forward_cum_beta",
    "reverse_cum_beta",
    "forward_half_sample_consistent",
    "reverse_half_sample_consistent",
    "divergence_spread_4w_pct",
    "divergence_zscore_4w",
    "divergence_spread_12w_pct",
    "divergence_zscore_12w",
    "divergence_status",
    "as_of_date",
)


def _normalize_cycle_phase_counts(raw: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """確保 7 大動態景氣週期階段計數鍵值齊全且為整數。"""
    counts: Dict[str, int] = {phase: 0 for phase in CYCLE_PHASE_PRIORITY}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                counts[str(k)] = int(v or 0)
            except (TypeError, ValueError):
                counts[str(k)] = 0
    return counts


def _normalize_cycle_alert_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """標準化 PEAK_ROLLOVER_ALERT / TROUGH_DESTOCKING 拐點企業摘要項目。"""
    return {
        "node_id": item.get("node_id"),
        "name_zh": item.get("name_zh") or item.get("node_id"),
        "ticker": item.get("ticker") or "-",
        "cycle_phase": str(item.get("cycle_phase") or "INSUFFICIENT_QUARTERLY_DATA"),
        "om_qoq_bps": _safe_float(item.get("om_qoq_bps")),
        "gm_qoq_bps": _safe_float(item.get("gm_qoq_bps")),
        "dio_qoq_delta_days": _safe_float(item.get("dio_qoq_delta_days")),
        "inventory_rev_divergence_pp": _safe_float(item.get("inventory_rev_divergence_pp")),
        "cycle_signal_note": item.get("cycle_signal_note"),
        "market_cap_usd_bil": _safe_float(item.get("market_cap_usd_bil")),
    }


def _mcap_desc_sort_key(item: Dict[str, Any]) -> Tuple[int, float, str]:
    mcap = item.get("market_cap_usd_bil")
    return (
        1 if mcap is None else 0,
        -(float(mcap) if mcap is not None else 0.0),
        str(item.get("node_id") or ""),
    )


def _normalize_briefing_restrictions_summary(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    將 Atlas /api/v1/briefing 回傳之 restrictions_summary 標準化為與舊版完全相容之格式：
    - by_corridor 統一轉為 {"US→CN": 24, ...} 字典（支援輸入為 list[dict] 或 dict）
    - top_restricted_nodes 補齊 count / latest_date / sample_rule 欄位
    """
    if not isinstance(raw, dict):
        return {"total_count": 0, "by_corridor": {}, "top_restricted_nodes": []}

    raw_corr = raw.get("by_corridor")
    by_corridor: Dict[str, int] = {}
    if isinstance(raw_corr, dict):
        for k, v in raw_corr.items():
            try:
                by_corridor[str(k)] = int(v or 0)
            except (TypeError, ValueError):
                pass
    elif isinstance(raw_corr, list):
        for entry in raw_corr:
            if not isinstance(entry, dict):
                continue
            reg = str(entry.get("regulating_country") or "").strip().upper()
            tgt = str(entry.get("target_country") or "").strip().upper()
            if reg and tgt:
                key = f"{reg}→{tgt}"
            else:
                key = str(entry.get("corridor") or "UNKNOWN").replace("->", "→")
            try:
                by_corridor[key] = int(entry.get("count") or 0)
            except (TypeError, ValueError):
                by_corridor[key] = 0

    top_nodes: List[Dict[str, Any]] = []
    for node_entry in raw.get("top_restricted_nodes") or []:
        if not isinstance(node_entry, dict):
            continue
        cnt = (
            node_entry.get("count")
            if node_entry.get("count") is not None
            else node_entry.get("restriction_count")
        )
        rules = node_entry.get("rule_names") or []
        sample_rule = node_entry.get("sample_rule") or (str(rules[0]) if rules else "")
        top_nodes.append(
            {
                "node_id": str(node_entry.get("node_id") or ""),
                "name_zh": node_entry.get("name_zh") or node_entry.get("node_id") or "",
                "count": int(cnt or 0),
                "latest_date": str(
                    node_entry.get("latest_date") or node_entry.get("latest_effective_date") or ""
                ),
                "sample_rule": str(sample_rule),
            }
        )

    total_cnt = raw.get("total_count")
    if total_cnt is None:
        total_cnt = sum(by_corridor.values())

    return {
        "total_count": int(total_cnt or 0),
        "by_corridor": by_corridor,
        "top_restricted_nodes": top_nodes[:6],
    }


def _build_cycle_scatter_points_from_radar(radar_rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """自 /api/v1/valuation/radar 項目建構純業務估值防呆散點資料（供 tab_industry 繪圖）。"""
    points: List[Dict[str, Any]] = []
    for r in radar_rows:
        scope = str(r.get("valuation_scope") or "").upper()
        if scope != "STANDALONE_EQUITY":
            continue
        pos_52w = _safe_float(r.get("price_52w_position_pct"))
        eff_om = _safe_float(
            r.get("effective_operating_margin_pct")
            if r.get("effective_operating_margin_pct") is not None
            else r.get("operating_margin_pct")
        )
        ttc_om = _safe_float(r.get("through_the_cycle_om_pct"))
        if pos_52w is None or eff_om is None or ttc_om is None:
            continue
        geo = str(r.get("geopolitical_status") or "").upper()
        points.append(
            {
                "node_id": r.get("node_id"),
                "name_zh": r.get("name_zh"),
                "ticker": r.get("ticker") or "-",
                "subsector_name_zh": r.get("subsector_name_zh") or "-",
                "market_cap_usd_bil": _safe_float(r.get("market_cap_usd_bil")),
                "price_52w_position_pct": round(pos_52w, 2),
                "effective_operating_margin_pct": round(eff_om, 2),
                "through_the_cycle_om_pct": round(ttc_om, 2),
                "om_spread_pp": round(eff_om - ttc_om, 2),
                "trailing_pe": _safe_float(r.get("trailing_pe")),
                "forward_pe": _safe_float(r.get("forward_pe")),
                "cyclical_peak_trap": bool(r.get("cyclical_peak_trap")),
                "geopolitical_status": geo or "CLEAN",
                "cycle_phase": str(r.get("cycle_phase") or "INSUFFICIENT_QUARTERLY_DATA"),
            }
        )
    points.sort(key=_mcap_desc_sort_key)
    return points


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_opt_int(val: Any) -> Optional[int]:
    """安全轉換為整數；嚴格拒絕 None、空字串、bool、NaN、Inf 與非數值字串。"""
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return int(round(f))


def _safe_int(val: Any, default: int = 0) -> int:
    """安全轉換為整數；無法解析或非法值（None/bool/NaN/Inf/非數值）回傳 default。"""
    parsed = _safe_opt_int(val)
    return parsed if parsed is not None else default


def _http_json_request(
    base_url: str,
    path: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> Optional[Dict[str, Any]]:
    """對 Atlas FastAPI 發起短逾時唯讀 HTTP JSON 請求；任何連線/逾時錯誤均回傳 None，絕不拋出中斷系統。"""
    url = f"{base_url.rstrip('/')}{path}"
    data_bytes = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        try:
            data_bytes = json.dumps(payload).encode("utf-8")
        except (TypeError, ValueError) as exc:
            logger.warning("Atlas HTTP request payload not JSON-serializable (%s %s): %s", method, url, exc)
            return None
        headers["Content-Type"] = "application/json"

    req = url_request.Request(url=url, data=data_bytes, headers=headers, method=method)
    try:
        with url_request.urlopen(req, timeout=timeout) as resp:
            if resp.status < 200 or resp.status >= 300:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except (
        url_error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        logger.debug("Atlas HTTP request failed (%s %s): %s", method, url, exc)
        return None


def _open_atlas_sqlite_readonly(db_path: str) -> Optional[sqlite3.Connection]:
    """
    以 SQLite 嚴格唯讀 URI (`mode=ro`) 開啟 Atlas 資料庫。
    絕不建立檔案、不寫入任何資料，亦不複製資料表至 Personal_Quant_Company。
    若無活躍非空 WAL 檔，附加 `immutable=1` 以避免在 Atlas 倉庫留下多餘 `-shm`/`-wal` 暫存檔。
    """
    if not db_path:
        return None
    path_obj = Path(db_path)
    if not path_obj.is_file():
        return None
    try:
        resolved = path_obj.resolve()
        posix_path = resolved.as_posix()
        # Windows 磁碟路徑 (C:/...) 需組裝為 file:///C:/... 並對非 ASCII 路徑字元進行百分比編碼
        encoded_path = url_parse.quote(posix_path, safe="/:")
        wal_path = Path(f"{resolved}-wal")
        has_active_wal = wal_path.is_file() and wal_path.stat().st_size > 0
        query = "mode=ro" if has_active_wal else "mode=ro&immutable=1"
        uri = f"file:///{encoded_path.lstrip('/')}?{query}"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception as exc:
        logger.debug("Failed to open Atlas SQLite read-only (%s): %s", db_path, exc)
        return None


def _classify_hhi_tier(hhi: float) -> str:
    if hhi >= 2500.0:
        return "HIGHLY_CONCENTRATED"
    if hhi >= 1500.0:
        return "MODERATELY_CONCENTRATED"
    return "DIVERSIFIED"


def _effective_margin(segment_val: Any, consolidated_val: Any) -> Optional[float]:
    seg = _safe_float(segment_val)
    if seg is not None:
        return seg
    return _safe_float(consolidated_val)


def _load_node_catalog_from_sqlite(db_path: str) -> Dict[str, Dict[str, Any]]:
    """從 Atlas SQLite (mode=ro) 讀取節點目錄，供 ticker -> node_id 對應使用。"""
    conn = _open_atlas_sqlite_readonly(db_path)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            """
            SELECT
                n.node_id, n.name_zh, n.name_en, n.layer_id,
                c.ticker, c.headquarters_country, c.entity_scope,
                c.valuation_scope, c.cyclical_peak_trap, c.geopolitical_status,
                c.market_cap_usd_bil, c.trailing_pe, c.forward_pe,
                c.price_52w_position_pct, c.operating_margin_pct,
                c.segment_operating_margin_pct, c.through_the_cycle_om_pct
            FROM nodes n
            JOIN companies c ON n.company_id = c.company_id
            """
        ).fetchall()
        catalog: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            catalog[str(r["node_id"])] = dict(r)
        return catalog
    except Exception as exc:
        logger.debug("Atlas node catalog query failed: %s", exc)
        return {}
    finally:
        conn.close()


def _load_node_catalog_from_http(
    base_url: str, timeout: float = DEFAULT_HTTP_TIMEOUT_SEC
) -> Dict[str, Dict[str, Any]]:
    """從 Atlas HTTP `/api/v1/valuation/radar` 讀取完整企業節點目錄。"""
    resp = _http_json_request(
        base_url, "/api/v1/valuation/radar?pure_play_only=false", timeout=timeout
    )
    if not resp or resp.get("status") != "success":
        return {}
    catalog: Dict[str, Dict[str, Any]] = {}
    for item in resp.get("data") or []:
        nid = str(item.get("node_id") or "").strip()
        if nid:
            catalog[nid] = item
    return catalog


def _build_ticker_lookup(catalog: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """
    依優先序 (CONSOLIDATED > BUSINESS_UNIT > INTERNAL_DIVISION) 建立大寫 ticker -> node_id 對照表，
    並自動為 4 碼台股 `.TW` / `.TWO` 代碼建立裸碼對應（精確代碼優先於裸碼）。
    """
    exact_lookup: Dict[str, Tuple[int, str]] = {}
    tw_bare_lookup: Dict[str, Tuple[int, str]] = {}
    for nid, info in catalog.items():
        raw_ticker = str(info.get("ticker") or "").strip().upper()
        if not raw_ticker or raw_ticker == "PRIVATE":
            continue
        scope = str(info.get("entity_scope") or "CONSOLIDATED").upper()
        priority = _ENTITY_SCOPE_PRIORITY.get(scope, 0)
        prev = exact_lookup.get(raw_ticker)
        if prev is None or priority > prev[0] or (priority == prev[0] and nid < prev[1]):
            exact_lookup[raw_ticker] = (priority, nid)

        if raw_ticker.endswith(".TW") or raw_ticker.endswith(".TWO"):
            bare_tw = raw_ticker.split(".", 1)[0]
            if len(bare_tw) == 4 and bare_tw.isdigit():
                prev_bare = tw_bare_lookup.get(bare_tw)
                if (
                    prev_bare is None
                    or priority > prev_bare[0]
                    or (priority == prev_bare[0] and nid < prev_bare[1])
                ):
                    tw_bare_lookup[bare_tw] = (priority, nid)

    merged: Dict[str, str] = {t: pair[1] for t, pair in tw_bare_lookup.items()}
    for t, pair in exact_lookup.items():
        merged[t] = pair[1]
    return merged


def parse_watchlist_input(raw_text: str) -> List[Dict[str, Any]]:
    """
    解析使用者輸入之衛星持股觀察清單，支援兩種格式：
    - 等權格式：'NVDA, TSM, ASML, AVGO'
    - 指定權重格式：'NVDA:40, TSM:30, ASML:20, AVGO:10' (或使用 = 分隔)
    """
    if not raw_text or not raw_text.strip():
        return []
    tokens = [tok.strip() for tok in re.split(r"[,;\n\r]+", raw_text) if tok.strip()]
    parsed: List[Dict[str, Any]] = []
    for tok in tokens:
        if ":" in tok or "=" in tok:
            sep = ":" if ":" in tok else "="
            sym_part, weight_part = tok.split(sep, 1)
            sym = sym_part.strip().upper()
            w = _safe_float(weight_part.strip().rstrip("%"))
            if sym and w is not None and w > 0:
                parsed.append({"symbol": sym, "weight": w, "sec_type": "STK"})
        else:
            sym = tok.strip().upper()
            if sym:
                parsed.append({"symbol": sym, "weight": 1.0, "sec_type": "STK"})
    return parsed


def is_non_supply_chain_macro_asset(symbol: str, sec_type: str = "") -> bool:
    """判斷標的是否屬於應排除之總經期貨、外匯、公債或指數/主題 ETF（與 Atlas 排除規則同步）。"""
    st_upper = str(sec_type or "").strip().upper()
    if st_upper and st_upper not in ("STK", "EQUITY", "STOCK"):
        return True
    raw = str(symbol or "").strip().upper()
    if not raw:
        return True
    if raw.startswith("/") or raw.startswith("^"):
        return True
    if raw.endswith("=F") or raw.endswith("=X"):
        return True
    clean = raw.lstrip("/")
    return clean in NON_SUPPLY_CHAIN_EXCLUSIONS


def map_holdings_to_atlas_nodes(
    holdings: Sequence[Dict[str, Any]],
    catalog: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """
    將原始部位/觀察清單嚴格映射至 Atlas 實體供應鏈節點：
    - 排除總經期貨/債券/寬基 ETF（不得硬塞進供應鏈 X-Ray）
    - 處理美股 ADR (如 TSM -> COMP_TSMC, ASML -> COMP_ASML) 與重複節點合併
    - 精確揭露「已覆蓋部位 % vs 未覆蓋資產 %」
    """
    ticker_lookup = _build_ticker_lookup(catalog)
    total_weight = 0.0
    covered_weight = 0.0
    merged_by_node: Dict[str, Dict[str, Any]] = {}
    excluded_macro: List[Dict[str, Any]] = []
    unmatched_equities: List[Dict[str, Any]] = []
    mapping_notes: List[str] = []

    for item in holdings:
        raw_sym = str(item.get("symbol") or item.get("ticker") or item.get("node_id") or "").strip()
        sec_type = str(item.get("sec_type") or "").strip().upper()
        weight_val = _safe_float(
            item.get("weight_pct")
            if item.get("weight_pct") is not None
            else (item.get("weight") if item.get("weight") is not None else item.get("market_value"))
        )
        if not raw_sym or weight_val is None or weight_val <= 0:
            continue

        total_weight += weight_val
        sym_upper = raw_sym.upper()

        # 1. 若直接傳入合法的 COMP_* node_id，直接採用
        if sym_upper in catalog:
            resolved_node_id = sym_upper
        else:
            # 2. 排除期貨、外匯、債券與寬基/板塊 ETF
            if is_non_supply_chain_macro_asset(sym_upper, sec_type):
                excluded_macro.append(
                    {
                        "symbol": raw_sym,
                        "sec_type": sec_type or "MACRO",
                        "raw_weight": weight_val,
                        "reason": "總經期貨/外匯/公債或指數 ETF，非半導體實體供應鏈個股",
                    }
                )
                continue

            # 3. 優先走 ADR / 明確主實體映射，再走資料庫精確代碼映射
            resolved_node_id = None
            alias_target = US_ADR_AND_ALIAS_TO_NODE.get(sym_upper)
            if alias_target and alias_target in catalog:
                resolved_node_id = alias_target
                db_ticker = catalog[alias_target].get("ticker")
                if db_ticker and str(db_ticker).upper() != sym_upper:
                    mapping_notes.append(f"{sym_upper} → {alias_target} ({db_ticker})")
                elif sym_upper == "AAPL":
                    mapping_notes.append("AAPL → COMP_APPLE (整機主體去重)")
                elif sym_upper == "005930.KS":
                    mapping_notes.append("005930.KS → COMP_SAMSUNG_MEMORY (記憶體主體預設)")
            elif sym_upper in ticker_lookup:
                resolved_node_id = ticker_lookup[sym_upper]
                db_ticker = catalog[resolved_node_id].get("ticker")
                if db_ticker and str(db_ticker).upper() != sym_upper:
                    mapping_notes.append(f"{sym_upper} → {resolved_node_id} ({db_ticker})")

        if not resolved_node_id or resolved_node_id not in catalog:
            unmatched_equities.append(
                {
                    "symbol": raw_sym,
                    "sec_type": sec_type or "STK",
                    "raw_weight": weight_val,
                    "reason": f"未收錄於 Atlas {len(catalog)} 家半導體/AI 硬體實體供應鏈節點",
                }
            )
            continue

        covered_weight += weight_val
        node_info = catalog[resolved_node_id]
        if resolved_node_id not in merged_by_node:
            merged_by_node[resolved_node_id] = {
                "node_id": resolved_node_id,
                "name_zh": node_info.get("name_zh") or resolved_node_id,
                "ticker": node_info.get("ticker") or sym_upper,
                "headquarters_country": node_info.get("headquarters_country") or "UNKNOWN",
                "raw_weight": 0.0,
                "source_symbols": [],
            }
        merged_by_node[resolved_node_id]["raw_weight"] += weight_val
        if sym_upper not in merged_by_node[resolved_node_id]["source_symbols"]:
            merged_by_node[resolved_node_id]["source_symbols"].append(sym_upper)

    if total_weight <= 0:
        return {
            "total_input_weight": 0.0,
            "covered_weight": 0.0,
            "covered_pct": 0.0,
            "uncovered_weight": 0.0,
            "uncovered_pct": 0.0,
            "mapped_holdings": [],
            "excluded_non_supply_chain": excluded_macro,
            "unmatched_equities": unmatched_equities,
            "mapping_notes": mapping_notes,
        }

    covered_pct = round((covered_weight / total_weight) * 100.0, 2)
    uncovered_weight = max(0.0, total_weight - covered_weight)
    uncovered_pct = round(100.0 - covered_pct, 2)

    mapped_holdings: List[Dict[str, Any]] = []
    if covered_weight > 0:
        for entry in merged_by_node.values():
            norm_pct = round((entry["raw_weight"] / covered_weight) * 100.0, 4)
            mapped_holdings.append(
                {
                    **entry,
                    "weight_pct": norm_pct,
                    "portfolio_share_pct": round((entry["raw_weight"] / total_weight) * 100.0, 2),
                }
            )
        mapped_holdings.sort(key=lambda x: (-x["weight_pct"], x["node_id"]))

    return {
        "total_input_weight": round(total_weight, 4),
        "covered_weight": round(covered_weight, 4),
        "covered_pct": covered_pct,
        "uncovered_weight": round(uncovered_weight, 4),
        "uncovered_pct": uncovered_pct,
        "mapped_holdings": mapped_holdings,
        "excluded_non_supply_chain": excluded_macro,
        "unmatched_equities": unmatched_equities,
        "mapping_notes": sorted(set(mapping_notes)),
    }


def read_account_tracked_assets_readonly(
    daemon_status_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    嚴格唯讀讀取本機 `daemon_status.json` 中自動交易系統追蹤資產清單（絕不開啟 IBKR Socket）。
    回傳標準化清單供覆蓋率診斷使用。
    """
    if daemon_status_path is None:
        project_root = Path(__file__).resolve().parent.parent
        daemon_status_path = str(project_root / "daemon_status.json")
    path_obj = Path(daemon_status_path)
    if not path_obj.is_file():
        return []
    try:
        with path_obj.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        regimes = data.get("asset_regimes") or {}
        if not isinstance(regimes, dict):
            return []
        assets: List[Dict[str, Any]] = []
        for sym in regimes.keys():
            sym_str = str(sym).strip()
            if not sym_str:
                continue
            sec_type = "FUT" if sym_str.startswith("/") else "STK"
            assets.append({"symbol": sym_str, "weight": 1.0, "sec_type": sec_type})
        return assets
    except Exception as exc:
        logger.debug("Read daemon_status.json failed: %s", exc)
        return []


def _summarize_restrictions_rows(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_pair: Dict[str, int] = {}
    node_hits: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        reg = str(r.get("regulating_country") or "UNKNOWN")
        tgt = str(r.get("target_country") or "UNKNOWN")
        pair_key = f"{reg}→{tgt}"
        by_pair[pair_key] = by_pair.get(pair_key, 0) + 1

        nid = str(r.get("node_id") or "")
        if nid:
            if nid not in node_hits:
                node_hits[nid] = {
                    "node_id": nid,
                    "name_zh": r.get("node_name_zh") or r.get("name_zh") or nid,
                    "count": 0,
                    "latest_date": str(r.get("effective_date") or ""),
                    "sample_rule": str(r.get("rule_name") or ""),
                }
            node_hits[nid]["count"] += 1
            eff = str(r.get("effective_date") or "")
            if eff > node_hits[nid]["latest_date"]:
                node_hits[nid]["latest_date"] = eff
                node_hits[nid]["sample_rule"] = str(r.get("rule_name") or "")

    top_nodes = sorted(
        node_hits.values(),
        key=lambda x: (-x["count"], x["node_id"]),
    )[:6]

    return {
        "total_count": len(rows),
        "by_corridor": dict(sorted(by_pair.items(), key=lambda kv: (-kv[1], kv[0]))),
        "top_restricted_nodes": top_nodes,
    }


def _build_briefing_from_http(
    base_url: str,
    timeout: float,
    top_n_bottlenecks: int,
) -> Optional[Dict[str, Any]]:
    health = _http_json_request(base_url, "/api/v1/health", timeout=timeout)
    if not isinstance(health, dict) or str(health.get("status") or "").strip().lower() not in ("ok", "healthy"):
        return None
    db_health = health.get("database")
    if isinstance(db_health, dict) and db_health.get("status") is not None:
        if str(db_health.get("status")).strip().lower() not in ("ok", "healthy"):
            return None

    db_meta = health.get("database") or {}

    # 快速 1-shot 路徑：優先呼叫 Atlas Phase 5/6 快取端點 /api/v1/briefing + /api/v1/valuation/radar?pure_play_only=true
    brief_resp = _http_json_request(
        base_url,
        f"/api/v1/briefing?top_n={int(top_n_bottlenecks)}&margin_basis=ttm",
        timeout=timeout,
    )
    if (
        isinstance(brief_resp, dict)
        and brief_resp.get("status") == "success"
        and isinstance(brief_resp.get("data"), dict)
    ):
        bdata = brief_resp["data"]
        radar_pure_resp = _http_json_request(
            base_url, "/api/v1/valuation/radar?pure_play_only=true", timeout=timeout
        )
        radar_pure_rows = (
            (radar_pure_resp.get("data") or [])
            if (isinstance(radar_pure_resp, dict) and radar_pure_resp.get("status") == "success")
            else []
        )
        radar_pure_summary = (
            (radar_pure_resp.get("summary") or {})
            if (isinstance(radar_pure_resp, dict) and radar_pure_resp.get("status") == "success")
            else {}
        )
        radar_by_id = {str(r.get("node_id")): r for r in radar_pure_rows if r.get("node_id")}

        top_bottlenecks: List[Dict[str, Any]] = []
        for entry in (bdata.get("top_bottlenecks") or [])[:top_n_bottlenecks]:
            nid = str(entry.get("node_id") or "")
            meta = radar_by_id.get(nid, {})
            top_bottlenecks.append(
                {
                    "node_id": nid,
                    "name_zh": entry.get("name_zh") or meta.get("name_zh") or nid,
                    "ticker": entry.get("ticker") or meta.get("ticker") or "-",
                    "layer_id": entry.get("layer_id") or meta.get("layer_id"),
                    "spillover_value_added_loss_bil": _safe_float(
                        entry.get("spillover_value_added_loss_bil")
                    ),
                    "systemic_value_added_loss_bil": _safe_float(
                        entry.get("systemic_value_added_loss_bil")
                    ),
                    "downstream_affected_count": int(entry.get("downstream_affected_count") or 0),
                    "ghosh_linear_multiplier": _safe_float(entry.get("ghosh_linear_multiplier")),
                    "metric_type": "ghosh_spillover_vaar",
                }
            )

        standalone_traps: List[Dict[str, Any]] = []
        for t in bdata.get("cyclical_peak_traps") or []:
            nid = str(t.get("node_id") or "")
            rm = radar_by_id.get(nid, {})
            eff_om_raw = (
                t.get("effective_operating_margin_pct")
                if t.get("effective_operating_margin_pct") is not None
                else (
                    rm.get("effective_operating_margin_pct")
                    if rm.get("effective_operating_margin_pct") is not None
                    else t.get("operating_margin_pct")
                )
            )
            geo = str(t.get("geopolitical_status") or rm.get("geopolitical_status") or "CLEAN").upper()
            standalone_traps.append(
                {
                    "node_id": nid,
                    "name_zh": t.get("name_zh") or rm.get("name_zh") or nid,
                    "ticker": t.get("ticker") or rm.get("ticker") or "-",
                    "market_cap_usd_bil": _safe_float(t.get("market_cap_usd_bil")),
                    "trailing_pe": _safe_float(t.get("trailing_pe")),
                    "forward_pe": _safe_float(t.get("forward_pe")),
                    "price_52w_position_pct": _safe_float(t.get("price_52w_position_pct")),
                    "effective_operating_margin_pct": _safe_float(eff_om_raw),
                    "through_the_cycle_om_pct": _safe_float(t.get("through_the_cycle_om_pct")),
                    "spillover_value_added_loss_bil": _safe_float(
                        t.get("spillover_value_added_loss_bil")
                    ),
                    "geopolitical_status": geo or "CLEAN",
                    "cycle_phase": str(
                        t.get("cycle_phase") or rm.get("cycle_phase") or "INSUFFICIENT_QUARTERLY_DATA"
                    ),
                    "om_qoq_bps": _safe_float(
                        t.get("om_qoq_bps") if t.get("om_qoq_bps") is not None else rm.get("om_qoq_bps")
                    ),
                    "gm_qoq_bps": _safe_float(
                        t.get("gm_qoq_bps") if t.get("gm_qoq_bps") is not None else rm.get("gm_qoq_bps")
                    ),
                    "dio_qoq_delta_days": _safe_float(
                        t.get("dio_qoq_delta_days")
                        if t.get("dio_qoq_delta_days") is not None
                        else rm.get("dio_qoq_delta_days")
                    ),
                    "inventory_rev_divergence_pp": _safe_float(
                        t.get("inventory_rev_divergence_pp")
                        if t.get("inventory_rev_divergence_pp") is not None
                        else rm.get("inventory_rev_divergence_pp")
                    ),
                    "cycle_signal_note": t.get("cycle_signal_note") or rm.get("cycle_signal_note"),
                }
            )
        standalone_traps.sort(key=_mcap_desc_sort_key)

        peak_rollover_alerts = [
            _normalize_cycle_alert_item(item)
            for item in (bdata.get("peak_rollover_alerts") or [])[:5]
        ]
        trough_destocking_candidates = [
            _normalize_cycle_alert_item(item)
            for item in (bdata.get("trough_destocking_candidates") or [])[:5]
        ]

        cycle_scatter_points = _build_cycle_scatter_points_from_radar(radar_pure_rows)

        raw_extremes = bdata.get("valuation_extremes") or {}
        high_52w = [
            {
                "node_id": x.get("node_id"),
                "name_zh": x.get("name_zh"),
                "ticker": x.get("ticker") or "-",
                "price_52w_position_pct": _safe_float(x.get("price_52w_position_pct")),
                "forward_pe": _safe_float(x.get("forward_pe")),
                "cyclical_peak_trap": bool(x.get("cyclical_peak_trap")),
            }
            for x in (raw_extremes.get("high_52w") or [])[:3]
        ]
        low_52w = [
            {
                "node_id": x.get("node_id"),
                "name_zh": x.get("name_zh"),
                "ticker": x.get("ticker") or "-",
                "price_52w_position_pct": _safe_float(x.get("price_52w_position_pct")),
                "forward_pe": _safe_float(x.get("forward_pe")),
                "cyclical_peak_trap": bool(x.get("cyclical_peak_trap")),
            }
            for x in (raw_extremes.get("low_52w") or [])[:3]
        ]

        rest_summary = _normalize_briefing_restrictions_summary(bdata.get("restrictions_summary"))
        raw_stats = bdata.get("universe_stats") or {}
        cycle_phase_counts = _normalize_cycle_phase_counts(raw_stats.get("cycle_phase_counts"))
        as_of_date = (
            bdata.get("as_of_date")
            or bdata.get("fetched_at_latest")
            or radar_pure_summary.get("as_of_date")
            or "N/A"
        )

        return {
            "available": True,
            "source_mode": "http_live",
            "source_label": "Atlas Live HTTP API (1-Shot 快取簡報 + 共單調 Ghosh 引擎)",
            "as_of_date": as_of_date,
            "universe_stats": {
                "total_nodes": int(raw_stats.get("total_nodes") or db_meta.get("nodes") or 0),
                "total_edges": int(raw_stats.get("total_edges") or db_meta.get("edges") or 0),
                "pure_play_count": int(
                    raw_stats.get("pure_play_count")
                    or radar_pure_summary.get("pure_play_count")
                    or len(cycle_scatter_points)
                ),
                "cyclical_trap_standalone_count": int(
                    raw_stats.get("cyclical_trap_standalone_count")
                    if raw_stats.get("cyclical_trap_standalone_count") is not None
                    else len(standalone_traps)
                ),
                "cyclical_trap_parent_count": int(raw_stats.get("cyclical_trap_parent_count") or 0),
                "export_controlled_nodes_count": int(
                    raw_stats.get("export_controlled_nodes_count") or 0
                ),
                "entity_list_nodes_count": int(raw_stats.get("entity_list_nodes_count") or 0),
                "restrictions_count": int(
                    raw_stats.get("restrictions_count")
                    if raw_stats.get("restrictions_count") is not None
                    else rest_summary["total_count"]
                ),
                "cycle_phase_counts": cycle_phase_counts,
            },
            "top_bottlenecks": top_bottlenecks,
            "cyclical_peak_traps": standalone_traps,
            "peak_rollover_alerts": peak_rollover_alerts,
            "trough_destocking_candidates": trough_destocking_candidates,
            "cycle_scatter_points": cycle_scatter_points,
            "valuation_extremes": {
                "high_52w": high_52w,
                "low_52w": low_52w,
            },
            "restrictions_summary": rest_summary,
            "caveat": (
                f"數據取自 Atlas Live API /api/v1/briefing（財報/估值基準時間：{as_of_date}）；"
                "瓶頸外溢損失為 50% 產能衝擊 × 90 天 TTM 口徑之共單調 Ghosh 模擬估計，"
                "並整合 Phase 6 季報基本面拐點分類。"
            ),
        }

    # 向下相容降級路徑：若舊版 Atlas 尚未提供 /api/v1/briefing，無縫回退至 3-call 組裝
    radar_resp = _http_json_request(
        base_url, "/api/v1/valuation/radar?pure_play_only=false", timeout=timeout
    )
    sys_resp = _http_json_request(
        base_url,
        "/api/v1/simulate/systemic-risk?shock_pct=50&duration_days=90&max_depth=5&margin_basis=ttm",
        timeout=timeout,
    )
    rest_resp = _http_json_request(base_url, "/api/v1/restrictions", timeout=timeout)

    if not radar_resp or radar_resp.get("status") != "success":
        return None
    if not sys_resp or sys_resp.get("status") != "success":
        return None

    radar_rows = radar_resp.get("data") or []
    radar_summary = radar_resp.get("summary") or {}
    sys_rows = sys_resp.get("data") or []
    rest_rows = (rest_resp or {}).get("data") or []

    radar_by_id = {str(r.get("node_id")): r for r in radar_rows if r.get("node_id")}

    # 1. Top N 系統性實體瓶頸（共單調 Ghosh 90d/50% 外溢 VAaR）
    top_bottlenecks = []
    for entry in sys_rows[:top_n_bottlenecks]:
        nid = str(entry.get("node_id") or "")
        meta = radar_by_id.get(nid, {})
        top_bottlenecks.append(
            {
                "node_id": nid,
                "name_zh": entry.get("name_zh") or meta.get("name_zh") or nid,
                "ticker": meta.get("ticker") or "-",
                "layer_id": entry.get("layer_id") or meta.get("layer_id"),
                "spillover_value_added_loss_bil": _safe_float(
                    entry.get("spillover_value_added_loss_bil")
                ),
                "systemic_value_added_loss_bil": _safe_float(
                    entry.get("systemic_value_added_loss_bil")
                ),
                "downstream_affected_count": int(entry.get("downstream_affected_count") or 0),
                "ghosh_linear_multiplier": _safe_float(entry.get("ghosh_linear_multiplier")),
                "metric_type": "ghosh_spillover_vaar",
            }
        )

    # 2. 景氣高點低本益比陷阱 (嚴格區分 STANDALONE_EQUITY vs PARENT_EQUITY) + Phase 6 拐點統計
    standalone_traps = []
    parent_traps_count = 0
    standalone_with_52w: List[Dict[str, Any]] = []
    cycle_scatter_points = _build_cycle_scatter_points_from_radar(radar_rows)
    peak_rollover_alerts: List[Dict[str, Any]] = []
    trough_destocking_candidates: List[Dict[str, Any]] = []
    cycle_phase_counts: Dict[str, int] = {phase: 0 for phase in CYCLE_PHASE_PRIORITY}
    export_controlled_count = 0
    entity_list_count = 0

    for r in radar_rows:
        geo = str(r.get("geopolitical_status") or "").upper()
        if geo == "EXPORT_CONTROLLED":
            export_controlled_count += 1
        elif geo == "ENTITY_LIST":
            entity_list_count += 1

        scope = str(r.get("valuation_scope") or "").upper()
        is_trap = bool(r.get("cyclical_peak_trap"))
        c_phase = str(r.get("cycle_phase") or "INSUFFICIENT_QUARTERLY_DATA")
        cycle_phase_counts[c_phase] = cycle_phase_counts.get(c_phase, 0) + 1

        eff_om = _safe_float(r.get("effective_operating_margin_pct"))
        ttc_om = _safe_float(r.get("through_the_cycle_om_pct"))
        pos_52w = _safe_float(r.get("price_52w_position_pct"))
        mcap = _safe_float(r.get("market_cap_usd_bil"))

        if is_trap:
            if scope == "STANDALONE_EQUITY":
                standalone_traps.append(
                    {
                        "node_id": r.get("node_id"),
                        "name_zh": r.get("name_zh"),
                        "ticker": r.get("ticker") or "-",
                        "market_cap_usd_bil": mcap,
                        "trailing_pe": _safe_float(r.get("trailing_pe")),
                        "forward_pe": _safe_float(r.get("forward_pe")),
                        "price_52w_position_pct": pos_52w,
                        "effective_operating_margin_pct": eff_om,
                        "through_the_cycle_om_pct": ttc_om,
                        "spillover_value_added_loss_bil": _safe_float(
                            r.get("spillover_value_added_loss_bil")
                        ),
                        "geopolitical_status": geo or "CLEAN",
                        "cycle_phase": c_phase,
                        "om_qoq_bps": _safe_float(r.get("om_qoq_bps")),
                        "gm_qoq_bps": _safe_float(r.get("gm_qoq_bps")),
                        "dio_qoq_delta_days": _safe_float(r.get("dio_qoq_delta_days")),
                        "inventory_rev_divergence_pp": _safe_float(
                            r.get("inventory_rev_divergence_pp")
                        ),
                        "cycle_signal_note": r.get("cycle_signal_note"),
                    }
                )
            else:
                parent_traps_count += 1

        if scope == "STANDALONE_EQUITY":
            if c_phase == "PEAK_ROLLOVER_ALERT":
                peak_rollover_alerts.append(_normalize_cycle_alert_item(r))
            elif c_phase == "TROUGH_DESTOCKING":
                trough_destocking_candidates.append(_normalize_cycle_alert_item(r))

            if pos_52w is not None:
                standalone_with_52w.append(
                    {
                        "node_id": r.get("node_id"),
                        "name_zh": r.get("name_zh"),
                        "ticker": r.get("ticker") or "-",
                        "price_52w_position_pct": pos_52w,
                        "forward_pe": _safe_float(r.get("forward_pe")),
                        "cyclical_peak_trap": is_trap,
                    }
                )

    if isinstance(radar_summary.get("cycle_phase_counts"), dict):
        cycle_phase_counts = _normalize_cycle_phase_counts(radar_summary.get("cycle_phase_counts"))

    standalone_traps.sort(key=_mcap_desc_sort_key)
    peak_rollover_alerts.sort(key=_mcap_desc_sort_key)
    peak_rollover_alerts = peak_rollover_alerts[:5]
    trough_destocking_candidates.sort(key=_mcap_desc_sort_key)
    trough_destocking_candidates = trough_destocking_candidates[:5]
    standalone_with_52w.sort(key=lambda x: (-x["price_52w_position_pct"], str(x["node_id"])))

    as_of_date = radar_summary.get("as_of_date") or "N/A"

    return {
        "available": True,
        "source_mode": "http_live",
        "source_label": "Atlas Live HTTP API (共單調 Ghosh 引擎即時計算)",
        "as_of_date": as_of_date,
        "universe_stats": {
            "total_nodes": int(db_meta.get("nodes") or len(radar_rows)),
            "total_edges": int(db_meta.get("edges") or 0),
            "pure_play_count": int(radar_summary.get("pure_play_count") or len(standalone_with_52w)),
            "cyclical_trap_standalone_count": len(standalone_traps),
            "cyclical_trap_parent_count": parent_traps_count,
            "export_controlled_nodes_count": export_controlled_count,
            "entity_list_nodes_count": entity_list_count,
            "restrictions_count": len(rest_rows),
            "cycle_phase_counts": cycle_phase_counts,
        },
        "top_bottlenecks": top_bottlenecks,
        "cyclical_peak_traps": standalone_traps,
        "peak_rollover_alerts": peak_rollover_alerts,
        "trough_destocking_candidates": trough_destocking_candidates,
        "cycle_scatter_points": cycle_scatter_points,
        "valuation_extremes": {
            "high_52w": standalone_with_52w[:3],
            "low_52w": list(reversed(standalone_with_52w[-3:])) if len(standalone_with_52w) >= 3 else [],
        },
        "restrictions_summary": _summarize_restrictions_rows(rest_rows),
        "caveat": (
            f"數據取自 Atlas Live API（財報/估值基準時間：{as_of_date}）；"
            "瓶頸外溢損失為 50% 產能衝擊 × 90 天 TTM 口徑之共單調 Ghosh 模擬估計。"
        ),
    }


def _build_briefing_from_sqlite_readonly(
    db_path: str,
    top_n_bottlenecks: int,
) -> Optional[Dict[str, Any]]:
    """
    Atlas FastAPI 未啟動時之嚴格唯讀 SQLite (`mode=ro`) 降級快照：
    只讀既有欄位（估值、cyclical_peak_trap、跨週期營益率、Phase 6 季報景氣拐點、出口管制、單一獨家邊結構），
    絕不複製表、絕不重寫 Ghosh 模擬器。
    """
    conn = _open_atlas_sqlite_readonly(db_path)
    if conn is None:
        return None
    try:
        cur = conn.cursor()
        total_nodes = int(cur.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
        total_edges = int(cur.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
        latest_row = cur.execute(
            "SELECT MAX(fetched_at) FROM companies WHERE fetched_at IS NOT NULL"
        ).fetchone()
        as_of_date = str(latest_row[0]) if (latest_row and latest_row[0]) else "N/A"

        # 動態偵測 companies 資料表欄位，確保舊版 SQLite schema (無 cycle_phase 欄位) 亦可乾淨運作
        existing_comp_cols = {
            str(r[1]) for r in cur.execute("PRAGMA table_info(companies)").fetchall()
        }
        phase6_select_exprs = ", ".join(
            f"c.{col}" if col in existing_comp_cols else f"NULL AS {col}"
            for col in _PHASE6_OPTIONAL_COLUMNS
        )

        comp_rows = [
            dict(r)
            for r in cur.execute(
                f"""
                SELECT
                    n.node_id, n.name_zh, n.layer_id,
                    s.name_zh AS subsector_name_zh,
                    c.ticker, c.headquarters_country, c.market_cap_usd_bil,
                    c.operating_margin_pct, c.segment_operating_margin_pct,
                    c.through_the_cycle_om_pct, c.trailing_pe, c.forward_pe,
                    c.price_52w_position_pct, c.valuation_scope,
                    c.cyclical_peak_trap, c.geopolitical_status,
                    {phase6_select_exprs}
                FROM nodes n
                JOIN companies c ON n.company_id = c.company_id
                LEFT JOIN subsectors s ON n.subsector_id = s.subsector_id
                """
            ).fetchall()
        ]

        # 單一獨家瓶頸結構代理（嚴格標註為結構邊數，不偽裝為 Ghosh VAaR）
        edge_rows = [
            dict(r)
            for r in cur.execute(
                """
                SELECT
                    e.source_node_id AS node_id,
                    n.name_zh,
                    n.layer_id,
                    c.ticker,
                    COUNT(*) AS total_out_edges,
                    SUM(CASE WHEN e.is_single_source = 1 THEN 1 ELSE 0 END) AS single_source_edges,
                    COUNT(DISTINCT e.target_node_id) AS direct_downstream_count
                FROM edges e
                JOIN nodes n ON e.source_node_id = n.node_id
                LEFT JOIN companies c ON n.company_id = c.company_id
                GROUP BY e.source_node_id
                ORDER BY single_source_edges DESC, total_out_edges DESC, e.source_node_id ASC
                LIMIT ?
                """,
                (int(top_n_bottlenecks),),
            ).fetchall()
        ]

        rest_rows = [
            dict(r)
            for r in cur.execute(
                """
                SELECT
                    g.restriction_id, g.regulating_country, g.target_country,
                    g.node_id, n.name_zh AS node_name_zh, g.rule_name, g.effective_date
                FROM geopolitical_restrictions g
                LEFT JOIN nodes n ON g.node_id = n.node_id
                """
            ).fetchall()
        ]

        top_bottlenecks = [
            {
                "node_id": r["node_id"],
                "name_zh": r["name_zh"] or r["node_id"],
                "ticker": r["ticker"] or "-",
                "layer_id": r["layer_id"],
                "single_source_edges": int(r["single_source_edges"] or 0),
                "total_out_edges": int(r["total_out_edges"] or 0),
                "direct_downstream_count": int(r["direct_downstream_count"] or 0),
                "metric_type": "single_source_degree_proxy",
            }
            for r in edge_rows
        ]

        standalone_traps: List[Dict[str, Any]] = []
        parent_traps_count = 0
        standalone_with_52w: List[Dict[str, Any]] = []
        cycle_scatter_points: List[Dict[str, Any]] = []
        peak_rollover_alerts: List[Dict[str, Any]] = []
        trough_destocking_candidates: List[Dict[str, Any]] = []
        cycle_phase_counts: Dict[str, int] = {phase: 0 for phase in CYCLE_PHASE_PRIORITY}
        pure_play_count = 0
        export_controlled_count = 0
        entity_list_count = 0

        for r in comp_rows:
            geo = str(r.get("geopolitical_status") or "").upper()
            if geo == "EXPORT_CONTROLLED":
                export_controlled_count += 1
            elif geo == "ENTITY_LIST":
                entity_list_count += 1
            scope = str(r.get("valuation_scope") or "").upper()
            if scope == "STANDALONE_EQUITY":
                pure_play_count += 1
            is_trap = bool(r.get("cyclical_peak_trap"))
            c_phase = str(r.get("cycle_phase") or "INSUFFICIENT_QUARTERLY_DATA")
            cycle_phase_counts[c_phase] = cycle_phase_counts.get(c_phase, 0) + 1

            eff_om = _effective_margin(
                r.get("segment_operating_margin_pct"), r.get("operating_margin_pct")
            )
            ttc_om = _safe_float(r.get("through_the_cycle_om_pct"))
            pos_52w = _safe_float(r.get("price_52w_position_pct"))
            mcap = _safe_float(r.get("market_cap_usd_bil"))

            if is_trap:
                if scope == "STANDALONE_EQUITY":
                    standalone_traps.append(
                        {
                            "node_id": r["node_id"],
                            "name_zh": r["name_zh"],
                            "ticker": r.get("ticker") or "-",
                            "market_cap_usd_bil": mcap,
                            "trailing_pe": _safe_float(r.get("trailing_pe")),
                            "forward_pe": _safe_float(r.get("forward_pe")),
                            "price_52w_position_pct": pos_52w,
                            "effective_operating_margin_pct": eff_om,
                            "through_the_cycle_om_pct": ttc_om,
                            "spillover_value_added_loss_bil": None,
                            "geopolitical_status": geo or "CLEAN",
                            "cycle_phase": c_phase,
                            "om_qoq_bps": _safe_float(r.get("om_qoq_bps")),
                            "gm_qoq_bps": _safe_float(r.get("gm_qoq_bps")),
                            "dio_qoq_delta_days": _safe_float(r.get("dio_qoq_delta_days")),
                            "inventory_rev_divergence_pp": _safe_float(
                                r.get("inventory_rev_divergence_pp")
                            ),
                            "cycle_signal_note": r.get("cycle_signal_note"),
                        }
                    )
                else:
                    parent_traps_count += 1

            if scope == "STANDALONE_EQUITY":
                if c_phase == "PEAK_ROLLOVER_ALERT":
                    peak_rollover_alerts.append(_normalize_cycle_alert_item(r))
                elif c_phase == "TROUGH_DESTOCKING":
                    trough_destocking_candidates.append(_normalize_cycle_alert_item(r))

            if scope == "STANDALONE_EQUITY" and pos_52w is not None:
                standalone_with_52w.append(
                    {
                        "node_id": r["node_id"],
                        "name_zh": r["name_zh"],
                        "ticker": r.get("ticker") or "-",
                        "price_52w_position_pct": pos_52w,
                        "forward_pe": _safe_float(r.get("forward_pe")),
                        "cyclical_peak_trap": is_trap,
                    }
                )
                if eff_om is not None and ttc_om is not None:
                    cycle_scatter_points.append(
                        {
                            "node_id": r["node_id"],
                            "name_zh": r["name_zh"],
                            "ticker": r.get("ticker") or "-",
                            "subsector_name_zh": r.get("subsector_name_zh") or "-",
                            "market_cap_usd_bil": mcap,
                            "price_52w_position_pct": round(pos_52w, 2),
                            "effective_operating_margin_pct": round(eff_om, 2),
                            "through_the_cycle_om_pct": round(ttc_om, 2),
                            "om_spread_pp": round(eff_om - ttc_om, 2),
                            "trailing_pe": _safe_float(r.get("trailing_pe")),
                            "forward_pe": _safe_float(r.get("forward_pe")),
                            "cyclical_peak_trap": is_trap,
                            "geopolitical_status": geo or "CLEAN",
                            "cycle_phase": c_phase,
                        }
                    )

        standalone_traps.sort(key=_mcap_desc_sort_key)
        peak_rollover_alerts.sort(key=_mcap_desc_sort_key)
        peak_rollover_alerts = peak_rollover_alerts[:5]
        trough_destocking_candidates.sort(key=_mcap_desc_sort_key)
        trough_destocking_candidates = trough_destocking_candidates[:5]
        standalone_with_52w.sort(key=lambda x: (-x["price_52w_position_pct"], str(x["node_id"])))
        cycle_scatter_points.sort(key=_mcap_desc_sort_key)

        return {
            "available": True,
            "source_mode": "sqlite_readonly_fallback",
            "source_label": "Atlas SQLite 唯讀快照 (FastAPI 離線降級模式)",
            "as_of_date": as_of_date,
            "universe_stats": {
                "total_nodes": total_nodes,
                "total_edges": total_edges,
                "pure_play_count": pure_play_count,
                "cyclical_trap_standalone_count": len(standalone_traps),
                "cyclical_trap_parent_count": parent_traps_count,
                "export_controlled_nodes_count": export_controlled_count,
                "entity_list_nodes_count": entity_list_count,
                "restrictions_count": len(rest_rows),
                "cycle_phase_counts": cycle_phase_counts,
            },
            "top_bottlenecks": top_bottlenecks,
            "cyclical_peak_traps": standalone_traps,
            "peak_rollover_alerts": peak_rollover_alerts,
            "trough_destocking_candidates": trough_destocking_candidates,
            "cycle_scatter_points": cycle_scatter_points,
            "valuation_extremes": {
                "high_52w": standalone_with_52w[:3],
                "low_52w": list(reversed(standalone_with_52w[-3:])) if len(standalone_with_52w) >= 3 else [],
            },
            "restrictions_summary": _summarize_restrictions_rows(rest_rows),
            "caveat": (
                f"Atlas FastAPI ({DEFAULT_ATLAS_API_URL}) 目前未啟動，改以 SQLite `mode=ro` 唯讀快照"
                f"（財報/估值基準時間：{as_of_date}）；不含即時共單調 Ghosh 外溢 VAaR 模擬，"
                "瓶頸排行改以實體單一獨家供應邊數 (`is_single_source`) 作為結構代理。"
            ),
        }
    except Exception as exc:
        logger.warning("Atlas SQLite read-only fallback failed: %s", exc)
        return None
    finally:
        conn.close()


def fetch_supply_chain_briefing(
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    db_path: str = DEFAULT_ATLAS_DB_PATH,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    allow_sqlite_fallback: bool = True,
    top_n_bottlenecks: int = 5,
) -> Dict[str, Any]:
    """
    核心唯讀研究簡報抓取入口：
    1. 優先呼叫 Atlas HTTP REST API (timeout=2.5s)
    2. 離線時（若 allow_sqlite_fallback=True）以 SQLite `mode=ro` 讀取 atlas.db 落地欄位
    3. 皆不可用時優雅回傳 available=False，絕不拋出例外
    """
    live = _build_briefing_from_http(api_base_url, timeout, top_n_bottlenecks)
    if live is not None:
        return live

    if allow_sqlite_fallback:
        fallback = _build_briefing_from_sqlite_readonly(db_path, top_n_bottlenecks)
        if fallback is not None:
            return fallback

    return {
        "available": False,
        "source_mode": "offline",
        "source_label": "Atlas 離線 (API 未啟動且無本機唯讀資料庫)",
        "as_of_date": None,
        "universe_stats": {},
        "top_bottlenecks": [],
        "cyclical_peak_traps": [],
        "peak_rollover_alerts": [],
        "trough_destocking_candidates": [],
        "cycle_scatter_points": [],
        "valuation_extremes": {"high_52w": [], "low_52w": []},
        "restrictions_summary": {"total_count": 0, "by_corridor": {}, "top_restricted_nodes": []},
        "caveat": "Tech_Supply_Chain_Atlas 目前離線，本次研報略過供應鏈實證章節。",
    }


def _direct_dependency_snapshot_from_sqlite(
    db_path: str,
    mapped_holdings: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Atlas HTTP 離線時之唯讀直連依賴診斷（不重寫多階 Ghosh 模擬）：
    計算已覆蓋持股之精確 HHI、帳面國別權重、共享 1-hop 單一獨家上游供應商，以及景氣高點陷阱持股標記。
    """
    conn = _open_atlas_sqlite_readonly(db_path)
    if conn is None or not mapped_holdings:
        return None
    try:
        cur = conn.cursor()
        holding_ids = [h["node_id"] for h in mapped_holdings]
        holding_set = set(holding_ids)
        weight_map = {h["node_id"]: float(h["weight_pct"]) for h in mapped_holdings}

        # 1. 精確 HHI 與帳面國別
        hhi = round(sum(w * w for w in weight_map.values()), 2)
        surface_country_acc: Dict[str, Tuple[float, int]] = {}
        for h in mapped_holdings:
            c = str(h.get("headquarters_country") or "UNKNOWN")
            prev_w, prev_n = surface_country_acc.get(c, (0.0, 0))
            surface_country_acc[c] = (prev_w + float(h["weight_pct"]), prev_n + 1)

        surface_countries = [
            {"country": c, "weight_pct": round(w, 2), "holding_count": n}
            for c, (w, n) in sorted(surface_country_acc.items(), key=lambda kv: (-kv[1][0], kv[0]))
        ]

        # 2. 查詢 1-hop 直接上游單一獨家供應商 (排除直接持股本身)
        placeholders = ",".join("?" for _ in holding_ids)
        rows = cur.execute(
            f"""
            SELECT
                e.source_node_id,
                src.name_zh AS source_name_zh,
                sc.ticker AS source_ticker,
                sc.headquarters_country AS source_country,
                e.target_node_id,
                e.dependency_weight,
                e.is_single_source
            FROM edges e
            JOIN nodes src ON e.source_node_id = src.node_id
            LEFT JOIN companies sc ON src.company_id = sc.company_id
            WHERE e.target_node_id IN ({placeholders})
              AND e.is_single_source = 1
            """,
            tuple(holding_ids),
        ).fetchall()

        direct_upstream_map: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            src_id = str(r["source_node_id"])
            tgt_id = str(r["target_node_id"])
            if src_id in holding_set:
                continue
            if src_id not in direct_upstream_map:
                direct_upstream_map[src_id] = {
                    "node_id": src_id,
                    "name_zh": r["source_name_zh"] or src_id,
                    "ticker": r["source_ticker"] or "-",
                    "headquarters_country": r["source_country"] or "UNKNOWN",
                    "affected_holdings": set(),
                    "exposed_weight_pct": 0.0,
                    "is_single_source_chokepoint": True,
                }
            if tgt_id not in direct_upstream_map[src_id]["affected_holdings"]:
                direct_upstream_map[src_id]["affected_holdings"].add(tgt_id)
                direct_upstream_map[src_id]["exposed_weight_pct"] += weight_map.get(tgt_id, 0.0)

        direct_single_source_upstreams = sorted(
            [
                {
                    "node_id": v["node_id"],
                    "name_zh": v["name_zh"],
                    "ticker": v["ticker"],
                    "headquarters_country": v["headquarters_country"],
                    "affected_holdings_count": len(v["affected_holdings"]),
                    "exposed_weight_pct": round(v["exposed_weight_pct"], 2),
                    "is_single_source_chokepoint": True,
                }
                for v in direct_upstream_map.values()
            ],
            key=lambda x: (-x["exposed_weight_pct"], -x["affected_holdings_count"], x["node_id"]),
        )[:5]

        # 3. 直接持股之景氣高點與出口管制檢查
        h_rows = cur.execute(
            f"""
            SELECT n.node_id, n.name_zh, c.ticker, c.valuation_scope,
                   c.cyclical_peak_trap, c.geopolitical_status
            FROM nodes n
            JOIN companies c ON n.company_id = c.company_id
            WHERE n.node_id IN ({placeholders})
            """,
            tuple(holding_ids),
        ).fetchall()
        holding_flags = [
            {
                "node_id": r["node_id"],
                "name_zh": r["name_zh"],
                "ticker": r["ticker"] or "-",
                "valuation_scope": r["valuation_scope"],
                "cyclical_peak_trap": bool(r["cyclical_peak_trap"]),
                "geopolitical_status": str(r["geopolitical_status"] or "CLEAN").upper(),
            }
            for r in h_rows
            if bool(r["cyclical_peak_trap"])
            or str(r["geopolitical_status"] or "CLEAN").upper() in _ADVERSE_GEOPOLITICAL_STATUSES
        ]

        return {
            "portfolio_hhi": hhi,
            "portfolio_hhi_tier": _classify_hhi_tier(hhi),
            "surface_country_exposure": surface_countries,
            "lookthrough_country_exposure": [],
            "hidden_chokepoints": direct_single_source_upstreams,
            "holding_risk_flags": holding_flags,
        }
    except Exception as exc:
        logger.debug("Direct dependency SQLite snapshot failed: %s", exc)
        return None
    finally:
        conn.close()


def run_supply_chain_xray(
    holdings: Optional[Sequence[Dict[str, Any]]] = None,
    preset_id: Optional[str] = None,
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    db_path: str = DEFAULT_ATLAS_DB_PATH,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    allow_sqlite_fallback: bool = True,
) -> Dict[str, Any]:
    """
    對指定持股清單或 Atlas 預設組合執行唯讀供應鏈物理斷鏈 X-Ray（附嚴格覆蓋率揭露）：
    - 優先透過 HTTP 取得完整節點目錄並呼叫 POST /api/v1/portfolio/xray（多階共單調 Ghosh 穿透）
    - 若 Atlas FastAPI 離線，改以 SQLite `mode=ro` 提供 1-hop 直接單一獨家供應商與 HHI 結構診斷
    - 若覆蓋率為 0%（例如純總經期貨/債券帳戶），嚴格揭露 0% 覆蓋，絕不硬塞或捏造結果
    """
    preset_label = None
    raw_holdings: List[Dict[str, Any]] = []
    if preset_id:
        matched_preset = next(
            (p for p in BUILTIN_PORTFOLIO_PRESETS if p["preset_id"] == preset_id), None
        )
        if matched_preset:
            preset_label = matched_preset["title_zh"]
            raw_holdings = [
                {"node_id": h["node_id"], "symbol": h["symbol"], "weight_pct": h["weight_pct"], "sec_type": "STK"}
                for h in matched_preset["holdings"]
            ]
    elif holdings:
        raw_holdings = list(holdings)

    # 先取得節點目錄（HTTP 優先，離線 fallback SQLite）
    catalog = _load_node_catalog_from_http(api_base_url, timeout=timeout)
    http_catalog_ok = bool(catalog)
    if not catalog and allow_sqlite_fallback:
        catalog = _load_node_catalog_from_sqlite(db_path)

    if not catalog:
        return {
            "available": False,
            "executed": False,
            "source_mode": "offline",
            "preset_label": preset_label,
            "coverage": {},
            "xray_data": None,
            "caveat": "Atlas 節點目錄無法讀取，本次略過物理斷鏈 X-Ray。",
        }

    coverage = map_holdings_to_atlas_nodes(raw_holdings, catalog)
    mapped_holdings = coverage["mapped_holdings"]

    if not mapped_holdings:
        return {
            "available": True,
            "executed": False,
            "source_mode": "http_live" if http_catalog_ok else "sqlite_readonly_fallback",
            "preset_label": preset_label,
            "coverage": coverage,
            "xray_data": None,
            "caveat": (
                f"供應鏈覆蓋率為 0.0%（未覆蓋非供應鏈/未收錄資產 {coverage['uncovered_pct']:.2f}%），"
                "嚴格遵守口徑規範，不對非半導體總經期貨/債券執行物理斷鏈 X-Ray。"
            ),
        }

    # 1. 優先呼叫 Atlas Live POST /api/v1/portfolio/xray
    if http_catalog_ok:
        req_payload = {
            "holdings": [
                {"node_id": h["node_id"], "weight_pct": h["weight_pct"]}
                for h in mapped_holdings
            ],
            "shock_magnitude_pct": 50.0,
            "duration_days": 90,
            "max_depth": 5,
            "margin_basis": "ttm",
        }
        xray_resp = _http_json_request(
            api_base_url,
            "/api/v1/portfolio/xray",
            method="POST",
            payload=req_payload,
            timeout=timeout,
        )
        if xray_resp and xray_resp.get("status") == "success" and xray_resp.get("data"):
            data = xray_resp["data"]
            http_holding_flags = []
            for h in mapped_holdings:
                meta = catalog.get(h["node_id"], {})
                is_trap = bool(meta.get("cyclical_peak_trap"))
                geo = str(meta.get("geopolitical_status") or "CLEAN").upper()
                if is_trap or geo in _ADVERSE_GEOPOLITICAL_STATUSES:
                    http_holding_flags.append(
                        {
                            "node_id": h["node_id"],
                            "name_zh": h["name_zh"],
                            "ticker": h["ticker"],
                            "valuation_scope": meta.get("valuation_scope"),
                            "cyclical_peak_trap": is_trap,
                            "geopolitical_status": geo,
                        }
                    )
            return {
                "available": True,
                "executed": True,
                "source_mode": "http_live",
                "preset_label": preset_label,
                "coverage": coverage,
                "xray_data": {
                    "portfolio_hhi": data.get("portfolio_hhi"),
                    "portfolio_hhi_tier": data.get("portfolio_hhi_tier"),
                    "surface_country_exposure": data.get("surface_country_exposure") or [],
                    "lookthrough_country_exposure": (
                        data.get("lookthrough_country_exposure") or []
                    )[:6],
                    "hidden_chokepoints": (data.get("hidden_chokepoints") or [])[:5],
                    "holding_risk_flags": http_holding_flags,
                },
                "caveat": (
                    f"已覆蓋供應鏈部位 {coverage['covered_pct']:.2f}% / 未覆蓋資產 {coverage['uncovered_pct']:.2f}%；"
                    "透過 Atlas Live API 共單調 Ghosh 引擎完成多階穿透（50% 衝擊 / 90 天 / TTM）。"
                ),
            }

    # 2. HTTP 離線時，改以 SQLite 唯讀 1-hop 直接單一獨家依賴結構診斷
    if allow_sqlite_fallback:
        fallback_data = _direct_dependency_snapshot_from_sqlite(db_path, mapped_holdings)
        if fallback_data is not None:
            return {
                "available": True,
                "executed": True,
                "source_mode": "sqlite_readonly_fallback",
                "preset_label": preset_label,
                "coverage": coverage,
                "xray_data": fallback_data,
                "caveat": (
                    f"已覆蓋供應鏈部位 {coverage['covered_pct']:.2f}% / 未覆蓋資產 {coverage['uncovered_pct']:.2f}%；"
                    "Atlas FastAPI 離線，本次僅呈現 SQLite `mode=ro` 1-hop 單一獨家直接上游與持股風險標記，"
                    "不含多階 Ghosh 國別穿透估算。"
                ),
            }

    return {
        "available": False,
        "executed": False,
        "source_mode": "offline",
        "preset_label": preset_label,
        "coverage": coverage,
        "xray_data": None,
        "caveat": "Atlas API 離線且無法讀取唯讀資料庫，本次略過 X-Ray。",
    }


def resolve_tickers_via_atlas(
    symbols: Union[str, Sequence[str]],
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    db_path: str = DEFAULT_ATLAS_DB_PATH,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    allow_sqlite_fallback: bool = True,
) -> Dict[str, Any]:
    """
    權威跨市場代號／ADR／台股 4 碼／總經期貨排除解析器（嚴格唯讀）：
    1. 優先呼叫 Atlas HTTP `GET /api/v1/resolve-ticker?symbols=...` (timeout=2.5s)
    2. 離線時回退至本機 `map_holdings_to_atlas_nodes` + SQLite `mode=ro` 目錄
    3. 皆不可用時優雅回傳 available=False，絕不拋出例外
    """
    if isinstance(symbols, str):
        tokens = [tok.strip() for tok in re.split(r"[\s,;]+", symbols.strip()) if tok.strip()]
    else:
        tokens = [str(tok).strip() for tok in (symbols or []) if str(tok).strip()]

    if not tokens:
        return {
            "available": True,
            "source_mode": "empty",
            "items": [],
            "mapped_by_symbol": {},
            "summary": {
                "total_requested": 0,
                "mapped_count": 0,
                "excluded_macro_count": 0,
                "unmatched_count": 0,
                "eligible_equity_count": 0,
                "coverage_pct": 0.0,
            },
            "caveat": "未提供任何待解析股票代號。",
        }

    # 1. 優先呼叫 Atlas Live /api/v1/resolve-ticker (上限 250 筆、查詢字串 <= 2000 字元)
    joined_syms = ",".join(tokens)
    if len(tokens) <= 250 and len(joined_syms) <= 2000:
        encoded_q = url_parse.quote(joined_syms, safe=",")
        resp = _http_json_request(
            api_base_url,
            f"/api/v1/resolve-ticker?symbols={encoded_q}",
            timeout=timeout,
        )
        if (
            isinstance(resp, dict)
            and resp.get("status") == "success"
            and isinstance(resp.get("data"), dict)
        ):
            data = resp["data"]
            items = list(data.get("items") or [])
            summary = dict(data.get("summary") or {})
            mapped_by_symbol: Dict[str, str] = {}
            for it in items:
                if it.get("resolution_status") == "MAPPED" and it.get("node_id"):
                    key = str(it.get("normalized_symbol") or it.get("input_symbol") or "").upper()
                    if key:
                        mapped_by_symbol[key] = str(it["node_id"])
            return {
                "available": True,
                "source_mode": "http_live",
                "items": items,
                "mapped_by_symbol": mapped_by_symbol,
                "summary": summary,
                "caveat": "使用 Atlas Live API /api/v1/resolve-ticker 權威單一真相代號解析。",
            }

    # 2. HTTP 離線降級：使用既有本地 map_holdings_to_atlas_nodes + SQLite mode=ro 目錄
    if allow_sqlite_fallback:
        catalog = _load_node_catalog_from_sqlite(db_path)
        if catalog:
            items = []
            mapped_by_symbol = {}
            mapped_count = 0
            excluded_macro_count = 0
            unmatched_count = 0

            for raw_sym in tokens:
                norm = raw_sym.upper()
                sec_type = "FUT" if norm.startswith("/") else "STK"
                local_res = map_holdings_to_atlas_nodes(
                    [{"symbol": raw_sym, "weight": 1.0, "sec_type": sec_type}],
                    catalog,
                )
                if local_res["mapped_holdings"]:
                    mh = local_res["mapped_holdings"][0]
                    nid = str(mh["node_id"])
                    meta = catalog.get(nid, {})
                    mapped_count += 1
                    mapped_by_symbol[norm] = nid
                    note = "; ".join(local_res["mapping_notes"]) or f"Local SQLite catalog match ({nid})"
                    items.append(
                        {
                            "input_symbol": raw_sym,
                            "normalized_symbol": norm,
                            "resolution_status": "MAPPED",
                            "node_id": nid,
                            "name_zh": mh.get("name_zh"),
                            "name_en": meta.get("name_en"),
                            "canonical_ticker": meta.get("ticker"),
                            "layer_id": meta.get("layer_id"),
                            "headquarters_country": meta.get("headquarters_country"),
                            "entity_scope": meta.get("entity_scope") or "CONSOLIDATED",
                            "valuation_scope": meta.get("valuation_scope") or "PRIVATE_NO_QUOTE",
                            "cyclical_peak_trap": bool(meta.get("cyclical_peak_trap")),
                            "mapping_note": note,
                        }
                    )
                elif local_res["excluded_non_supply_chain"]:
                    excluded_macro_count += 1
                    items.append(
                        {
                            "input_symbol": raw_sym,
                            "normalized_symbol": norm,
                            "resolution_status": "EXCLUDED_MACRO",
                            "node_id": None,
                            "name_zh": None,
                            "name_en": None,
                            "canonical_ticker": None,
                            "layer_id": None,
                            "headquarters_country": None,
                            "entity_scope": None,
                            "valuation_scope": None,
                            "cyclical_peak_trap": None,
                            "mapping_note": local_res["excluded_non_supply_chain"][0]["reason"],
                        }
                    )
                else:
                    unmatched_count += 1
                    um_reason = (
                        local_res["unmatched_equities"][0]["reason"]
                        if local_res["unmatched_equities"]
                        else f"未收錄於 Atlas {len(catalog)} 家實體供應鏈節點"
                    )
                    items.append(
                        {
                            "input_symbol": raw_sym,
                            "normalized_symbol": norm,
                            "resolution_status": "UNMATCHED",
                            "node_id": None,
                            "name_zh": None,
                            "name_en": None,
                            "canonical_ticker": None,
                            "layer_id": None,
                            "headquarters_country": None,
                            "entity_scope": None,
                            "valuation_scope": None,
                            "cyclical_peak_trap": None,
                            "mapping_note": um_reason,
                        }
                    )

            total_req = len(tokens)
            eligible_cnt = total_req - excluded_macro_count
            cov_pct = round((mapped_count / eligible_cnt) * 100.0, 2) if eligible_cnt > 0 else 0.0
            return {
                "available": True,
                "source_mode": "sqlite_readonly_fallback",
                "items": items,
                "mapped_by_symbol": mapped_by_symbol,
                "summary": {
                    "total_requested": total_req,
                    "mapped_count": mapped_count,
                    "excluded_macro_count": excluded_macro_count,
                    "unmatched_count": unmatched_count,
                    "eligible_equity_count": eligible_cnt,
                    "coverage_pct": cov_pct,
                },
                "caveat": (
                    f"Atlas FastAPI ({api_base_url}) 離線，改以本機 SQLite `mode=ro` 與 ADR 別名表完成唯讀解析。"
                ),
            }

    return {
        "available": False,
        "source_mode": "offline",
        "items": [],
        "mapped_by_symbol": {},
        "summary": {
            "total_requested": len(tokens),
            "mapped_count": 0,
            "excluded_macro_count": 0,
            "unmatched_count": len(tokens),
            "eligible_equity_count": len(tokens),
            "coverage_pct": 0.0,
        },
        "caveat": "Atlas API 離線且無法讀取本機唯讀資料庫，無法解析股票代號。",
    }


def run_price_shock_readonly(
    scenario: Union[str, Dict[str, Any]] = "jpy_carry_unwind_15pct",
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    top_n: int = 12,
) -> Dict[str, Any]:
    """
    嚴格唯讀宏觀價格／關稅／匯率成本傳導與 Implied P/E 重估對照（呼叫 POST /api/v1/simulate/price-shock）：
    - 支援內建情境鍵值：`"jpy_carry_unwind_15pct"`、`"us_tariff_tw_semi_25pct"`，或自訂 payload dict
    - 逾時 2.5s 自動降級，絕不拋出例外、絕不阻斷 Streamlit 或影響交易系統
    """
    scenario_key: str
    scenario_title: str
    req_payload: Dict[str, Any]

    if isinstance(scenario, str):
        preset = BUILTIN_PRICE_SHOCK_SCENARIOS.get(scenario)
        if preset is None:
            return {
                "available": False,
                "source_mode": "offline",
                "scenario_key": scenario,
                "scenario_title": scenario,
                "parameters": {},
                "summary": {},
                "top_affected": [],
                "caveat": f"未支援之內建宏觀壓力情境鍵值: {scenario}",
            }
        scenario_key = scenario
        scenario_title = str(preset["title_zh"])
        req_payload = json.loads(json.dumps(preset["payload"]))
    elif isinstance(scenario, dict):
        scenario_key = str(scenario.get("scenario_label") or scenario.get("shock_mode") or "custom")
        scenario_title = str(scenario.get("scenario_label") or "自訂宏觀價格／關稅／匯率壓力情境")
        try:
            req_payload = json.loads(json.dumps(scenario))
        except (TypeError, ValueError) as exc:
            logger.warning("Atlas price-shock custom payload not JSON-serializable: %s", exc)
            return {
                "available": False,
                "source_mode": "offline",
                "scenario_key": scenario_key,
                "scenario_title": scenario_title,
                "parameters": {},
                "summary": {},
                "top_affected": [],
                "caveat": f"自訂宏觀壓力情境參數無法序列化為 JSON：{exc}",
            }
    else:
        return {
            "available": False,
            "source_mode": "offline",
            "scenario_key": "invalid",
            "scenario_title": "無效情境參數",
            "parameters": {},
            "summary": {},
            "top_affected": [],
            "caveat": "scenario 參數必須為內建情境字串鍵值或請求字典。",
        }

    # 100% ZERO-WRITE 保護：與 compound-shock 一致，強制鎖死 log_to_db=False
    req_payload["log_to_db"] = False
    if not str(req_payload.get("scenario_label") or "").strip():
        req_payload["scenario_label"] = scenario_title

    resp = _http_json_request(
        api_base_url,
        "/api/v1/simulate/price-shock",
        method="POST",
        payload=req_payload,
        timeout=timeout,
    )
    if (
        isinstance(resp, dict)
        and resp.get("status") == "success"
        and isinstance(resp.get("data"), dict)
    ):
        try:
            data = resp["data"]
            raw_sum_obj = data.get("summary")
            if not isinstance(raw_sum_obj, dict):
                raise ValueError("price-shock response data.summary is not a dict")
            raw_nodes_obj = data.get("affected_nodes")
            if raw_nodes_obj is not None and not isinstance(raw_nodes_obj, list):
                raise ValueError("price-shock response data.affected_nodes is not a list")
            summary = dict(raw_sum_obj)
            raw_nodes = raw_nodes_obj or []
            top_affected: List[Dict[str, Any]] = []
            max_top = max(_safe_int(top_n, 12), 1)
            for node in raw_nodes:
                if not isinstance(node, dict):
                    continue
                escope = str(node.get("entity_scope") or "CONSOLIDATED").upper()
                if escope == "INTERNAL_DIVISION":
                    continue
                pt_val = (
                    node.get("pass_through_rate_pct")
                    if node.get("pass_through_rate_pct") is not None
                    else node.get("pass_through_rate")
                )
                pt_float = _safe_float(pt_val)
                rerating = node.get("valuation_rerating")
                top_affected.append(
                    {
                        "node_id": node.get("node_id"),
                        "name_zh": node.get("name_zh") or node.get("node_id"),
                        "ticker": node.get("ticker") or "-",
                        "layer_id": node.get("layer_id"),
                        "headquarters_country": node.get("headquarters_country"),
                        "entity_scope": escope,
                        "gm_delta_bps": _safe_float(node.get("gm_delta_bps")),
                        "om_delta_bps": _safe_float(node.get("om_delta_bps")),
                        "ebit_impact_bil": _safe_float(node.get("ebit_impact_bil")),
                        "pass_through_rate": pt_float,
                        "pass_through_rate_pct": pt_float,
                        "deep_loss_ratio_dilution": bool(node.get("deep_loss_ratio_dilution")),
                        "valuation_rerating": dict(rerating) if isinstance(rerating, dict) else {},
                    }
                )
                if len(top_affected) >= max_top:
                    break

            params_out = (
                data.get("parameters")
                if isinstance(data.get("parameters"), dict)
                else req_payload
            )
            return {
                "available": True,
                "source_mode": "http_live",
                "scenario_key": scenario_key,
                "scenario_title": scenario_title,
                "parameters": params_out,
                "summary": summary,
                "top_affected": top_affected,
                "caveat": (
                    summary.get("methodology_note")
                    or "嚴格唯讀參考：Atlas Leontief 成本傳導與衝擊後隱含 P/E 重評模擬（一階靜態產量口徑）。"
                ),
            }
        except Exception as exc:
            logger.warning("Atlas price-shock HTTP payload malformed, degrading offline: %s", exc)

    return {
        "available": False,
        "source_mode": "offline",
        "scenario_key": scenario_key,
        "scenario_title": scenario_title,
        "parameters": req_payload,
        "summary": {},
        "top_affected": [],
        "caveat": (
            f"Atlas FastAPI ({api_base_url}) 目前離線或逾時 ({timeout:.1f}s)，"
            "暫無法取得即時 Leontief 價格／關稅／匯率壓力對照（可執行 Tech_Supply_Chain_Atlas\\run_atlas_server.bat 啟動）。"
        ),
    }


def _parse_iso_date_safe(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw)[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _classify_capex_regime_code(growth_pct: Optional[float]) -> str:
    val = _safe_float(growth_pct)
    if val is None:
        return "INSUFFICIENT_CAPEX_DATA"
    if val >= 25.0:
        return "SURGING_EXPANSION"
    if val >= 5.0:
        return "STEADY_GROWTH"
    if val > -5.0:
        return "PLATEAUING"
    return "CONTRACTING"


def _compute_strict_4q_ttm_capex(q_rows_desc: Sequence[Dict[str, Any]]) -> Optional[float]:
    """
    嚴格計算以最新季 (index 0) 為錨點之連續 4 季（首尾 240~335 天、相鄰 55~125 天）GAAP TTM CapEx ($B)，
    絕不向後滑動至過期視窗，確保與 Atlas 1:1 跨期口徑一致。
    """
    if not isinstance(q_rows_desc, (list, tuple)) or len(q_rows_desc) < 4:
        return None

    window: List[Tuple[datetime, float]] = []
    for qr in q_rows_desc[:4]:
        if not isinstance(qr, dict):
            return None
        cap_f = _safe_float(qr.get("capex_usd_bil"))
        if cap_f is None or cap_f < 0.0:
            return None
        dt = _parse_iso_date_safe(qr.get("period_end"))
        if dt is None:
            return None
        window.append((dt, cap_f))

    span_days = (window[0][0] - window[3][0]).days
    if not (240 <= span_days <= 335):
        return None
    if not all(55 <= (window[i][0] - window[i + 1][0]).days <= 125 for i in range(3)):
        return None
    return round(sum(w[1] for w in window), 4)


def _find_matched_yoy_capex_pair(
    latest_q: Optional[Dict[str, Any]],
    q_rows_desc: Sequence[Dict[str, Any]],
) -> Tuple[Optional[float], Optional[float]]:
    """尋找與最新季嚴格對齊去年同期 (335~395 天且同幣別) 之 (當季 CapEx $B, 去年同期 CapEx $B)。"""
    if not latest_q:
        return None, None
    curr_f = _safe_float(latest_q.get("capex_usd_bil"))
    yoy_f = _safe_float(latest_q.get("capex_yoy_pct"))
    if curr_f is None or curr_f < 0.0 or yoy_f is None:
        return None, None

    dt_latest = _parse_iso_date_safe(latest_q.get("period_end"))
    ccy_latest = latest_q.get("currency")
    if dt_latest is None:
        return None, None

    for qr in q_rows_desc:
        if qr.get("period_end") == latest_q.get("period_end"):
            continue
        dt_k = _parse_iso_date_safe(qr.get("period_end"))
        if dt_k is None:
            continue
        gap = (dt_latest - dt_k).days
        if 335 <= gap <= 395:
            if ccy_latest and qr.get("currency") and qr.get("currency") != ccy_latest:
                return None, None
            prior_f = _safe_float(qr.get("capex_usd_bil"))
            if prior_f is not None and prior_f > 0.0:
                return curr_f, prior_f
            return None, None
        if gap > 395:
            break
    return None, None


def _normalize_capex_cohort_summary(raw: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    regime = str(raw.get("cohort_pulse_regime") or "INSUFFICIENT_CAPEX_DATA")
    members_norm: List[Dict[str, Any]] = []
    raw_members = raw.get("members")
    if isinstance(raw_members, list):
        for m in raw_members:
            if not isinstance(m, dict):
                continue
            m_reg = str(m.get("capex_pulse_regime") or "INSUFFICIENT_CAPEX_DATA")
            members_norm.append(
                {
                    "node_id": str(m.get("node_id") or ""),
                    "name_zh": m.get("name_zh") or m.get("node_id") or "",
                    "ticker": m.get("ticker") or "-",
                    "latest_quarter_label": m.get("latest_quarter_label"),
                    "capex_latest_usd_bil": _safe_float(m.get("capex_latest_usd_bil")),
                    "ttm_capex_usd_bil": _safe_float(m.get("ttm_capex_usd_bil")),
                    "capex_yoy_pct": _safe_float(m.get("capex_yoy_pct")),
                    "capex_intensity_pct": _safe_float(m.get("capex_intensity_pct")),
                    "capex_pulse_regime": m_reg,
                    "capex_pulse_regime_zh": CAPEX_PULSE_REGIME_ZH.get(m_reg, m_reg),
                }
            )
    parsed_mc = _safe_opt_int(raw.get("member_count"))
    eff_member_count = parsed_mc if (parsed_mc is not None and parsed_mc > 0) else len(members_norm)
    return {
        "cohort_id": str(raw.get("cohort_id") or ""),
        "title_zh": str(raw.get("title_zh") or raw.get("cohort_id") or ""),
        "member_count": eff_member_count,
        "dedup_note": str(raw.get("dedup_note") or ""),
        "latest_quarter_label": raw.get("latest_quarter_label"),
        "latest_quarter_total_capex_usd_bil": _safe_float(
            raw.get("latest_quarter_total_capex_usd_bil")
        ),
        "latest_quarter_covered_count": _safe_int(raw.get("latest_quarter_covered_count"), 0),
        "ttm_total_capex_usd_bil": _safe_float(raw.get("ttm_total_capex_usd_bil")),
        "ttm_covered_count": _safe_int(raw.get("ttm_covered_count"), 0),
        "weighted_yoy_pct": _safe_float(raw.get("weighted_yoy_pct")),
        "yoy_covered_count": _safe_int(raw.get("yoy_covered_count"), 0),
        "weighted_capex_intensity_pct": _safe_float(raw.get("weighted_capex_intensity_pct")),
        "cohort_pulse_regime": regime,
        "cohort_pulse_regime_zh": CAPEX_PULSE_REGIME_ZH.get(regime, regime),
        "members": members_norm,
    }


def _build_capex_pulse_from_sqlite_readonly(db_path: str) -> Optional[Dict[str, Any]]:
    """
    Atlas HTTP 離線時以 SQLite 嚴格唯讀模式 (`mode=ro`) 計算季度 GAAP CapEx 脈衝摘要：
    - 先檢查 `PRAGMA table_info(companies)` 與 `company_quarterly_history` 存在性，舊版 Schema 優雅回傳 None。
    - 嚴格依唯一 ticker 去重（`005930.KS` 固定以 `COMP_SAMSUNG_FOUNDRY` 計入一次，與 Atlas 1:1 對齊）。
    """
    conn = _open_atlas_sqlite_readonly(db_path)
    if conn is None:
        return None
    try:
        cur = conn.cursor()
        comp_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(companies)").fetchall()}
        if not set(_CAPEX_REQUIRED_COMPANY_COLS).issubset(comp_cols):
            return None

        has_q_table = (
            cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_quarterly_history'"
            ).fetchone()
            is not None
        )
        if not has_q_table:
            return None

        q_cols = {
            str(r[1]) for r in cur.execute("PRAGMA table_info(company_quarterly_history)").fetchall()
        }
        if not set(_CAPEX_REQUIRED_QUARTERLY_COLS).issubset(q_cols):
            return None

        candidate_ids = sorted(
            {nid for spec in _CAPEX_COHORT_SPECS for nid in spec["candidate_node_ids"]}
        )
        placeholders = ",".join("?" for _ in candidate_ids)
        comp_rows = [
            dict(r)
            for r in cur.execute(
                f"""
                SELECT
                    n.node_id, n.name_zh, n.layer_id,
                    c.ticker, c.headquarters_country, c.entity_scope, c.valuation_scope,
                    c.latest_quarter_end, c.capex_latest_usd_bil,
                    c.capex_yoy_pct, c.capex_pulse_regime, c.fetched_at
                FROM nodes n
                JOIN companies c ON n.company_id = c.company_id
                WHERE n.node_id IN ({placeholders})
                """,
                tuple(candidate_ids),
            ).fetchall()
        ]
        if not comp_rows:
            return None

        nodes_by_id: Dict[str, Dict[str, Any]] = {str(r["node_id"]): r for r in comp_rows}
        q_rows = [
            dict(r)
            for r in cur.execute(
                f"""
                SELECT
                    node_id, period_end, fiscal_quarter_label, currency,
                    revenue_usd_bil, capex_usd_bil, capex_intensity_pct, capex_yoy_pct
                FROM company_quarterly_history
                WHERE node_id IN ({placeholders})
                ORDER BY node_id ASC, period_end ASC
                """,
                tuple(candidate_ids),
            ).fetchall()
        ]
        q_hist_by_node: Dict[str, List[Dict[str, Any]]] = {}
        for qr in q_rows:
            q_hist_by_node.setdefault(str(qr["node_id"]), []).append(qr)

        latest_row = cur.execute(
            "SELECT MAX(fetched_at) FROM companies WHERE fetched_at IS NOT NULL"
        ).fetchone()
        fetched_latest = str(latest_row[0]) if (latest_row and latest_row[0]) else None
        as_of_date = fetched_latest[:10] if fetched_latest else "N/A"

        cohorts_by_id: Dict[str, Dict[str, Any]] = {}
        any_covered = False

        for spec in _CAPEX_COHORT_SPECS:
            seen_tickers: Set[str] = set()
            members: List[Dict[str, Any]] = []
            latest_capex_sum = 0.0
            latest_covered_count = 0
            ttm_capex_sum = 0.0
            ttm_covered_count = 0
            yoy_curr_sum = 0.0
            yoy_prior_sum = 0.0
            yoy_covered_count = 0
            int_capex_sum = 0.0
            int_rev_sum = 0.0
            latest_labels: List[str] = []

            for cand_nid in spec["candidate_node_ids"]:
                row = nodes_by_id.get(cand_nid)
                if not row:
                    continue
                raw_tk = str(row.get("ticker") or "").strip().upper()
                dedup_key = raw_tk if (raw_tk and raw_tk != "PRIVATE") else cand_nid
                if dedup_key in seen_tickers:
                    continue
                seen_tickers.add(dedup_key)

                q_asc = q_hist_by_node.get(cand_nid, [])
                q_desc = list(reversed(q_asc))
                latest_q: Optional[Dict[str, Any]] = None
                if q_desc:
                    target_pe = row.get("latest_quarter_end")
                    if target_pe:
                        latest_q = next(
                            (q for q in q_desc if q.get("period_end") == target_pe),
                            q_desc[0],
                        )
                    else:
                        latest_q = q_desc[0]

                ttm_b = _compute_strict_4q_ttm_capex(q_desc)
                cap_latest = _safe_float(row.get("capex_latest_usd_bil"))
                latest_q_label = latest_q.get("fiscal_quarter_label") if latest_q else None
                latest_capex_int = (
                    _safe_float(latest_q.get("capex_intensity_pct")) if latest_q else None
                )
                m_reg = str(row.get("capex_pulse_regime") or "INSUFFICIENT_CAPEX_DATA")

                members.append(
                    {
                        "node_id": cand_nid,
                        "name_zh": row.get("name_zh") or cand_nid,
                        "ticker": row.get("ticker") or "-",
                        "latest_quarter_label": latest_q_label,
                        "capex_latest_usd_bil": cap_latest,
                        "ttm_capex_usd_bil": ttm_b,
                        "capex_yoy_pct": _safe_float(row.get("capex_yoy_pct")),
                        "capex_intensity_pct": latest_capex_int,
                        "capex_pulse_regime": m_reg,
                    }
                )

                if cap_latest is not None:
                    latest_capex_sum += cap_latest
                    latest_covered_count += 1
                    any_covered = True
                    if latest_q_label:
                        latest_labels.append(str(latest_q_label))

                if ttm_b is not None:
                    ttm_capex_sum += ttm_b
                    ttm_covered_count += 1

                curr_yoy_b, prior_yoy_b = _find_matched_yoy_capex_pair(latest_q, q_desc)
                if curr_yoy_b is not None and prior_yoy_b is not None and prior_yoy_b > 0.0:
                    yoy_curr_sum += curr_yoy_b
                    yoy_prior_sum += prior_yoy_b
                    yoy_covered_count += 1

                if latest_q is not None:
                    l_cap = _safe_float(latest_q.get("capex_usd_bil"))
                    l_rev = _safe_float(latest_q.get("revenue_usd_bil"))
                    if l_cap is not None and l_rev is not None and l_rev > 0.0:
                        int_capex_sum += l_cap
                        int_rev_sum += l_rev

            members.sort(
                key=lambda m: (
                    1 if m["capex_latest_usd_bil"] is None else 0,
                    -(float(m["capex_latest_usd_bil"]) if m["capex_latest_usd_bil"] is not None else 0.0),
                    str(m["node_id"]),
                )
            )
            weighted_yoy_pct = (
                round(((yoy_curr_sum - yoy_prior_sum) / yoy_prior_sum) * 100.0, 2)
                if yoy_prior_sum > 0.0
                else None
            )
            weighted_intensity_pct = (
                round((int_capex_sum / int_rev_sum) * 100.0, 2) if int_rev_sum > 0.0 else None
            )
            cohort_regime = _classify_capex_regime_code(weighted_yoy_pct)
            cohorts_by_id[spec["cohort_id"]] = _normalize_capex_cohort_summary(
                {
                    "cohort_id": spec["cohort_id"],
                    "title_zh": spec["title_zh"],
                    "member_count": len(members),
                    "dedup_note": spec["dedup_note"],
                    "latest_quarter_label": max(latest_labels) if latest_labels else None,
                    "latest_quarter_total_capex_usd_bil": (
                        round(latest_capex_sum, 2) if latest_covered_count > 0 else None
                    ),
                    "latest_quarter_covered_count": latest_covered_count,
                    "ttm_total_capex_usd_bil": (
                        round(ttm_capex_sum, 2) if ttm_covered_count > 0 else None
                    ),
                    "ttm_covered_count": ttm_covered_count,
                    "weighted_yoy_pct": weighted_yoy_pct,
                    "yoy_covered_count": yoy_covered_count,
                    "weighted_capex_intensity_pct": weighted_intensity_pct,
                    "cohort_pulse_regime": cohort_regime,
                    "members": members,
                }
            )

        if not any_covered:
            return None

        return {
            "available": True,
            "source_mode": "sqlite_readonly_fallback",
            "source_label": "Atlas SQLite 唯讀快照 (CapEx 脈衝離線降級模式)",
            "as_of_date": as_of_date,
            "cohorts": cohorts_by_id,
            "hyperscalers_csp": cohorts_by_id.get("HYPERSCALERS_CSP"),
            "fab_memory_capex_anchors": cohorts_by_id.get("FAB_MEMORY_CAPEX_ANCHORS"),
            "caveat": (
                f"Atlas FastAPI 離線，改以 SQLite `mode=ro` 唯讀計算（基準日：{as_of_date}）；"
                "嚴格依唯一母公司代號去重（005930.KS 僅計 COMP_SAMSUNG_FOUNDRY 一次）與最新季錨定連續 4 季 TTM 口徑。"
            ),
        }
    except Exception as exc:
        logger.debug("Atlas CapEx pulse SQLite fallback failed: %s", exc)
        return None
    finally:
        conn.close()


def fetch_capex_pulse_readonly(
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    db_path: str = DEFAULT_ATLAS_DB_PATH,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    allow_sqlite_fallback: bool = True,
    prefer_http: bool = True,
) -> Dict[str, Any]:
    """
    Phase 9 唯讀季度 GAAP 資本支出脈衝抓取器：
    1. prefer_http=True 時優先呼叫 GET /api/v1/capex/pulse (timeout=2.5s)
    2. 離線、HTTP 回應格式異常或 prefer_http=False 時，以 SQLite `mode=ro` 讀取 companies & company_quarterly_history（含舊版 Schema 偵測與 005930.KS 去重）
    3. 絕不拋出例外、絕不阻斷 Streamlit 渲染
    """
    if prefer_http:
        resp = _http_json_request(api_base_url, "/api/v1/capex/pulse", timeout=timeout)
        if (
            isinstance(resp, dict)
            and resp.get("status") == "success"
            and isinstance(resp.get("data"), dict)
        ):
            try:
                raw_cohorts = resp["data"].get("cohorts")
                if not isinstance(raw_cohorts, list):
                    raise ValueError("capex/pulse response data.cohorts is not a list")
                raw_summary = resp.get("summary")
                if raw_summary is not None and not isinstance(raw_summary, dict):
                    raise ValueError("capex/pulse response summary is not a dict")
                summary = raw_summary if isinstance(raw_summary, dict) else {}

                cohorts_by_id: Dict[str, Dict[str, Any]] = {}
                for c in raw_cohorts:
                    if not isinstance(c, dict):
                        continue
                    cid = str(c.get("cohort_id") or "")
                    if cid in ("HYPERSCALERS_CSP", "FAB_MEMORY_CAPEX_ANCHORS"):
                        cohorts_by_id[cid] = _normalize_capex_cohort_summary(c)
                if cohorts_by_id:
                    as_of_date = summary.get("as_of_date") or "N/A"
                    return {
                        "available": True,
                        "source_mode": "http_live",
                        "source_label": "Atlas Live HTTP API (/api/v1/capex/pulse)",
                        "as_of_date": as_of_date,
                        "cohorts": cohorts_by_id,
                        "hyperscalers_csp": cohorts_by_id.get("HYPERSCALERS_CSP"),
                        "fab_memory_capex_anchors": cohorts_by_id.get("FAB_MEMORY_CAPEX_ANCHORS"),
                        "caveat": (
                            summary.get("methodology_note")
                            or "數據取自 Atlas Live API /api/v1/capex/pulse（唯一母公司去重，005930.KS 僅計一次）。"
                        ),
                    }
            except Exception as exc:
                logger.warning("Atlas CapEx pulse HTTP payload malformed, falling back to SQLite: %s", exc)

    if allow_sqlite_fallback:
        fb = _build_capex_pulse_from_sqlite_readonly(db_path)
        if fb is not None:
            return fb

    return {
        "available": False,
        "source_mode": "offline",
        "source_label": "Atlas CapEx 脈衝離線或資料庫尚無季度 CapEx 欄位",
        "as_of_date": None,
        "cohorts": {},
        "hyperscalers_csp": None,
        "fab_memory_capex_anchors": None,
        "caveat": "Atlas API 離線且本機資料庫無可用季度 CapEx 欄位，略過 AI 算力 CapEx 脈衝顯示。",
    }


def _to_optional_bool(val: Any) -> Optional[bool]:
    if val is None:
        return None
    return bool(val)


def _compute_min_qvalue(q_fwd: Any, q_rev: Any) -> Optional[float]:
    vals = [v for v in (_safe_float(q_fwd), _safe_float(q_rev)) if v is not None]
    return min(vals) if vals else None


def _compute_max_abs_zscore(z4: Any, z12: Any) -> Optional[float]:
    vals = [abs(v) for v in (_safe_float(z4), _safe_float(z12)) if v is not None]
    return max(vals) if vals else None


def _is_direction_half_sample_consistent(
    signal_type: str,
    fwd_consistent: Optional[bool],
    rev_consistent: Optional[bool],
) -> bool:
    if signal_type == "UPSTREAM_LEADS":
        return fwd_consistent is True
    if signal_type == "DOWNSTREAM_LEADS":
        return rev_consistent is True
    if signal_type == "BIDIRECTIONAL":
        return fwd_consistent is True and rev_consistent is True
    return False


def _dedup_top_by_ticker_pair(
    rows_sorted: Sequence[Dict[str, Any]],
    limit: int,
) -> List[Dict[str, Any]]:
    """依 (source_ticker, target_ticker) 去重（避免多事業部共用母公司代碼重複佔用 Top-N 名額），保留排序最前者。"""
    seen_pairs: Set[Tuple[str, str]] = set()
    out: List[Dict[str, Any]] = []
    cap = max(limit, 1)
    for item in rows_sorted:
        src_tk = str(item.get("source_ticker") or "").strip().upper()
        tgt_tk = str(item.get("target_ticker") or "").strip().upper()
        if src_tk and src_tk != "-" and tgt_tk and tgt_tk != "-":
            key = (src_tk, tgt_tk)
        else:
            key = (
                str(item.get("source_node_id") or ""),
                str(item.get("target_node_id") or ""),
            )
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        out.append(item)
        if len(out) >= cap:
            break
    return out


def _extract_lead_lag_highlights_from_items(
    items: Sequence[Dict[str, Any]],
    raw_summary: Optional[Dict[str, Any]],
    top_n_leads: int,
    top_n_divergences: int,
    strong_divergence_z_threshold: float,
) -> Optional[Dict[str, Any]]:
    if not isinstance(items, (list, tuple)):
        return None

    z_threshold = _safe_float(strong_divergence_z_threshold)
    if z_threshold is None:
        z_threshold = 2.0

    tested_edges_count = 0
    unique_tested_pairs: Set[Tuple[str, str]] = set()
    unique_fdr_sig_pairs: Set[Tuple[str, str]] = set()
    fdr_significant_count = 0
    synchronous_count = 0
    half_sample_consistent_sig_count = 0
    both_adf_stationary_count = 0
    as_of_dates: List[str] = []

    consistent_leads: List[Dict[str, Any]] = []
    strong_divergences: List[Dict[str, Any]] = []

    for row in items:
        if not isinstance(row, dict):
            continue
        sig_type = str(row.get("signal_type") or "")
        excl_reason = row.get("exclusion_reason")
        fwd_cons = _to_optional_bool(row.get("forward_half_sample_consistent"))
        rev_cons = _to_optional_bool(row.get("reverse_half_sample_consistent"))
        src_adf_ok = _to_optional_bool(row.get("source_adf_stationary"))
        tgt_adf_ok = _to_optional_bool(row.get("target_adf_stationary"))

        q_fwd = _safe_float(row.get("forward_fdr_qvalue"))
        q_rev = _safe_float(row.get("reverse_fdr_qvalue"))
        min_q = _safe_float(row.get("min_qvalue"))
        if min_q is None:
            min_q = _compute_min_qvalue(q_fwd, q_rev)

        z4 = _safe_float(row.get("divergence_zscore_4w"))
        z12 = _safe_float(row.get("divergence_zscore_12w"))
        max_z = _safe_float(row.get("max_abs_zscore"))
        if max_z is None:
            max_z = _compute_max_abs_zscore(z4, z12)

        dir_consistent = _is_direction_half_sample_consistent(sig_type, fwd_cons, rev_cons)
        if row.get("as_of_date"):
            as_of_dates.append(str(row["as_of_date"]))

        is_fdr_sig = sig_type in ("UPSTREAM_LEADS", "DOWNSTREAM_LEADS", "BIDIRECTIONAL")
        if excl_reason is None:
            tested_edges_count += 1
            if sig_type == "SYNCHRONOUS_EFFICIENT":
                synchronous_count += 1
            if row.get("source_ticker") and row.get("target_ticker"):
                pair_key = (str(row["source_ticker"]), str(row["target_ticker"]))
                unique_tested_pairs.add(pair_key)
                if is_fdr_sig:
                    unique_fdr_sig_pairs.add(pair_key)
            if src_adf_ok is True and tgt_adf_ok is True:
                both_adf_stationary_count += 1

        if is_fdr_sig:
            fdr_significant_count += 1
            if dir_consistent:
                half_sample_consistent_sig_count += 1
                if sig_type == "UPSTREAM_LEADS":
                    best_lag = row.get("forward_best_lag_weeks")
                    cum_beta = _safe_float(row.get("forward_cum_beta"))
                    dominant_direction_zh = "上游領先"
                elif sig_type == "DOWNSTREAM_LEADS":
                    best_lag = row.get("reverse_best_lag_weeks")
                    cum_beta = _safe_float(row.get("reverse_cum_beta"))
                    dominant_direction_zh = "下游領先"
                else:
                    if q_rev is None or (q_fwd is not None and q_fwd <= q_rev):
                        best_lag = row.get("forward_best_lag_weeks")
                        cum_beta = _safe_float(row.get("forward_cum_beta"))
                        dominant_direction_zh = "上游領先"
                    else:
                        best_lag = row.get("reverse_best_lag_weeks")
                        cum_beta = _safe_float(row.get("reverse_cum_beta"))
                        dominant_direction_zh = "下游領先"

                consistent_leads.append(
                    {
                        "edge_id": _safe_int(row.get("edge_id"), 0),
                        "source_node_id": str(row.get("source_node_id") or ""),
                        "target_node_id": str(row.get("target_node_id") or ""),
                        "source_name_zh": row.get("source_name_zh") or row.get("source_node_id") or "",
                        "target_name_zh": row.get("target_name_zh") or row.get("target_node_id") or "",
                        "source_ticker": row.get("source_ticker") or "-",
                        "target_ticker": row.get("target_ticker") or "-",
                        "signal_type": sig_type,
                        "signal_type_zh": LEAD_LAG_SIGNAL_ZH.get(sig_type, sig_type),
                        "dominant_direction_zh": dominant_direction_zh,
                        "flow_channel": row.get("flow_channel"),
                        "is_cross_border": bool(row.get("is_cross_border")),
                        "both_standalone": bool(row.get("both_standalone")),
                        "min_qvalue": min_q,
                        "forward_fdr_qvalue": q_fwd,
                        "reverse_fdr_qvalue": q_rev,
                        "best_lag_weeks": _safe_opt_int(best_lag),
                        "cum_beta": cum_beta,
                        "forward_best_lag_weeks": _safe_opt_int(row.get("forward_best_lag_weeks")),
                        "reverse_best_lag_weeks": _safe_opt_int(row.get("reverse_best_lag_weeks")),
                        "forward_cum_beta": _safe_float(row.get("forward_cum_beta")),
                        "reverse_cum_beta": _safe_float(row.get("reverse_cum_beta")),
                        "direction_half_sample_consistent": True,
                    }
                )

        if (
            excl_reason is None
            and max_z is not None
            and max_z >= z_threshold
        ):
            div_status = str(row.get("divergence_status") or "ALIGNED")
            strong_divergences.append(
                {
                    "edge_id": _safe_int(row.get("edge_id"), 0),
                    "source_node_id": str(row.get("source_node_id") or ""),
                    "target_node_id": str(row.get("target_node_id") or ""),
                    "source_name_zh": row.get("source_name_zh") or row.get("source_node_id") or "",
                    "target_name_zh": row.get("target_name_zh") or row.get("target_node_id") or "",
                    "source_ticker": row.get("source_ticker") or "-",
                    "target_ticker": row.get("target_ticker") or "-",
                    "signal_type": sig_type,
                    "divergence_status": div_status,
                    "divergence_status_zh": DIVERGENCE_STATUS_ZH.get(div_status, div_status),
                    "divergence_spread_4w_pct": _safe_float(row.get("divergence_spread_4w_pct")),
                    "divergence_zscore_4w": z4,
                    "divergence_spread_12w_pct": _safe_float(row.get("divergence_spread_12w_pct")),
                    "divergence_zscore_12w": z12,
                    "max_abs_zscore": round(max_z, 4),
                    "both_standalone": bool(row.get("both_standalone")),
                    "is_cross_border": bool(row.get("is_cross_border")),
                }
            )

    rs = raw_summary if isinstance(raw_summary, dict) else {}
    rs_tested = _safe_opt_int(rs.get("tested_edges_count"))
    eff_tested = rs_tested if rs_tested is not None else tested_edges_count
    if eff_tested <= 0:
        return None

    rs_unique_tested = _safe_opt_int(rs.get("unique_tested_ticker_pairs"))
    eff_unique_tested = rs_unique_tested if rs_unique_tested is not None else len(unique_tested_pairs)
    rs_fdr_sig = _safe_opt_int(rs.get("fdr_significant_count"))
    eff_fdr_sig = rs_fdr_sig if rs_fdr_sig is not None else fdr_significant_count
    rs_unique_fdr_sig = _safe_opt_int(rs.get("unique_fdr_significant_pairs"))
    eff_unique_fdr_sig = rs_unique_fdr_sig if rs_unique_fdr_sig is not None else len(unique_fdr_sig_pairs)
    eff_fdr_rate = _safe_float(rs.get("fdr_significant_rate_pct"))
    if eff_fdr_rate is None:
        eff_fdr_rate = round((100.0 * eff_fdr_sig) / eff_tested, 2)

    eff_unique_fdr_rate = (
        round((100.0 * eff_unique_fdr_sig) / eff_unique_tested, 2)
        if eff_unique_tested > 0
        else 0.0
    )

    sig_counts = rs.get("signal_counts")
    rs_sync_cnt = (
        _safe_opt_int(sig_counts.get("SYNCHRONOUS_EFFICIENT"))
        if isinstance(sig_counts, dict)
        else None
    )
    eff_sync_cnt = rs_sync_cnt if rs_sync_cnt is not None else synchronous_count
    synchronous_rate_pct = round((100.0 * eff_sync_cnt) / eff_tested, 2)

    eff_adf_rate = _safe_float(rs.get("adf_stationary_edge_rate_pct"))
    if eff_adf_rate is None:
        eff_adf_rate = round((100.0 * both_adf_stationary_count) / eff_tested, 2)

    rs_consistent_cnt = _safe_opt_int(rs.get("half_sample_consistent_significant_count"))
    eff_consistent_cnt = (
        rs_consistent_cnt if rs_consistent_cnt is not None else half_sample_consistent_sig_count
    )
    as_of_date = str(rs.get("as_of_date") or "").strip() or (max(as_of_dates) if as_of_dates else "N/A")

    consistent_leads.sort(
        key=lambda x: (
            1 if x["min_qvalue"] is None else 0,
            float(x["min_qvalue"]) if x["min_qvalue"] is not None else 0.0,
            int(x["edge_id"]),
        )
    )
    strong_divergences.sort(
        key=lambda x: (
            -float(x["max_abs_zscore"]),
            int(x["edge_id"]),
        )
    )

    top_leads_dedup = _dedup_top_by_ticker_pair(consistent_leads, _safe_int(top_n_leads, 5))
    top_divs_dedup = _dedup_top_by_ticker_pair(strong_divergences, _safe_int(top_n_divergences, 5))

    return {
        "summary": {
            "tested_edges_count": eff_tested,
            "unique_tested_ticker_pairs": eff_unique_tested,
            "fdr_significant_count": eff_fdr_sig,
            "unique_fdr_significant_pairs": eff_unique_fdr_sig,
            "fdr_significant_rate_pct": eff_fdr_rate,
            "unique_fdr_significant_rate_pct": eff_unique_fdr_rate,
            "synchronous_count": eff_sync_cnt,
            "synchronous_rate_pct": synchronous_rate_pct,
            "half_sample_consistent_significant_count": eff_consistent_cnt,
            "strong_divergence_count": len(strong_divergences),
            "adf_stationary_edge_rate_pct": eff_adf_rate,
            "as_of_date": as_of_date,
        },
        "top_consistent_leads": top_leads_dedup,
        "top_strong_divergences": top_divs_dedup,
    }


def _build_lead_lag_highlights_from_sqlite_readonly(
    db_path: str,
    top_n_leads: int,
    top_n_divergences: int,
    strong_divergence_z_threshold: float,
) -> Optional[Dict[str, Any]]:
    """Atlas HTTP 離線時以 SQLite `mode=ro` 讀取 `edge_lead_lag_stats`（舊版 DB 無此表時優雅回傳 None）。"""
    conn = _open_atlas_sqlite_readonly(db_path)
    if conn is None:
        return None
    try:
        cur = conn.cursor()
        has_table = (
            cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='edge_lead_lag_stats'"
            ).fetchone()
            is not None
        )
        if not has_table:
            return None

        ll_cols = {
            str(r[1]) for r in cur.execute("PRAGMA table_info(edge_lead_lag_stats)").fetchall()
        }
        if not set(_LEAD_LAG_REQUIRED_COLS).issubset(ll_cols):
            return None

        rows = [
            dict(r)
            for r in cur.execute(
                """
                SELECT
                    ll.edge_id,
                    ll.source_node_id,
                    ll.target_node_id,
                    ll.source_ticker,
                    ll.target_ticker,
                    ll.both_standalone,
                    ll.is_cross_border,
                    ll.signal_type,
                    ll.exclusion_reason,
                    ll.source_adf_stationary,
                    ll.target_adf_stationary,
                    ll.forward_fdr_qvalue,
                    ll.reverse_fdr_qvalue,
                    ll.forward_best_lag_weeks,
                    ll.reverse_best_lag_weeks,
                    ll.forward_cum_beta,
                    ll.reverse_cum_beta,
                    ll.forward_half_sample_consistent,
                    ll.reverse_half_sample_consistent,
                    ll.divergence_spread_4w_pct,
                    ll.divergence_zscore_4w,
                    ll.divergence_spread_12w_pct,
                    ll.divergence_zscore_12w,
                    ll.divergence_status,
                    ll.as_of_date,
                    e.flow_channel,
                    src.name_zh AS source_name_zh,
                    tgt.name_zh AS target_name_zh
                FROM edge_lead_lag_stats ll
                LEFT JOIN edges e ON ll.edge_id = e.edge_id
                LEFT JOIN nodes src ON ll.source_node_id = src.node_id
                LEFT JOIN nodes tgt ON ll.target_node_id = tgt.node_id
                ORDER BY ll.edge_id ASC
                """
            ).fetchall()
        ]
        if not rows:
            return None

        extracted = _extract_lead_lag_highlights_from_items(
            items=rows,
            raw_summary=None,
            top_n_leads=top_n_leads,
            top_n_divergences=top_n_divergences,
            strong_divergence_z_threshold=strong_divergence_z_threshold,
        )
        if extracted is None:
            return None

        return {
            "available": True,
            "source_mode": "sqlite_readonly_fallback",
            "source_label": "Atlas SQLite 唯讀快照 (Lead-Lag 離線降級模式)",
            "summary": extracted["summary"],
            "top_consistent_leads": extracted["top_consistent_leads"],
            "top_strong_divergences": extracted["top_strong_divergences"],
            "caveat": LEAD_LAG_RESEARCH_CAVEAT,
        }
    except Exception as exc:
        logger.debug("Atlas Lead-Lag SQLite fallback failed: %s", exc)
        return None
    finally:
        conn.close()


def fetch_lead_lag_highlights_readonly(
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    db_path: str = DEFAULT_ATLAS_DB_PATH,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    allow_sqlite_fallback: bool = True,
    top_n_leads: int = 5,
    top_n_divergences: int = 5,
    strong_divergence_z_threshold: float = 2.0,
    prefer_http: bool = True,
) -> Dict[str, Any]:
    """
    Phase 8 唯讀實證股價 Lead-Lag 與強烈殘差背離摘要抓取器：
    1. prefer_http=True 時優先呼叫 GET /api/v1/econometrics/lead-lag (timeout=2.5s)
    2. 離線、HTTP 回應格式異常或 prefer_http=False 時以 SQLite `mode=ro` 讀取 `edge_lead_lag_stats`（舊版無此表時優雅回傳 available=False）
    3. 強制附帶研究限定警語（「僅供實證研究與背離監測參考，非自動交易訊號」）
    """
    if prefer_http:
        resp = _http_json_request(api_base_url, "/api/v1/econometrics/lead-lag", timeout=timeout)
        if (
            isinstance(resp, dict)
            and resp.get("status") == "success"
            and isinstance(resp.get("data"), list)
        ):
            try:
                raw_sum = resp.get("summary")
                if raw_sum is not None and not isinstance(raw_sum, dict):
                    raise ValueError("lead-lag response summary is not a dict")
                extracted = _extract_lead_lag_highlights_from_items(
                    items=resp.get("data") or [],
                    raw_summary=raw_sum if isinstance(raw_sum, dict) else None,
                    top_n_leads=top_n_leads,
                    top_n_divergences=top_n_divergences,
                    strong_divergence_z_threshold=strong_divergence_z_threshold,
                )
                if extracted is not None:
                    return {
                        "available": True,
                        "source_mode": "http_live",
                        "source_label": "Atlas Live HTTP API (/api/v1/econometrics/lead-lag)",
                        "summary": extracted["summary"],
                        "top_consistent_leads": extracted["top_consistent_leads"],
                        "top_strong_divergences": extracted["top_strong_divergences"],
                        "caveat": LEAD_LAG_RESEARCH_CAVEAT,
                    }
            except Exception as exc:
                logger.warning("Atlas Lead-Lag HTTP payload malformed, falling back to SQLite: %s", exc)

    if allow_sqlite_fallback:
        fb = _build_lead_lag_highlights_from_sqlite_readonly(
            db_path=db_path,
            top_n_leads=top_n_leads,
            top_n_divergences=top_n_divergences,
            strong_divergence_z_threshold=strong_divergence_z_threshold,
        )
        if fb is not None:
            return fb

    return {
        "available": False,
        "source_mode": "offline",
        "source_label": "Atlas Lead-Lag 離線或資料庫尚無計量統計表",
        "summary": {},
        "top_consistent_leads": [],
        "top_strong_divergences": [],
        "caveat": f"Atlas Lead-Lag 統計目前離線或尚無資料。{LEAD_LAG_RESEARCH_CAVEAT}",
    }


def run_compound_shock_readonly(
    scenario: Union[str, Dict[str, Any]] = "taiwan_strait_blockade_plus_tariff",
    api_base_url: str = DEFAULT_ATLAS_API_URL,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    top_n: int = 10,
) -> Dict[str, Any]:
    """
    Phase 7 嚴格唯讀零寫入複合「量 × 價」正交衝擊模擬對照（呼叫 POST /api/v1/simulate/compound-shock）：
    - 內建情境：`"taiwan_strait_blockade_plus_tariff"`、`"jpy_carry_unwind_plus_jp_material_disruption"`
    - 強制傳入 `"log_to_db": False`（100% ZERO-WRITE on Atlas）
    - 逾時 2.5s 自動優雅降級，絕不拋出例外或阻斷 Streamlit
    """
    scenario_key: str
    scenario_title: str
    req_payload: Dict[str, Any]

    if isinstance(scenario, str):
        preset = BUILTIN_COMPOUND_SHOCK_SCENARIOS.get(scenario)
        if preset is None:
            return {
                "available": False,
                "source_mode": "offline",
                "scenario_key": scenario,
                "scenario_title": scenario,
                "parameters": {},
                "summary": {},
                "top_affected": [],
                "caveat": f"未支援之內建複合衝擊情境鍵值: {scenario}",
            }
        scenario_key = scenario
        scenario_title = str(preset["title_zh"])
        req_payload = json.loads(json.dumps(preset["payload"]))
    elif isinstance(scenario, dict):
        scenario_key = str(scenario.get("scenario_label") or "custom_compound_shock")
        scenario_title = str(scenario.get("scenario_label") or "自訂複合量價衝擊情境")
        try:
            req_payload = json.loads(json.dumps(scenario))
        except (TypeError, ValueError) as exc:
            logger.warning("Atlas compound-shock custom payload not JSON-serializable: %s", exc)
            return {
                "available": False,
                "source_mode": "offline",
                "scenario_key": scenario_key,
                "scenario_title": scenario_title,
                "parameters": {},
                "summary": {},
                "top_affected": [],
                "caveat": f"自訂複合衝擊情境參數無法序列化為 JSON：{exc}",
            }
    else:
        return {
            "available": False,
            "source_mode": "offline",
            "scenario_key": "invalid",
            "scenario_title": "無效複合衝擊情境參數",
            "parameters": {},
            "summary": {},
            "top_affected": [],
            "caveat": "scenario 參數必須為內建複合情境字串鍵值或請求字典。",
        }

    # 100% ZERO-WRITE 保護：強制鎖死 log_to_db=False
    req_payload["log_to_db"] = False
    if not str(req_payload.get("scenario_label") or "").strip():
        req_payload["scenario_label"] = scenario_title

    resp = _http_json_request(
        api_base_url,
        "/api/v1/simulate/compound-shock",
        method="POST",
        payload=req_payload,
        timeout=timeout,
    )
    if (
        isinstance(resp, dict)
        and resp.get("status") == "success"
        and isinstance(resp.get("data"), dict)
    ):
        try:
            data = resp["data"]
            raw_sum_obj = data.get("summary")
            if not isinstance(raw_sum_obj, dict):
                raise ValueError("compound-shock response data.summary is not a dict")
            raw_nodes_obj = data.get("affected_nodes")
            if raw_nodes_obj is not None and not isinstance(raw_nodes_obj, list):
                raise ValueError("compound-shock response data.affected_nodes is not a list")
            raw_sum = dict(raw_sum_obj)
            summary = {
                **raw_sum,
                "affected_count": _safe_int(raw_sum.get("affected_count"), 0),
                "qty_affected_count": _safe_int(raw_sum.get("qty_affected_count"), 0),
                "price_affected_count": _safe_int(raw_sum.get("price_affected_count"), 0),
                "dual_hit_count": _safe_int(raw_sum.get("dual_hit_count"), 0),
                "qty_total_ebit_impact_bil": _safe_float(raw_sum.get("qty_total_ebit_impact_bil")),
                "price_standalone_ebit_impact_bil": _safe_float(
                    raw_sum.get("price_standalone_ebit_impact_bil")
                ),
                "price_surviving_ebit_impact_bil": _safe_float(
                    raw_sum.get("price_surviving_ebit_impact_bil")
                ),
                "interaction_overlap_adjustment_bil": _safe_float(
                    raw_sum.get("interaction_overlap_adjustment_bil")
                ),
                "compound_total_ebit_impact_bil": _safe_float(
                    raw_sum.get("compound_total_ebit_impact_bil")
                ),
                "max_margin_compression_bps": _safe_float(raw_sum.get("max_margin_compression_bps")),
                "turned_negative_count": _safe_int(raw_sum.get("turned_negative_count"), 0),
                "near_zero_earnings_count": _safe_int(raw_sum.get("near_zero_earnings_count"), 0),
            }

            top_affected: List[Dict[str, Any]] = []
            max_top = max(_safe_int(top_n, 10), 1)
            for node in raw_nodes_obj or []:
                if not isinstance(node, dict):
                    continue
                escope = str(node.get("entity_scope") or "CONSOLIDATED").upper()
                if escope == "INTERNAL_DIVISION":
                    continue
                qty_ebit = _safe_float(node.get("qty_ebit_impact_bil"))
                price_surv_ebit = _safe_float(node.get("price_ebit_impact_surviving_bil"))
                overlap_adj = _safe_float(node.get("interaction_overlap_adjustment_bil"))
                comp_ebit = _safe_float(node.get("compound_ebit_impact_bil"))
                rerating = node.get("valuation_rerating")
                top_affected.append(
                    {
                        "node_id": node.get("node_id"),
                        "name_zh": node.get("name_zh") or node.get("node_id"),
                        "ticker": node.get("ticker") or "-",
                        "layer_id": node.get("layer_id"),
                        "headquarters_country": node.get("headquarters_country"),
                        "entity_scope": escope,
                        "qty_severity_pct": _safe_float(node.get("qty_severity_pct")),
                        "qty_ebit": qty_ebit,
                        "qty_ebit_impact_bil": qty_ebit,
                        "price_surviving_ebit": price_surv_ebit,
                        "price_ebit_impact_surviving_bil": price_surv_ebit,
                        "interaction_overlap_adjustment_bil": overlap_adj,
                        "compound_ebit": comp_ebit,
                        "compound_ebit_impact_bil": comp_ebit,
                        "gm_delta_bps": _safe_float(node.get("gm_delta_bps")),
                        "om_delta_bps": _safe_float(node.get("om_delta_bps")),
                        "valuation_rerating": dict(rerating) if isinstance(rerating, dict) else {},
                    }
                )
                if len(top_affected) >= max_top:
                    break

            params_out = (
                data.get("parameters")
                if isinstance(data.get("parameters"), dict)
                else req_payload
            )
            return {
                "available": True,
                "source_mode": "http_live",
                "scenario_key": scenario_key,
                "scenario_title": scenario_title,
                "parameters": params_out,
                "summary": summary,
                "top_affected": top_affected,
                "caveat": (
                    raw_sum.get("methodology_note")
                    or "嚴格唯讀零寫入 (log_to_db=False)：Atlas 非重疊正交複合『量 × 價』衝擊拆解與衝擊後隱含 P/E 重評。"
                ),
            }
        except Exception as exc:
            logger.warning("Atlas compound-shock HTTP payload malformed, degrading offline: %s", exc)

    return {
        "available": False,
        "source_mode": "offline",
        "scenario_key": scenario_key,
        "scenario_title": scenario_title,
        "parameters": req_payload,
        "summary": {},
        "top_affected": [],
        "caveat": (
            f"Atlas FastAPI ({api_base_url}) 目前離線或逾時 ({timeout:.1f}s)，"
            "暫無法取得即時複合『量 × 價』衝擊正交拆解（可執行 Tech_Supply_Chain_Atlas\\run_atlas_server.bat 啟動）。"
        ),
    }


def _fmt_num(val: Optional[float], suffix: str = "", decimals: int = 1) -> str:
    num = _safe_float(val)
    if num is None:
        return "N/A"
    return f"{num:.{decimals}f}{suffix}"


def _fmt_usd_bil(val: Any, decimals: int = 2) -> str:
    """安全格式化十億美元金額；缺失或非有限值嚴格回傳 'N/A'（絕不產生 '$N/A'）。"""
    num = _safe_float(val)
    if num is None:
        return "N/A"
    if num < 0:
        return f"-${abs(num):.{decimals}f}B"
    return f"${num:.{decimals}f}B"


def _format_capex_ttm_phrase(cohort: Dict[str, Any]) -> str:
    """格式化 CapEx 群組 4Q TTM 摘要；若非全員連續覆蓋（如 3/4），明確附註 (3/4 家連續)。"""
    ttm_str = _fmt_usd_bil(cohort.get("ttm_total_capex_usd_bil"), 2)
    if ttm_str == "N/A":
        return "4Q TTM N/A"
    ttm_cov = _safe_opt_int(cohort.get("ttm_covered_count"))
    mem_cnt = _safe_opt_int(cohort.get("member_count"))
    if ttm_cov is not None and mem_cnt is not None and mem_cnt > 0 and ttm_cov < mem_cnt:
        return f"4Q TTM {ttm_str} ({ttm_cov}/{mem_cnt} 家連續)"
    return f"4Q TTM {ttm_str}"


def _format_cycle_deltas(item: Dict[str, Any]) -> str:
    parts: List[str] = []
    om_qoq = _safe_float(item.get("om_qoq_bps"))
    dio_qoq = _safe_float(item.get("dio_qoq_delta_days"))
    if om_qoq is not None:
        parts.append(f"ΔOM {om_qoq:+.0f}bps")
    if dio_qoq is not None:
        parts.append(f"ΔDIO {dio_qoq:+.1f}d")
    return ", ".join(parts)


def _fmt_signed_num(val: Optional[float], suffix: str = "", decimals: int = 1) -> str:
    num = _safe_float(val)
    if num is None:
        return "N/A"
    return f"{num:+.{decimals}f}{suffix}"


def format_briefing_markdown(
    briefing: Dict[str, Any],
    xray_result: Optional[Dict[str, Any]] = None,
    section_heading: str = "#### 3. 全球半導體與 AI 供應鏈瓶頸與景氣位階摘要 (Atlas Snapshot)",
    capex_pulse: Optional[Dict[str, Any]] = None,
    lead_lag_highlights: Optional[Dict[str, Any]] = None,
) -> str:
    """
    將供應鏈研究簡報與可選 X-Ray 格式化為精煉 Markdown 區塊，
    直接嵌入每日自動研報、Email 與 Streamlit 研報折疊預覽。
    """
    lines: List[str] = [section_heading]
    if not briefing or not briefing.get("available"):
        lines.append(
            f"- **狀態**：{briefing.get('caveat', 'Atlas 目前離線，本次略過供應鏈實證章節。') if briefing else 'Atlas 離線。'}"
        )
        return "\n".join(lines)

    stats = briefing.get("universe_stats") or {}
    lines.append(
        f"- **資料來源**：`{briefing.get('source_label')}` | **財報/估值基準時間**：`{briefing.get('as_of_date', 'N/A')}`"
    )
    lines.append(
        f"- **覆蓋圖譜**：`{stats.get('total_nodes', 0)}` 節點、`{stats.get('total_edges', 0)}` 條實體供應鏈邊、"
        f"`{stats.get('pure_play_count', 0)}` 家純業務可比企業 (`STANDALONE_EQUITY`)、`{stats.get('restrictions_count', 0)}` 條出口管制法源"
    )

    # Top 瓶頸
    bottlenecks = briefing.get("top_bottlenecks") or []
    if bottlenecks:
        is_ghosh = bottlenecks[0].get("metric_type") == "ghosh_spillover_vaar"
        bn_title = (
            "**系統性實體瓶頸 Top 5（50% 衝擊 × 90 天 Ghosh 外溢 VAaR）**"
            if is_ghosh
            else "**實體單一獨家瓶頸 Top 5（離線結構代理：`is_single_source` 邊數）**"
        )
        lines.append(f"- {bn_title}：")
        for idx, bn in enumerate(bottlenecks, start=1):
            if is_ghosh:
                lines.append(
                    f"  {idx}. **{bn['name_zh']} (`{bn['ticker']}`)**：外溢附加價值損失 `{_fmt_usd_bil(bn.get('spillover_value_added_loss_bil'), 2)}` | "
                    f"波及下游 `{bn.get('downstream_affected_count', 0)}` 家 | Ghosh 乘數 `{_fmt_num(bn.get('ghosh_linear_multiplier'), 'x', 2)}`"
                )
            else:
                lines.append(
                    f"  {idx}. **{bn['name_zh']} (`{bn['ticker']}`)**：單一獨家供應邊 `{bn.get('single_source_edges', 0)}` 條 "
                    f"(總對外供應 `{bn.get('total_out_edges', 0)}` 條，直接下游 `{bn.get('direct_downstream_count', 0)}` 家)"
                )

    # 景氣高點低本益比陷阱（整合 Phase 6 季報景氣階段標籤，區分高檔擴張仍緊 vs 見頂反轉警戒）
    traps = briefing.get("cyclical_peak_traps") or []
    parent_traps_n = int(stats.get("cyclical_trap_parent_count") or 0)
    lines.append(
        f"- **景氣高點低本益比陷阱警示 (`CYCLICAL_PEAK_TRAP`)**："
        f"純業務標的共 `{len(traps)}` 家觸發"
        + (f"（另有 `{parent_traps_n}` 家綜合母公司節點已分開列管）" if parent_traps_n else "")
        + "——此類標的當期營益率大幅高於跨週期均值，低 P/E 具景氣頂峰內生性假象，嚴禁直接視為便宜買點："
    )
    if traps:
        for t in traps[:10]:
            phase_code = str(t.get("cycle_phase") or "").strip()
            phase_seg = ""
            if phase_code:
                phase_zh = CYCLE_PHASE_ZH.get(phase_code, phase_code)
                delta_str = _format_cycle_deltas(t)
                delta_part = f" ({delta_str})" if delta_str else ""
                phase_seg = f" | 季報拐點 `{phase_zh}` (`{phase_code}`){delta_part}"
            lines.append(
                f"  - **{t['name_zh']} (`{t['ticker']}`)**：TTM P/E `{_fmt_num(t.get('trailing_pe'), 'x')}` / "
                f"Fwd P/E `{_fmt_num(t.get('forward_pe'), 'x')}` | 52W 位階 `{_fmt_num(t.get('price_52w_position_pct'), '%')}` | "
                f"當期營益率 `{_fmt_num(t.get('effective_operating_margin_pct'), '%')}` vs 跨週期均值 `{_fmt_num(t.get('through_the_cycle_om_pct'), '%')}`"
                f"{phase_seg}"
            )
    else:
        lines.append("  - 目前無純業務標的觸發景氣高點低本益比陷阱。")

    # Phase 6 季報基本面拐點摘要（見頂反轉警戒 Top 5 + 低谷去庫存築底 Top 5）
    rollover_alerts = briefing.get("peak_rollover_alerts") or []
    trough_candidates = briefing.get("trough_destocking_candidates") or []
    if rollover_alerts or trough_candidates:
        lines.append("- **季報基本面拐點摘要（純業務獨立上市主體 `STANDALONE_EQUITY`）**：")
        if rollover_alerts:
            ro_items: List[str] = []
            for item in rollover_alerts[:5]:
                delta_str = _format_cycle_deltas(item)
                detail = f" [{delta_str}]" if delta_str else ""
                ro_items.append(f"{item['name_zh']}({item.get('ticker', '-')}{detail})")
            lines.append(
                f"  - **見頂反轉警戒 Top 5 (`PEAK_ROLLOVER_ALERT`)**：{'、'.join(ro_items)}"
            )
        if trough_candidates:
            tr_items: List[str] = []
            for item in trough_candidates[:5]:
                delta_str = _format_cycle_deltas(item)
                detail = f" [{delta_str}]" if delta_str else ""
                tr_items.append(f"{item['name_zh']}({item.get('ticker', '-')}{detail})")
            lines.append(
                f"  - **低谷去庫存築底 Top 5 (`TROUGH_DESTOCKING`)**：{'、'.join(tr_items)}"
            )

    # 52W 位階兩端（純業務）
    extremes = briefing.get("valuation_extremes") or {}
    high_52w = extremes.get("high_52w") or []
    low_52w = extremes.get("low_52w") or []
    if high_52w:
        hi_str = "、".join(
            f"{x['name_zh']}({x['ticker']} {_fmt_num(x.get('price_52w_position_pct'), '%')})"
            for x in high_52w
        )
        lines.append(f"- **純業務 52W 價格高位 Top 3**：{hi_str}")
    if low_52w:
        lo_str = "、".join(
            f"{x['name_zh']}({x['ticker']} {_fmt_num(x.get('price_52w_position_pct'), '%')})"
            for x in low_52w
        )
        lines.append(f"- **純業務 52W 價格低位 Bottom 3**：{lo_str}")

    # 出口管制
    rest = briefing.get("restrictions_summary") or {}
    corridors = rest.get("by_corridor") or {}
    if isinstance(corridors, dict) and corridors:
        corr_str = "、".join(f"{k} `{v}` 條" for k, v in list(corridors.items())[:4])
        entity_list_n = int(stats.get("entity_list_nodes_count") or 0)
        lines.append(
            f"- **地緣出口管制摘要**：共 `{rest.get('total_count', 0)}` 條法源（{corr_str}）；"
            f"列管 `EXPORT_CONTROLLED` 企業 `{stats.get('export_controlled_nodes_count', 0)}` 家、"
            f"`ENTITY_LIST` 實體清單 `{entity_list_n}` 家。"
        )

    # Phase 9 可選 AI 算力 CapEx 脈衝區段
    if isinstance(capex_pulse, dict) and capex_pulse.get("available"):
        raw_cohorts_map = capex_pulse.get("cohorts")
        cohorts_map = raw_cohorts_map if isinstance(raw_cohorts_map, dict) else {}
        csp = capex_pulse.get("hyperscalers_csp") or cohorts_map.get("HYPERSCALERS_CSP")
        fab = capex_pulse.get("fab_memory_capex_anchors") or cohorts_map.get("FAB_MEMORY_CAPEX_ANCHORS")
        capex_parts: List[str] = []
        if isinstance(csp, dict):
            q_lbl = csp.get("latest_quarter_label") or "最新季"
            capex_parts.append(
                f"雲端四巨頭 ({q_lbl}) 最新單季合計 `{_fmt_usd_bil(csp.get('latest_quarter_total_capex_usd_bil'), 2)}`"
                f"（YoY `{_fmt_signed_num(csp.get('weighted_yoy_pct'), '%', 1)}`，"
                f"`{_format_capex_ttm_phrase(csp)}`，"
                f"強度 `{_fmt_num(csp.get('weighted_capex_intensity_pct'), '%', 1)}`，"
                f"狀態 `{csp.get('cohort_pulse_regime_zh') or csp.get('cohort_pulse_regime', 'N/A')}`）"
            )
        if isinstance(fab, dict):
            q_lbl = fab.get("latest_quarter_label") or "最新季"
            capex_parts.append(
                f"5 大晶圓/記憶體廠（`005930.KS` 去重，{q_lbl}）最新單季合計 `{_fmt_usd_bil(fab.get('latest_quarter_total_capex_usd_bil'), 2)}`"
                f"（YoY `{_fmt_signed_num(fab.get('weighted_yoy_pct'), '%', 1)}`，"
                f"`{_format_capex_ttm_phrase(fab)}`，"
                f"強度 `{_fmt_num(fab.get('weighted_capex_intensity_pct'), '%', 1)}`）"
            )
        if capex_parts:
            lines.append(f"- **AI 算力 CapEx 脈衝**：{'；'.join(capex_parts)}。")

    # Phase 8 可選實證股價 Lead-Lag 與強烈殘差背離區段（僅供研究，非交易訊號）
    if isinstance(lead_lag_highlights, dict) and lead_lag_highlights.get("available"):
        raw_ll_sum = lead_lag_highlights.get("summary")
        ll_sum = raw_ll_sum if isinstance(raw_ll_sum, dict) else {}
        sync_pct = _safe_float(ll_sum.get("synchronous_rate_pct"))
        uniq_fdr_pct = _safe_float(ll_sum.get("unique_fdr_significant_rate_pct"))
        if uniq_fdr_pct is None:
            u_tot = _safe_int(ll_sum.get("unique_tested_ticker_pairs"), 0)
            u_sig = _safe_int(ll_sum.get("unique_fdr_significant_pairs"), 0)
            uniq_fdr_pct = round((100.0 * u_sig) / u_tot, 2) if u_tot > 0 else _safe_float(
                ll_sum.get("fdr_significant_rate_pct")
            )
        adf_pct = _safe_float(ll_sum.get("adf_stationary_edge_rate_pct"))
        lines.append(
            f"- **實證股價 Lead-Lag 與強烈殘差背離（研究參考，非自動交易訊號）**："
            f"已檢定 `{_safe_int(ll_sum.get('tested_edges_count'), 0)}` 條邊（`{_safe_int(ll_sum.get('unique_tested_ticker_pairs'), 0)}` 組獨立代碼對；"
            f"ADF 定態 `{_fmt_num(adf_pct, '%', 1)}`），其中效率市場同步比例達 `{_fmt_num(sync_pct, '%', 1)}`，"
            f"通過 BH-FDR (q<0.10) 顯著比例為 `{_fmt_num(uniq_fdr_pct, '%', 1)}` 獨立代碼對"
            f"（`{_safe_int(ll_sum.get('unique_fdr_significant_pairs'), 0)}` 組 / `{_safe_int(ll_sum.get('fdr_significant_count'), 0)}` 條邊）。"
        )
        raw_top_leads = lead_lag_highlights.get("top_consistent_leads")
        top_leads = raw_top_leads if isinstance(raw_top_leads, list) else []
        if top_leads:
            lead_parts: List[str] = []
            for ld in top_leads[:3]:
                if not isinstance(ld, dict):
                    continue
                q_val = _safe_float(ld.get("min_qvalue"))
                q_str = f"q={q_val:.4f}" if q_val is not None else "q=N/A"
                lag_v = _safe_opt_int(ld.get("best_lag_weeks"))
                lag_str = f"lag {lag_v}w" if lag_v is not None else ""
                beta_v = _safe_float(ld.get("cum_beta"))
                beta_str = f"Σβ={beta_v:+.2f}" if beta_v is not None else ""
                metrics = ", ".join(p for p in (q_str, lag_str, beta_str) if p)
                sig_code = str(ld.get("signal_type") or "")
                sig_zh = ld.get("signal_type_zh") or LEAD_LAG_SIGNAL_ZH.get(sig_code, sig_code)
                dom_zh = ld.get("dominant_direction_zh")
                sig_label = f"{sig_zh}({dom_zh}主導)" if (sig_code == "BIDIRECTIONAL" and dom_zh) else sig_zh
                lead_parts.append(
                    f"{ld.get('source_name_zh')}({ld.get('source_ticker', '-')})→"
                    f"{ld.get('target_name_zh')}({ld.get('target_ticker', '-')}) [{sig_label}, {metrics}]"
                )
            if lead_parts:
                lines.append(f"  - **Top 3 穩健顯著領先邊（前後半樣本方向一致）**：{'、'.join(lead_parts)}")
        raw_top_divs = lead_lag_highlights.get("top_strong_divergences")
        top_divs = raw_top_divs if isinstance(raw_top_divs, list) else []
        if top_divs:
            div_parts: List[str] = []
            for dv in top_divs[:3]:
                if not isinstance(dv, dict):
                    continue
                mz = _safe_float(dv.get("max_abs_zscore"))
                div_zh = dv.get("divergence_status_zh") or DIVERGENCE_STATUS_ZH.get(
                    str(dv.get("divergence_status") or ""), str(dv.get("divergence_status") or "")
                )
                div_parts.append(
                    f"{dv.get('source_name_zh')}({dv.get('source_ticker', '-')}) vs "
                    f"{dv.get('target_name_zh')}({dv.get('target_ticker', '-')}) "
                    f"[{div_zh}, max|Z|={_fmt_num(mz, '', 2)}]"
                )
            if div_parts:
                lines.append(f"  - **Top 3 強烈殘差背離（|Z| ≥ 2.0）**：{'、'.join(div_parts)}")
        lines.append(f"  - **研究邊界聲明**：{lead_lag_highlights.get('caveat', LEAD_LAG_RESEARCH_CAVEAT)}")

    # 可選 X-Ray 區段
    if xray_result:
        cov = xray_result.get("coverage") or {}
        label = xray_result.get("preset_label") or "指定持股/觀察清單"
        lines.append(f"- **供應鏈物理斷鏈 X-Ray（{label}）**：")
        if cov:
            lines.append(
                f"  - **口徑覆蓋率揭露**：已覆蓋供應鏈部位 `{cov.get('covered_pct', 0.0):.2f}%` vs 未覆蓋資產 `{cov.get('uncovered_pct', 0.0):.2f}%`"
            )
            if cov.get("mapping_notes"):
                lines.append(f"  - **ADR/去重對應**：{', '.join(cov['mapping_notes'])}")
            if cov.get("excluded_non_supply_chain"):
                ex_syms = ", ".join(x["symbol"] for x in cov["excluded_non_supply_chain"])
                lines.append(f"  - **已嚴格排除非供應鏈總經資產**：`{ex_syms}`")
            if cov.get("unmatched_equities"):
                um_syms = ", ".join(x["symbol"] for x in cov["unmatched_equities"])
                lines.append(f"  - **未收錄於 Atlas 圖譜之現股**：`{um_syms}`")

        if xray_result.get("executed") and xray_result.get("xray_data"):
            xd = xray_result["xray_data"]
            surf_str = "、".join(
                f"{c['country']} {c['weight_pct']:.1f}%" for c in (xd.get("surface_country_exposure") or [])[:4]
            )
            lines.append(
                f"  - **持股集中度 HHI**：`{xd.get('portfolio_hhi')}` (`{xd.get('portfolio_hhi_tier')}`) | **帳面國別**：{surf_str or 'N/A'}"
            )
            lt = [
                c
                for c in (xd.get("lookthrough_country_exposure") or [])
                if _safe_float(c.get("indirect_weighted_severity_pct")) and float(c["indirect_weighted_severity_pct"]) > 0
            ]
            if lt:
                lt_str = "、".join(
                    f"{c['country']} 間接嚴重度 {float(c['indirect_weighted_severity_pct']):.1f}%"
                    for c in lt[:4]
                )
                lines.append(f"  - **Ghosh 國別穿透間接曝險**：{lt_str}")
            cps = xd.get("hidden_chokepoints") or []
            if cps:
                if xray_result.get("source_mode") == "http_live":
                    cp_str = "、".join(
                        f"{c['name_zh']}({c.get('headquarters_country', '?')}, 加權間接衝擊 {float(c.get('indirect_weighted_severity_pct', 0)):.1f}%, 波及 {c.get('affected_holdings_count', 0)} 檔)"
                        for c in cps[:4]
                    )
                    lines.append(f"  - **核心隱藏單一瓶頸 Top 4**：{cp_str}")
                else:
                    cp_str = "、".join(
                        f"{c['name_zh']}({c.get('headquarters_country', '?')}, 覆蓋權重 {float(c.get('exposed_weight_pct', 0)):.1f}%, 連結 {c.get('affected_holdings_count', 0)} 檔)"
                        for c in cps[:4]
                    )
                    lines.append(f"  - **直連 1-hop 單一獨家上游供應商**：{cp_str}")
            flags = xd.get("holding_risk_flags") or []
            if flags:
                flag_parts = []
                for f in flags[:6]:
                    tags = []
                    if f.get("cyclical_peak_trap"):
                        tags.append("景氣高點陷阱")
                    geo = str(f.get("geopolitical_status") or "CLEAN").upper()
                    if geo in _ADVERSE_GEOPOLITICAL_STATUSES:
                        tags.append(geo)
                    if tags:
                        flag_parts.append(f"{f['name_zh']}({'/'.join(tags)})")
                if flag_parts:
                    lines.append(f"  - **持股風險標記**：{'、'.join(flag_parts)}")
        else:
            lines.append(f"  - **執行狀態**：{xray_result.get('caveat', '未執行')}")

    lines.append(f"- **方法論與時效揭露**：{briefing.get('caveat', '')}")
    return "\n".join(lines)


def format_briefing_for_llm_prompt(
    briefing: Dict[str, Any],
    xray_result: Optional[Dict[str, Any]] = None,
    capex_pulse: Optional[Dict[str, Any]] = None,
    lead_lag_highlights: Optional[Dict[str, Any]] = None,
) -> str:
    """
    產生專供 Gemini 投研 Agent 使用的結構化實證上下文，強制內嵌反幻覺約束條件。
    """
    md = format_briefing_markdown(
        briefing,
        xray_result=xray_result,
        section_heading="【Tech_Supply_Chain_Atlas 實體供應鏈實證快照】",
        capex_pulse=capex_pulse,
        lead_lag_highlights=lead_lag_highlights,
    )
    guardrail = (
        "\n【供應鏈實證引用鐵律（嚴禁幻覺）】：\n"
        "1. 凡提及具體企業之瓶頸外溢損失 (VAaR)、單一獨家供應邊數、P/E、52W 位階、營益率與跨週期均值、"
        "出口管制條數或組合覆蓋率，必須嚴格引用上方實證快照數字，禁止憑空捏造或補寫未列出的財務數字。\n"
        "2. 對於標註為 `CYCLICAL_PEAK_TRAP` 的標的，必須明確指出「當期營益率遠高於跨週期均值所造成的低 P/E 景氣高點假象」，不可誤判為低估買點。\n"
        "3. 若快照註明為「離線唯讀快照」或某組合覆蓋率為 0%，必須在報告中如實揭露，嚴禁偽造多階 Ghosh 數據。\n"
        "4. 嚴禁混淆動態季報景氣階段：`LATE_CYCLE_EXPANSION`（高檔擴張(仍緊)：獲利維持高檔且季報尚未轉弱）與 "
        "`PEAK_ROLLOVER_ALERT`（見頂反轉警戒：季報已出現毛利率／營益率下滑或庫存堆積裂縫）屬截然不同的基本面訊號，"
        "評論 `CYCLICAL_PEAK_TRAP` 時必須嚴格區分其 `cycle_phase`、`ΔOM` 與 `ΔDIO` 實證。"
    )
    has_capex = isinstance(capex_pulse, dict) and bool(capex_pulse.get("available"))
    has_lead_lag = isinstance(lead_lag_highlights, dict) and bool(lead_lag_highlights.get("available"))
    if has_capex or has_lead_lag:
        guardrail += (
            "\n5. 若快照包含「AI 算力 CapEx 脈衝」或「實證股價 Lead-Lag 與強烈殘差背離」："
            "引用 CapEx 金額必須嚴格遵守唯一母公司去重口徑（`005930.KS` 僅計一次）；"
            "所有 Lead-Lag 與殘差背離（|Z| ≥ 2.0）僅供實證研究與背離監測參考，絕非自動交易訊號或保證套利，"
            "嚴禁轉化為直接下單指令，並須誠實揭露多數邊於週頻屬有效市場同步定價。"
        )
    return f"{md}\n{guardrail}"
