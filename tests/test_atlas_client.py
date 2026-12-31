#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
單元測試：Tech_Supply_Chain_Atlas 唯讀投研轉接器與研報注入驗證
==================================================================
驗證項目：
1. 標的口徑嚴謹隔離（排除總經期貨/公債/寬基 ETF、美股 ADR 映射、重複節點去重合併、覆蓋率守恆）。
2. HTTP Live 模式正常解析 Ghosh 外溢 VAaR、STANDALONE_EQUITY 景氣陷阱隔離與投組 X-Ray。
3. HTTP 逾時/離線時優雅降級至 SQLite 嚴格唯讀模式 (`mode=ro`)，以及完全離線時零例外阻斷。
4. industry_engine.py 研報自動附加供應鏈章節與異常隔離保護。
5. 本機真實 atlas.db 唯讀快照端對端回歸測試（若存在）。
"""

import http.client
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from modules import atlas_client
from modules import industry_engine
from views import tab_industry
from views import tab_risk


def _create_mock_atlas_sqlite(db_path: str) -> None:
    """建立精簡版合成 Atlas SQLite 測試資料庫，完全還原主表結構。"""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE layers (
            layer_id INTEGER PRIMARY KEY,
            code TEXT, name_zh TEXT, name_en TEXT
        );
        CREATE TABLE subsectors (
            subsector_id INTEGER PRIMARY KEY,
            layer_id INTEGER, code TEXT, name_zh TEXT, name_en TEXT
        );
        CREATE TABLE companies (
            company_id INTEGER PRIMARY KEY,
            node_id TEXT, ticker TEXT, exchange TEXT,
            name_zh TEXT, name_en TEXT, headquarters_country TEXT,
            market_cap_usd_bil REAL, annual_revenue_usd_bil REAL,
            gross_margin_pct REAL, operating_margin_pct REAL,
            segment_gross_margin_pct REAL, segment_operating_margin_pct REAL,
            through_the_cycle_gm_pct REAL, through_the_cycle_om_pct REAL,
            trailing_pe REAL, forward_pe REAL, ev_to_ebitda REAL,
            price_52w_position_pct REAL,
            entity_scope TEXT, valuation_scope TEXT,
            cyclical_peak_trap INTEGER, geopolitical_status TEXT,
            fetched_at TEXT
        );
        CREATE TABLE nodes (
            node_id TEXT PRIMARY KEY,
            node_type TEXT, name_zh TEXT, name_en TEXT,
            layer_id INTEGER, subsector_id INTEGER, company_id INTEGER
        );
        CREATE TABLE edges (
            edge_id INTEGER PRIMARY KEY,
            source_node_id TEXT, target_node_id TEXT,
            dependency_weight REAL, lead_time_days INTEGER,
            flow_channel TEXT, is_single_source INTEGER
        );
        CREATE TABLE geopolitical_restrictions (
            restriction_id INTEGER PRIMARY KEY,
            regulating_country TEXT, target_country TEXT,
            node_id TEXT, rule_name TEXT,
            threshold_description TEXT, effective_date TEXT
        );
        """
    )

    companies = [
        (1, "COMP_NVIDIA", "NVDA", "NASDAQ", "輝達 (NVIDIA)", "NVIDIA", "US",
         3200.0, 120.0, 75.0, 65.2, None, None, 65.0, 48.2, 13.7, 7.7, 12.0, 3.1,
         "CONSOLIDATED", "STANDALONE_EQUITY", 1, "EXPORT_CONTROLLED", "2026-12-13T13:10:59Z"),
        (2, "COMP_TSMC", "2330.TW", "TWSE", "台灣積體電路 (TSMC)", "TSMC", "TW",
         900.0, 90.0, 56.0, 45.0, None, None, 53.0, 42.0, 22.0, 18.5, 11.0, 68.0,
         "CONSOLIDATED", "STANDALONE_EQUITY", 0, "CHIPS_ACT_BENEFICIARY", "2026-12-13T13:10:59Z"),
        (3, "COMP_ASML", "ASML.AS", "EURONEXT", "艾司摩爾 (ASML)", "ASML", "NL",
         350.0, 30.0, 51.0, 32.0, None, None, 50.0, 31.0, 31.0, 26.0, 22.0, 45.0,
         "CONSOLIDATED", "STANDALONE_EQUITY", 0, "EXPORT_CONTROLLED", "2026-12-13T13:10:59Z"),
        (4, "COMP_APPLE", "AAPL", "NASDAQ", "蘋果公司 (Apple)", "Apple", "US",
         3400.0, 390.0, 46.0, 31.0, None, None, 43.0, 29.0, 33.0, 29.0, 24.0, 82.0,
         "BUSINESS_UNIT", "PARENT_EQUITY", 0, "CLEAN", "2026-12-13T13:10:59Z"),
        (5, "COMP_APPLE_SILICON", "AAPL", "NASDAQ", "蘋果晶片部門 (Apple Silicon)", "Apple Silicon", "US",
         3400.0, 40.0, 60.0, 40.0, None, None, 55.0, 35.0, 33.0, 29.0, 24.0, 82.0,
         "INTERNAL_DIVISION", "PARENT_EQUITY", 0, "CLEAN", "2026-12-13T13:10:59Z"),
        (6, "COMP_MICROSOFT", "MSFT", "NASDAQ", "微軟 (Microsoft)", "Microsoft", "US",
         3100.0, 245.0, 69.0, 44.0, None, None, 68.0, 41.0, 32.0, 28.0, 21.0, 74.0,
         "BUSINESS_UNIT", "PARENT_EQUITY", 0, "CLEAN", "2026-12-13T13:10:59Z"),
        (7, "COMP_SAMSUNG_MEMORY", "005930.KS", "KRX", "三星記憶體 (Samsung Memory)", "Samsung Memory", "KR",
         300.0, 70.0, 45.0, 46.1, None, 30.0, 35.0, 10.2, None, 2.3, 5.0, 26.9,
         "BUSINESS_UNIT", "PARENT_EQUITY", 1, "EXPORT_CONTROLLED", "2026-12-13T13:10:59Z"),
        (8, "COMP_MICRON", "MU", "NASDAQ", "美光科技 (Micron)", "Micron", "US",
         130.0, 35.0, 62.0, 74.6, None, None, 38.0, 17.8, 10.2, 3.7, 6.0, 51.8,
         "CONSOLIDATED", "STANDALONE_EQUITY", 1, "CHIPS_ACT_BENEFICIARY", "2026-12-13T13:10:59Z"),
        (9, "COMP_SMIC", "0981.HK", "HKEX", "中芯國際 (SMIC)", "SMIC", "CN",
         45.0, 8.0, 18.0, 6.0, None, None, 22.0, 10.0, 40.0, 35.0, 14.0, 60.0,
         "CONSOLIDATED", "STANDALONE_EQUITY", 0, "ENTITY_LIST", "2026-12-13T13:10:59Z"),
    ]
    cur.executemany(
        """
        INSERT INTO companies VALUES (
            ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
        )
        """,
        companies,
    )
    nodes = [
        (c[1], "COMPANY", c[4], c[5], 3, 1, c[0])
        for c in companies
    ]
    cur.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?)", nodes)

    edges = [
        (1, "COMP_ASML", "COMP_TSMC", 0.9, 180, "EQUIPMENT", 1),
        (2, "COMP_ASML", "COMP_SAMSUNG_MEMORY", 0.7, 180, "EQUIPMENT", 1),
        (3, "COMP_TSMC", "COMP_NVIDIA", 0.95, 120, "FOUNDRY", 1),
        (4, "COMP_TSMC", "COMP_APPLE", 0.85, 120, "FOUNDRY", 1),
        (5, "COMP_NVIDIA", "COMP_MICROSOFT", 0.8, 90, "SYSTEM", 0),
    ]
    cur.executemany("INSERT INTO edges VALUES (?,?,?,?,?,?,?)", edges)

    restrictions = [
        (1, "US", "CN", "COMP_NVIDIA", "BIS Advanced AI Chip Rule", "H100/B200 export control", "2023-10-17"),
        (2, "NL", "CN", "COMP_ASML", "NL EUV/DUV Export Licensing", "EUV lithography ban", "2023-09-01"),
    ]
    cur.executemany("INSERT INTO geopolitical_restrictions VALUES (?,?,?,?,?,?,?)", restrictions)

    conn.commit()
    conn.close()


class TestAtlasResearchClient(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.mock_db_path = os.path.join(self._tmpdir.name, "atlas_mock.db")
        _create_mock_atlas_sqlite(self.mock_db_path)

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_watchlist_parser_equal_and_weighted(self):
        eq = atlas_client.parse_watchlist_input("nvda, TSM; asml\nAVGO")
        self.assertEqual([x["symbol"] for x in eq], ["NVDA", "TSM", "ASML", "AVGO"])
        self.assertTrue(all(x["weight"] == 1.0 for x in eq))

        wt = atlas_client.parse_watchlist_input("NVDA:40, TSM=30%, ASML:20, BAD:0, NEG:-5")
        self.assertEqual(len(wt), 3)
        self.assertAlmostEqual(wt[0]["weight"], 40.0)
        self.assertAlmostEqual(wt[1]["weight"], 30.0)
        self.assertAlmostEqual(wt[2]["weight"], 20.0)

    def test_asset_mapping_exclusions_adrs_dedup_and_coverage_invariant(self):
        catalog = atlas_client._load_node_catalog_from_sqlite(self.mock_db_path)
        holdings = [
            {"symbol": "/MES", "weight": 20.0, "sec_type": "FUT"},
            {"symbol": "TLT", "weight": 15.0, "sec_type": "STK"},
            {"symbol": "USDJPY", "weight": 5.0, "sec_type": "CASH"},
            {"symbol": "TSM", "weight": 20.0, "sec_type": "STK"},
            {"symbol": "2330.TW", "weight": 10.0, "sec_type": "STK"},  # 與 TSM 合併為同一 COMP_TSMC
            {"symbol": "ASML", "weight": 10.0, "sec_type": "STK"},
            {"symbol": "AAPL", "weight": 10.0, "sec_type": "STK"},     # 去重至 COMP_APPLE，非 COMP_APPLE_SILICON
            {"symbol": "COST", "weight": 10.0, "sec_type": "STK"},     # 非半導體現股 -> unmatched
        ]
        res = atlas_client.map_holdings_to_atlas_nodes(holdings, catalog)

        # 覆蓋率守恆：TSM(20)+2330.TW(10)+ASML(10)+AAPL(10) = 50%
        self.assertAlmostEqual(res["covered_pct"], 50.0, places=2)
        self.assertAlmostEqual(res["uncovered_pct"], 50.0, places=2)
        self.assertAlmostEqual(res["covered_pct"] + res["uncovered_pct"], 100.0, places=2)

        # 嚴格排除總經期貨/公債/外匯
        excluded_syms = {x["symbol"] for x in res["excluded_non_supply_chain"]}
        self.assertEqual(excluded_syms, {"/MES", "TLT", "USDJPY"})

        # 未收錄現股分開揭露
        self.assertEqual([x["symbol"] for x in res["unmatched_equities"]], ["COST"])

        # 合併與去重檢查
        by_node = {h["node_id"]: h for h in res["mapped_holdings"]}
        self.assertEqual(set(by_node.keys()), {"COMP_TSMC", "COMP_ASML", "COMP_APPLE"})
        self.assertNotIn("COMP_APPLE_SILICON", by_node)
        self.assertAlmostEqual(by_node["COMP_TSMC"]["weight_pct"], 60.0, places=2)
        self.assertAlmostEqual(by_node["COMP_ASML"]["weight_pct"], 20.0, places=2)
        self.assertAlmostEqual(by_node["COMP_APPLE"]["weight_pct"], 20.0, places=2)
        self.assertAlmostEqual(sum(h["weight_pct"] for h in res["mapped_holdings"]), 100.0, places=2)
        self.assertEqual(sorted(by_node["COMP_TSMC"]["source_symbols"]), ["2330.TW", "TSM"])

    def test_zero_coverage_macro_portfolio_refuses_xray(self):
        macro_only = [
            {"symbol": "/MES", "weight": 40.0, "sec_type": "FUT"},
            {"symbol": "/MGC", "weight": 30.0, "sec_type": "FUT"},
            {"symbol": "/M6J", "weight": 20.0, "sec_type": "FUT"},
            {"symbol": "TLT", "weight": 10.0, "sec_type": "STK"},
        ]
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res = atlas_client.run_supply_chain_xray(
                holdings=macro_only,
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )
        self.assertTrue(res["available"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["coverage"]["covered_pct"], 0.0)
        self.assertEqual(res["coverage"]["uncovered_pct"], 100.0)
        self.assertIn("0.0%", res["caveat"])

    def test_sqlite_readonly_fallback_briefing_and_xray(self):
        with patch("modules.atlas_client._http_json_request", return_value=None):
            briefing = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
                top_n_bottlenecks=3,
            )
        self.assertTrue(briefing["available"])
        self.assertEqual(briefing["source_mode"], "sqlite_readonly_fallback")
        self.assertEqual(briefing["universe_stats"]["total_nodes"], 9)
        self.assertEqual(briefing["universe_stats"]["total_edges"], 5)
        self.assertEqual(briefing["universe_stats"]["cyclical_trap_standalone_count"], 2)  # NVDA, MU
        self.assertEqual(briefing["universe_stats"]["cyclical_trap_parent_count"], 1)      # Samsung Memory
        self.assertEqual(briefing["universe_stats"]["entity_list_nodes_count"], 1)         # SMIC

        # 景氣陷阱依市值排序：NVDA 必須排在第一位，不會被截斷
        self.assertEqual(briefing["cyclical_peak_traps"][0]["node_id"], "COMP_NVIDIA")
        self.assertEqual(briefing["cyclical_peak_traps"][1]["node_id"], "COMP_MICRON")
        # 離線模式瓶頸使用單一獨家邊結構代理，不得偽裝為 Ghosh VAaR
        self.assertEqual(briefing["top_bottlenecks"][0]["metric_type"], "single_source_degree_proxy")
        self.assertEqual(briefing["top_bottlenecks"][0]["node_id"], "COMP_ASML")

        # 離線 X-Ray 驗證精確 HHI 與 1-hop 單一獨家上游 (TSMC 同時供應 NVDA 40% + AAPL 30% = 70%)
        with patch("modules.atlas_client._http_json_request", return_value=None):
            xray = atlas_client.run_supply_chain_xray(
                preset_id="us_ai_big3",
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )
        self.assertTrue(xray["executed"])
        self.assertEqual(xray["source_mode"], "sqlite_readonly_fallback")
        self.assertAlmostEqual(xray["xray_data"]["portfolio_hhi"], 3400.0, places=2)
        self.assertEqual(xray["xray_data"]["portfolio_hhi_tier"], "HIGHLY_CONCENTRATED")
        self.assertEqual(xray["xray_data"]["hidden_chokepoints"][0]["node_id"], "COMP_TSMC")
        self.assertAlmostEqual(xray["xray_data"]["hidden_chokepoints"][0]["exposed_weight_pct"], 70.0, places=2)

        # 驗證散點圖資料僅收錄 STANDALONE_EQUITY，且 om_spread_pp 計算精確
        pts = briefing["cycle_scatter_points"]
        self.assertEqual(len(pts), 5)  # NVDA, TSMC, ASML, MU, SMIC（排除 PARENT_EQUITY）
        nvda_pt = next(p for p in pts if p["node_id"] == "COMP_NVIDIA")
        self.assertAlmostEqual(nvda_pt["om_spread_pp"], 17.0, places=1)
        self.assertTrue(nvda_pt["cyclical_peak_trap"])

        # 驗證 tab_industry 雙圖表構建無誤（散點圖雙 trace + 離線瓶頸條形圖）
        fig_sc = tab_industry.build_atlas_cycle_scatter_fig(briefing)
        self.assertIsNotNone(fig_sc)
        self.assertEqual(len(fig_sc.data), 2)
        fig_bn = tab_industry.build_atlas_bottleneck_bar_fig(briefing)
        self.assertIsNotNone(fig_bn)
        self.assertIn("離線結構代理", fig_bn.layout.title.text)

        # Markdown 與 LLM Prompt 格式化驗證（含反幻覺鐵律）
        md = atlas_client.format_briefing_markdown(briefing, xray_result=xray)
        self.assertIn("CYCLICAL_PEAK_TRAP", md)
        self.assertIn("輝達 (NVIDIA)", md)
        self.assertIn("3400.0", md)
        prompt_block = atlas_client.format_briefing_for_llm_prompt(briefing, xray_result=xray)
        self.assertIn("供應鏈實證引用鐵律", prompt_block)

    def test_http_live_mode_briefing_and_xray(self):
        def fake_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path == "/api/v1/health":
                return {"status": "ok", "database": {"nodes": 101, "edges": 373}}
            if path.startswith("/api/v1/valuation/radar"):
                return {
                    "status": "success",
                    "summary": {"pure_play_count": 76, "as_of_date": "2026-12-13T13:10:59Z"},
                    "data": [
                        {
                            "node_id": "COMP_NVIDIA",
                            "name_zh": "輝達 (NVIDIA)",
                            "ticker": "NVDA",
                            "layer_id": 6,
                            "headquarters_country": "US",
                            "entity_scope": "CONSOLIDATED",
                            "valuation_scope": "STANDALONE_EQUITY",
                            "market_cap_usd_bil": 3200.0,
                            "cyclical_peak_trap": True,
                            "trailing_pe": 13.7,
                            "forward_pe": 7.66,
                            "price_52w_position_pct": 3.05,
                            "effective_operating_margin_pct": 65.21,
                            "through_the_cycle_om_pct": 48.15,
                            "spillover_value_added_loss_bil": 15.2,
                            "geopolitical_status": "EXPORT_CONTROLLED",
                        },
                        {
                            "node_id": "COMP_TSMC",
                            "name_zh": "台灣積體電路 (TSMC)",
                            "ticker": "2330.TW",
                            "layer_id": 4,
                            "headquarters_country": "TW",
                            "entity_scope": "CONSOLIDATED",
                            "valuation_scope": "STANDALONE_EQUITY",
                            "market_cap_usd_bil": 900.0,
                            "cyclical_peak_trap": False,
                            "trailing_pe": 22.0,
                            "forward_pe": 18.5,
                            "price_52w_position_pct": 68.0,
                            "effective_operating_margin_pct": 45.0,
                            "through_the_cycle_om_pct": 42.0,
                            "spillover_value_added_loss_bil": 50.96,
                            "geopolitical_status": "CHIPS_ACT_BENEFICIARY",
                        },
                    ],
                }
            if path.startswith("/api/v1/simulate/systemic-risk"):
                return {
                    "status": "success",
                    "data": [
                        {
                            "node_id": "COMP_TSMC",
                            "name_zh": "台灣積體電路 (TSMC)",
                            "layer_id": 4,
                            "downstream_affected_count": 58,
                            "spillover_value_added_loss_bil": 50.96,
                            "systemic_value_added_loss_bil": 59.12,
                            "ghosh_linear_multiplier": 6.45,
                        }
                    ],
                }
            if path == "/api/v1/restrictions":
                return {
                    "status": "success",
                    "data": [
                        {
                            "regulating_country": "US",
                            "target_country": "CN",
                            "node_id": "COMP_NVIDIA",
                            "node_name_zh": "輝達 (NVIDIA)",
                            "rule_name": "BIS AI Chip Rule",
                            "effective_date": "2023-10-17",
                        }
                    ],
                }
            if path == "/api/v1/portfolio/xray" and method == "POST":
                # 驗證傳送給 Atlas 的節點無重複
                nids = [h["node_id"] for h in payload["holdings"]]
                assert len(nids) == len(set(nids))
                return {
                    "status": "success",
                    "data": {
                        "portfolio_hhi": 5000.0,
                        "portfolio_hhi_tier": "HIGHLY_CONCENTRATED",
                        "surface_country_exposure": [{"country": "US", "weight_pct": 50.0}, {"country": "TW", "weight_pct": 50.0}],
                        "lookthrough_country_exposure": [
                            {"country": "NL", "surface_weight_pct": 0.0, "indirect_weighted_severity_pct": 18.4}
                        ],
                        "hidden_chokepoints": [
                            {
                                "node_id": "COMP_ASML",
                                "name_zh": "艾司摩爾 (ASML)",
                                "headquarters_country": "NL",
                                "indirect_weighted_severity_pct": 16.5,
                                "affected_holdings_count": 2,
                            }
                        ],
                    },
                }
            return None

        with patch("modules.atlas_client._http_json_request", side_effect=fake_http):
            b = atlas_client.fetch_supply_chain_briefing(allow_sqlite_fallback=False)
            self.assertTrue(b["available"])
            self.assertEqual(b["source_mode"], "http_live")
            self.assertEqual(b["top_bottlenecks"][0]["metric_type"], "ghosh_spillover_vaar")
            self.assertAlmostEqual(b["top_bottlenecks"][0]["spillover_value_added_loss_bil"], 50.96, places=2)
            self.assertEqual(len(b["cycle_scatter_points"]), 2)
            fig_bn_live = tab_industry.build_atlas_bottleneck_bar_fig(b)
            self.assertIsNotNone(fig_bn_live)
            self.assertIn("Ghosh 外溢 VAaR", fig_bn_live.layout.title.text)

            x = atlas_client.run_supply_chain_xray(
                holdings=[
                    {"symbol": "NVDA", "weight": 50.0, "sec_type": "STK"},
                    {"symbol": "TSM", "weight": 50.0, "sec_type": "STK"},
                ],
                allow_sqlite_fallback=False,
            )
            self.assertTrue(x["executed"])
            self.assertEqual(x["source_mode"], "http_live")
            self.assertEqual(x["xray_data"]["hidden_chokepoints"][0]["node_id"], "COMP_ASML")
            # CHIPS_ACT_BENEFICIARY 不應被誤列為風險標記，只有 NVDA 觸發景氣陷阱/EXPORT_CONTROLLED
            flagged_ids = [f["node_id"] for f in x["xray_data"]["holding_risk_flags"]]
            self.assertEqual(flagged_ids, ["COMP_NVIDIA"])

    def test_http_live_health_contract_healthy_and_unhealthy_degradation(self):
        """回歸測試：驗證 Atlas 真實 /api/v1/health 回傳 status='healthy' 時走 http_live，異常狀態才降級。"""
        def _make_fake_http(health_payload):
            def fake_http(base_url, path, method="GET", payload=None, timeout=2.5):
                if path == "/api/v1/health":
                    return health_payload
                if path.startswith("/api/v1/valuation/radar"):
                    return {
                        "status": "success",
                        "summary": {"pure_play_count": 82, "as_of_date": "2026-12-19T10:00:00Z"},
                        "data": [
                            {
                                "node_id": "COMP_TSMC",
                                "name_zh": "台灣積體電路 (TSMC)",
                                "ticker": "2330.TW",
                                "layer_id": 4,
                                "headquarters_country": "TW",
                                "entity_scope": "CONSOLIDATED",
                                "valuation_scope": "STANDALONE_EQUITY",
                                "market_cap_usd_bil": 900.0,
                                "cyclical_peak_trap": False,
                                "trailing_pe": 22.0,
                                "forward_pe": 18.5,
                                "price_52w_position_pct": 68.0,
                                "effective_operating_margin_pct": 45.0,
                                "through_the_cycle_om_pct": 42.0,
                                "spillover_value_added_loss_bil": 50.96,
                                "geopolitical_status": "CHIPS_ACT_BENEFICIARY",
                            }
                        ],
                    }
                if path.startswith("/api/v1/simulate/systemic-risk"):
                    return {
                        "status": "success",
                        "data": [
                            {
                                "node_id": "COMP_TSMC",
                                "name_zh": "台灣積體電路 (TSMC)",
                                "layer_id": 4,
                                "downstream_affected_count": 62,
                                "spillover_value_added_loss_bil": 50.96,
                                "systemic_value_added_loss_bil": 59.12,
                                "ghosh_linear_multiplier": 6.45,
                            }
                        ],
                    }
                if path == "/api/v1/restrictions":
                    return {"status": "success", "data": []}
                return None
            return fake_http

        # 1. 真實 Atlas /api/v1/health 契約：status="healthy" + database.status="ok" -> 必須保持 http_live，不可降級
        real_contract_health = {
            "status": "healthy",
            "service": "Tech Supply Chain Atlas API",
            "version": "2.0.0",
            "database": {"status": "ok", "nodes": 109, "edges": 404},
        }
        with patch("modules.atlas_client._http_json_request", side_effect=_make_fake_http(real_contract_health)):
            b_live = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )
        self.assertTrue(b_live["available"])
        self.assertEqual(b_live["source_mode"], "http_live")
        self.assertEqual(b_live["universe_stats"]["total_nodes"], 109)
        self.assertEqual(b_live["universe_stats"]["total_edges"], 404)

        # 2. 服務回報 status="unhealthy" -> 必須乾淨降級至 sqlite_readonly_fallback
        unhealthy_payload = {
            "status": "unhealthy",
            "service": "Tech Supply Chain Atlas API",
            "version": "2.0.0",
            "database": {"status": "ok", "nodes": 109, "edges": 404},
        }
        with patch("modules.atlas_client._http_json_request", side_effect=_make_fake_http(unhealthy_payload)):
            b_deg = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )
        self.assertTrue(b_deg["available"])
        self.assertEqual(b_deg["source_mode"], "sqlite_readonly_fallback")

        # 3. 頂層 healthy 但 database.status 異常 -> 同樣乾淨降級
        db_bad_payload = {
            "status": "healthy",
            "service": "Tech Supply Chain Atlas API",
            "version": "2.0.0",
            "database": {"status": "error", "nodes": 0, "edges": 0},
        }
        with patch("modules.atlas_client._http_json_request", side_effect=_make_fake_http(db_bad_payload)):
            b_db_deg = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )
        self.assertTrue(b_db_deg["available"])
        self.assertEqual(b_db_deg["source_mode"], "sqlite_readonly_fallback")

    def test_tw_pcb_bare_aliases_and_us_networking_power_tickers_resolve(self):
        """驗證台股 AI 伺服器 CCL/PCB 裸碼別名 (2383/2368) 與美股網通/電力新節點 (ANET/GEV) 精確映射。"""
        catalog = {
            "COMP_EMC": {
                "node_id": "COMP_EMC",
                "name_zh": "台光電 (Elite Material)",
                "ticker": "2383.TW",
                "headquarters_country": "TW",
                "entity_scope": "CONSOLIDATED",
            },
            "COMP_GCE": {
                "node_id": "COMP_GCE",
                "name_zh": "金像電 (Gold Circuit)",
                "ticker": "2368.TW",
                "headquarters_country": "TW",
                "entity_scope": "CONSOLIDATED",
            },
            "COMP_ARISTA": {
                "node_id": "COMP_ARISTA",
                "name_zh": "阿里斯塔網路 (Arista Networks)",
                "ticker": "ANET",
                "headquarters_country": "US",
                "entity_scope": "CONSOLIDATED",
            },
            "COMP_GE_VERNOVA": {
                "node_id": "COMP_GE_VERNOVA",
                "name_zh": "奇異維諾瓦 (GE Vernova)",
                "ticker": "GEV",
                "headquarters_country": "US",
                "entity_scope": "CONSOLIDATED",
            },
        }
        holdings = [
            {"symbol": "2383", "weight": 25.0, "sec_type": "STK"},
            {"symbol": "2368", "weight": 25.0, "sec_type": "STK"},
            {"symbol": "ANET", "weight": 25.0, "sec_type": "STK"},
            {"symbol": "GEV", "weight": 25.0, "sec_type": "STK"},
        ]
        res = atlas_client.map_holdings_to_atlas_nodes(holdings, catalog)

        self.assertAlmostEqual(res["covered_pct"], 100.0, places=2)
        self.assertEqual(res["unmatched_equities"], [])
        by_node = {h["node_id"]: h for h in res["mapped_holdings"]}
        self.assertEqual(
            set(by_node.keys()),
            {"COMP_EMC", "COMP_GCE", "COMP_ARISTA", "COMP_GE_VERNOVA"},
        )
        self.assertEqual(by_node["COMP_EMC"]["source_symbols"], ["2383"])
        self.assertEqual(by_node["COMP_GCE"]["source_symbols"], ["2368"])
        self.assertEqual(by_node["COMP_ARISTA"]["source_symbols"], ["ANET"])
        self.assertEqual(by_node["COMP_GE_VERNOVA"]["source_symbols"], ["GEV"])
        self.assertIn("2383 → COMP_EMC (2383.TW)", res["mapping_notes"])
        self.assertIn("2368 → COMP_GCE (2368.TW)", res["mapping_notes"])

    def test_complete_offline_graceful_degradation(self):
        with patch("modules.atlas_client._http_json_request", return_value=None):
            b = atlas_client.fetch_supply_chain_briefing(
                db_path=os.path.join(self._tmpdir.name, "nonexistent.db"),
                allow_sqlite_fallback=True,
            )
        self.assertFalse(b["available"])
        self.assertEqual(b["source_mode"], "offline")
        md = atlas_client.format_briefing_markdown(b)
        self.assertIn("離線", md)

    def test_industry_engine_report_embeds_supply_chain_and_isolates_errors(self):
        fake_df = pd.DataFrame(
            [
                {"代碼": "XLK", "名稱": "資訊科技", "最新價格 ($)": 220.0, "1M 報酬 (%)": 5.2, "相對 Alpha (%)": 3.1, "14D RSI": 62.0, "價格估值狀態": "健康趨勢"},
                {"代碼": "XLE", "名稱": "能源", "最新價格 ($)": 90.0, "1M 報酬 (%)": -1.5, "相對 Alpha (%)": -3.6, "14D RSI": 41.0, "價格估值狀態": "健康趨勢"},
                {"代碼": "SPY", "名稱": "SPY", "最新價格 ($)": 600.0, "1M 報酬 (%)": 2.1, "相對 Alpha (%)": 0.0, "14D RSI": 55.0, "價格估值狀態": "健康趨勢"},
            ]
        )

        # 正常注入情境（使用合成 SQLite）
        with patch.object(industry_engine, "scan_industry_and_prices", return_value=fake_df), \
             patch("modules.atlas_client._http_json_request", return_value=None), \
             patch.object(
                 industry_engine,
                 "fetch_supply_chain_briefing",
                 side_effect=lambda: atlas_client.fetch_supply_chain_briefing(
                     db_path=self.mock_db_path, allow_sqlite_fallback=True
                 ),
             ):
            res = industry_engine.update_and_generate_industry_report(persist_db=False)
        self.assertTrue(res["success"])
        self.assertIn("全球半導體與 AI 供應鏈瓶頸與景氣位階摘要", res["report_markdown"])
        self.assertIn("CYCLICAL_PEAK_TRAP", res["report_markdown"])
        self.assertIn("供應鏈景氣高點陷阱警示: 2 檔", res["summary"])

        # 異常隔離保護：即使 Atlas 拋出未預期例外，產業研報仍必須正常產出
        with patch.object(industry_engine, "scan_industry_and_prices", return_value=fake_df), \
             patch.object(industry_engine, "fetch_supply_chain_briefing", side_effect=RuntimeError("boom")):
            res_err = industry_engine.update_and_generate_industry_report(persist_db=False)
        self.assertTrue(res_err["success"])
        self.assertIn("每日產業動態與標的價格雙軸研報", res_err["report_markdown"])

    @unittest.skipUnless(
        os.path.isfile(atlas_client.DEFAULT_ATLAS_DB_PATH),
        "Local Tech_Supply_Chain_Atlas/backend/atlas.db not present",
    )
    def test_live_local_atlas_db_readonly_smoke(self):
        with patch("modules.atlas_client._http_json_request", return_value=None):
            b = atlas_client.fetch_supply_chain_briefing(allow_sqlite_fallback=True)
        self.assertTrue(b["available"])
        self.assertGreaterEqual(b["universe_stats"]["total_nodes"], 100)
        self.assertGreaterEqual(b["universe_stats"]["total_edges"], 350)
        self.assertGreaterEqual(b["universe_stats"]["restrictions_count"], 30)
        self.assertTrue(any(t["node_id"] == "COMP_NVIDIA" for t in b["cyclical_peak_traps"]))
        self.assertGreaterEqual(len(b["cycle_scatter_points"]), 70)
        self.assertIsNotNone(tab_industry.build_atlas_cycle_scatter_fig(b))
        self.assertIsNotNone(tab_industry.build_atlas_bottleneck_bar_fig(b))

        # 驗證真實本機 atlas.db 目錄可正確解析 2383 / 2368 別名與 ANET / GEV 等新節點
        real_catalog = atlas_client._load_node_catalog_from_sqlite(atlas_client.DEFAULT_ATLAS_DB_PATH)
        mapped = atlas_client.map_holdings_to_atlas_nodes(
            [
                {"symbol": "2383", "weight": 25.0, "sec_type": "STK"},
                {"symbol": "2368", "weight": 25.0, "sec_type": "STK"},
                {"symbol": "ANET", "weight": 25.0, "sec_type": "STK"},
                {"symbol": "GEV", "weight": 25.0, "sec_type": "STK"},
            ],
            real_catalog,
        )
        self.assertAlmostEqual(mapped["covered_pct"], 100.0, places=2)
        self.assertEqual(
            {h["node_id"] for h in mapped["mapped_holdings"]},
            {"COMP_EMC", "COMP_GCE", "COMP_ARISTA", "COMP_GE_VERNOVA"},
        )

    def test_http_live_one_shot_briefing_phase6_cycle_and_llm_guardrail(self):
        """驗證 Phase 5/6 快速 1-shot /api/v1/briefing 路徑、季報拐點分類與 LLM 防呆鐵律 #4。"""
        called_paths = []

        def fake_http(base_url, path, method="GET", payload=None, timeout=2.5):
            called_paths.append(path)
            if path == "/api/v1/health":
                return {
                    "status": "healthy",
                    "service": "Tech Supply Chain Atlas API",
                    "version": "2.0.0",
                    "database": {"status": "ok", "nodes": 109, "edges": 404},
                }
            if path.startswith("/api/v1/briefing"):
                return {
                    "status": "success",
                    "data": {
                        "as_of_date": "2026-12-22",
                        "fetched_at_latest": "2026-12-22T08:00:00Z",
                        "margin_basis": "ttm",
                        "universe_stats": {
                            "total_nodes": 109,
                            "total_edges": 404,
                            "pure_play_count": 82,
                            "cyclical_trap_standalone_count": 2,
                            "cyclical_trap_parent_count": 1,
                            "export_controlled_nodes_count": 12,
                            "entity_list_nodes_count": 4,
                            "restrictions_count": 35,
                            "cycle_phase_counts": {
                                "PEAK_ROLLOVER_ALERT": 11,
                                "INVENTORY_BUILD_WATCH": 5,
                                "LATE_CYCLE_EXPANSION": 10,
                                "TROUGH_DESTOCKING": 12,
                                "HEALTHY_UPCYCLE": 44,
                                "NEUTRAL_STABLE": 13,
                                "INSUFFICIENT_QUARTERLY_DATA": 14,
                            },
                        },
                        "top_bottlenecks": [
                            {
                                "rank": 1,
                                "node_id": "COMP_TSMC",
                                "name_zh": "台灣積體電路 (TSMC)",
                                "ticker": "2330.TW",
                                "layer_id": 4,
                                "spillover_value_added_loss_bil": 52.4,
                                "systemic_value_added_loss_bil": 61.8,
                                "downstream_affected_count": 64,
                                "ghosh_linear_multiplier": 6.51,
                            }
                        ],
                        "cyclical_peak_traps": [
                            {
                                "node_id": "COMP_MICRON",
                                "name_zh": "美光科技 (Micron)",
                                "ticker": "MU",
                                "market_cap_usd_bil": 130.0,
                                "operating_margin_pct": 42.5,
                                "through_the_cycle_om_pct": 17.8,
                                "forward_pe": 7.2,
                                "trailing_pe": 10.4,
                                "price_52w_position_pct": 88.0,
                                "cycle_phase": "LATE_CYCLE_EXPANSION",
                                "om_qoq_bps": 240.0,
                                "gm_qoq_bps": 180.0,
                                "dio_qoq_delta_days": -4.5,
                                "inventory_rev_divergence_pp": -6.2,
                                "cycle_signal_note": "高檔毛利持續擴張且去化加速",
                                "spillover_value_added_loss_bil": 12.1,
                            },
                            {
                                "node_id": "COMP_CRACK_CO",
                                "name_zh": "反轉測試廠 (CrackCo)",
                                "ticker": "CRCK",
                                "market_cap_usd_bil": 45.0,
                                "operating_margin_pct": 31.0,
                                "through_the_cycle_om_pct": 18.0,
                                "forward_pe": 11.0,
                                "trailing_pe": 12.5,
                                "price_52w_position_pct": 76.0,
                                "cycle_phase": "PEAK_ROLLOVER_ALERT",
                                "om_qoq_bps": -310.0,
                                "gm_qoq_bps": -220.0,
                                "dio_qoq_delta_days": 11.4,
                                "inventory_rev_divergence_pp": 14.8,
                                "cycle_signal_note": "營益率下滑且 DIO 跳升",
                                "spillover_value_added_loss_bil": 3.4,
                            },
                        ],
                        "peak_rollover_alerts": [
                            {
                                "node_id": "COMP_CRACK_CO",
                                "name_zh": "反轉測試廠 (CrackCo)",
                                "ticker": "CRCK",
                                "market_cap_usd_bil": 45.0,
                                "cycle_phase": "PEAK_ROLLOVER_ALERT",
                                "om_qoq_bps": -310.0,
                                "gm_qoq_bps": -220.0,
                                "dio_qoq_delta_days": 11.4,
                                "inventory_rev_divergence_pp": 14.8,
                                "cycle_signal_note": "營益率下滑且 DIO 跳升",
                            }
                        ],
                        "trough_destocking_candidates": [
                            {
                                "node_id": "COMP_DESTOCK_CO",
                                "name_zh": "築底去庫存廠 (DestockCo)",
                                "ticker": "DSTK",
                                "market_cap_usd_bil": 28.0,
                                "cycle_phase": "TROUGH_DESTOCKING",
                                "om_qoq_bps": 145.0,
                                "gm_qoq_bps": 95.0,
                                "dio_qoq_delta_days": -16.2,
                                "inventory_rev_divergence_pp": -11.5,
                                "cycle_signal_note": "低谷庫存快速去化、利潤率回升",
                            }
                        ],
                        "valuation_extremes": {
                            "high_52w": [
                                {
                                    "node_id": "COMP_MICRON",
                                    "name_zh": "美光科技 (Micron)",
                                    "ticker": "MU",
                                    "price_52w_position_pct": 88.0,
                                    "forward_pe": 7.2,
                                    "cyclical_peak_trap": True,
                                }
                            ],
                            "low_52w": [
                                {
                                    "node_id": "COMP_DESTOCK_CO",
                                    "name_zh": "築底去庫存廠 (DestockCo)",
                                    "ticker": "DSTK",
                                    "price_52w_position_pct": 18.5,
                                    "forward_pe": 19.0,
                                    "cyclical_peak_trap": False,
                                }
                            ],
                        },
                        "restrictions_summary": {
                            "total_count": 35,
                            "by_corridor": [
                                {"corridor": "US->CN", "regulating_country": "US", "target_country": "CN", "count": 24},
                                {"corridor": "NL->CN", "regulating_country": "NL", "target_country": "CN", "count": 6},
                            ],
                            "top_restricted_nodes": [
                                {
                                    "node_id": "COMP_NVIDIA",
                                    "name_zh": "輝達 (NVIDIA)",
                                    "restriction_count": 5,
                                    "latest_effective_date": "2024-12-02",
                                    "rule_names": ["BIS AI Export Control"],
                                }
                            ],
                        },
                    },
                }
            if path == "/api/v1/valuation/radar?pure_play_only=true":
                return {
                    "status": "success",
                    "summary": {"pure_play_count": 82, "as_of_date": "2026-12-22"},
                    "data": [
                        {
                            "node_id": "COMP_MICRON",
                            "name_zh": "美光科技 (Micron)",
                            "ticker": "MU",
                            "subsector_name_zh": "DRAM / HBM 記憶體",
                            "valuation_scope": "STANDALONE_EQUITY",
                            "market_cap_usd_bil": 130.0,
                            "price_52w_position_pct": 88.0,
                            "effective_operating_margin_pct": 42.5,
                            "through_the_cycle_om_pct": 17.8,
                            "trailing_pe": 10.4,
                            "forward_pe": 7.2,
                            "cyclical_peak_trap": True,
                            "geopolitical_status": "CHIPS_ACT_BENEFICIARY",
                            "cycle_phase": "LATE_CYCLE_EXPANSION",
                        },
                        {
                            "node_id": "COMP_CRACK_CO",
                            "name_zh": "反轉測試廠 (CrackCo)",
                            "ticker": "CRCK",
                            "subsector_name_zh": "成熟製程代工",
                            "valuation_scope": "STANDALONE_EQUITY",
                            "market_cap_usd_bil": 45.0,
                            "price_52w_position_pct": 76.0,
                            "effective_operating_margin_pct": 31.0,
                            "through_the_cycle_om_pct": 18.0,
                            "trailing_pe": 12.5,
                            "forward_pe": 11.0,
                            "cyclical_peak_trap": True,
                            "geopolitical_status": "CLEAN",
                            "cycle_phase": "PEAK_ROLLOVER_ALERT",
                        },
                    ],
                }
            return None

        with patch("modules.atlas_client._http_json_request", side_effect=fake_http):
            b = atlas_client.fetch_supply_chain_briefing(allow_sqlite_fallback=False)

        self.assertTrue(b["available"])
        self.assertEqual(b["source_mode"], "http_live")
        # 驗證走 1-shot /api/v1/briefing + pure_play radar，不再額外呼叫 /systemic-risk 或 /restrictions
        self.assertFalse(any(p.startswith("/api/v1/simulate/systemic-risk") for p in called_paths))
        self.assertFalse(any(p == "/api/v1/restrictions" for p in called_paths))

        # 驗證 Phase 6 計數與清單
        phase_counts = b["universe_stats"]["cycle_phase_counts"]
        self.assertEqual(phase_counts["PEAK_ROLLOVER_ALERT"], 11)
        self.assertEqual(phase_counts["LATE_CYCLE_EXPANSION"], 10)
        self.assertEqual(phase_counts["TROUGH_DESTOCKING"], 12)
        self.assertEqual(len(phase_counts), 7)
        self.assertEqual(b["peak_rollover_alerts"][0]["node_id"], "COMP_CRACK_CO")
        self.assertEqual(b["trough_destocking_candidates"][0]["node_id"], "COMP_DESTOCK_CO")
        self.assertEqual(b["restrictions_summary"]["by_corridor"]["US→CN"], 24)
        self.assertEqual(b["top_bottlenecks"][0]["metric_type"], "ghosh_spillover_vaar")
        self.assertEqual(len(b["cycle_scatter_points"]), 2)

        # 驗證 Markdown 清楚區分「高檔擴張(仍緊)」與「見頂反轉警戒」並顯示 ΔOM / ΔDIO 與拐點摘要
        md = atlas_client.format_briefing_markdown(b)
        self.assertIn("高檔擴張(仍緊)", md)
        self.assertIn("LATE_CYCLE_EXPANSION", md)
        self.assertIn("ΔOM +240bps", md)
        self.assertIn("ΔDIO -4.5d", md)
        self.assertIn("見頂反轉警戒", md)
        self.assertIn("PEAK_ROLLOVER_ALERT", md)
        self.assertIn("ΔOM -310bps", md)
        self.assertIn("季報基本面拐點摘要", md)
        self.assertIn("見頂反轉警戒 Top 5", md)
        self.assertIn("低谷去庫存築底 Top 5", md)
        self.assertIn("US→CN `24` 條", md)

        # 驗證 LLM 提示鐵律 #4 禁止混淆 LATE_CYCLE_EXPANSION 與 PEAK_ROLLOVER_ALERT
        prompt_block = atlas_client.format_briefing_for_llm_prompt(b)
        self.assertIn("4. 嚴禁混淆動態季報景氣階段", prompt_block)
        self.assertIn("LATE_CYCLE_EXPANSION", prompt_block)
        self.assertIn("PEAK_ROLLOVER_ALERT", prompt_block)

    @unittest.skipUnless(
        os.path.isfile(atlas_client.DEFAULT_ATLAS_DB_PATH),
        "Local Tech_Supply_Chain_Atlas/backend/atlas.db not present",
    )
    def test_live_local_atlas_db_phase6_cycle_phase_readonly(self):
        """驗證 SQLite mode=ro 降級模式可乾淨讀取真實本機 atlas.db 之 Phase 6 季報 cycle_phase 欄位。"""
        with patch("modules.atlas_client._http_json_request", return_value=None):
            b = atlas_client.fetch_supply_chain_briefing(allow_sqlite_fallback=True)
        self.assertTrue(b["available"])
        self.assertEqual(b["source_mode"], "sqlite_readonly_fallback")
        counts = b["universe_stats"]["cycle_phase_counts"]
        self.assertEqual(set(counts.keys()), set(atlas_client.CYCLE_PHASE_PRIORITY))
        self.assertEqual(sum(counts.values()), b["universe_stats"]["total_nodes"])
        self.assertGreater(counts["PEAK_ROLLOVER_ALERT"], 0)
        self.assertGreater(counts["TROUGH_DESTOCKING"], 0)
        self.assertGreater(len(b["peak_rollover_alerts"]), 0)
        self.assertLessEqual(len(b["peak_rollover_alerts"]), 5)
        self.assertGreater(len(b["trough_destocking_candidates"]), 0)
        self.assertLessEqual(len(b["trough_destocking_candidates"]), 5)
        for trap in b["cyclical_peak_traps"]:
            self.assertIn(trap["cycle_phase"], atlas_client.CYCLE_PHASE_ZH)

    def test_resolve_tickers_via_atlas_http_live_and_offline_fallback(self):
        """驗證 resolve_tickers_via_atlas 於 HTTP Live、SQLite 離線降級與完全離線三情境之行為。"""
        def fake_resolve_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path.startswith("/api/v1/resolve-ticker?symbols="):
                return {
                    "status": "success",
                    "data": {
                        "items": [
                            {
                                "input_symbol": "TSM",
                                "normalized_symbol": "TSM",
                                "resolution_status": "MAPPED",
                                "node_id": "COMP_TSMC",
                                "name_zh": "台灣積體電路 (TSMC)",
                                "canonical_ticker": "2330.TW",
                                "mapping_note": "US NYSE ADR mapped to TSMC (2330.TW)",
                            },
                            {
                                "input_symbol": "/MES",
                                "normalized_symbol": "/MES",
                                "resolution_status": "EXCLUDED_MACRO",
                                "node_id": None,
                                "mapping_note": "Excluded macro futures",
                            },
                            {
                                "input_symbol": "COST",
                                "normalized_symbol": "COST",
                                "resolution_status": "UNMATCHED",
                                "node_id": None,
                                "mapping_note": "Not found",
                            },
                        ],
                        "summary": {
                            "total_requested": 3,
                            "mapped_count": 1,
                            "excluded_macro_count": 1,
                            "unmatched_count": 1,
                            "eligible_equity_count": 2,
                            "coverage_pct": 50.0,
                        },
                    },
                }
            return None

        # 1. HTTP Live
        with patch("modules.atlas_client._http_json_request", side_effect=fake_resolve_http):
            res_live = atlas_client.resolve_tickers_via_atlas("TSM, /MES, COST")
        self.assertTrue(res_live["available"])
        self.assertEqual(res_live["source_mode"], "http_live")
        self.assertEqual(res_live["mapped_by_symbol"], {"TSM": "COMP_TSMC"})
        self.assertEqual(res_live["summary"]["excluded_macro_count"], 1)

        # 2. HTTP 離線 -> SQLite mode=ro 降級
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_fb = atlas_client.resolve_tickers_via_atlas(
                ["TSM", "AAPL", "/MES", "TLT", "COST"],
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )
        self.assertTrue(res_fb["available"])
        self.assertEqual(res_fb["source_mode"], "sqlite_readonly_fallback")
        self.assertEqual(res_fb["mapped_by_symbol"], {"TSM": "COMP_TSMC", "AAPL": "COMP_APPLE"})
        self.assertEqual(res_fb["summary"]["excluded_macro_count"], 2)
        self.assertEqual(res_fb["summary"]["unmatched_count"], 1)

        # 3. 完全離線
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_off = atlas_client.resolve_tickers_via_atlas(
                ["TSM"],
                db_path=os.path.join(self._tmpdir.name, "missing.db"),
                allow_sqlite_fallback=True,
            )
        self.assertFalse(res_off["available"])
        self.assertEqual(res_off["source_mode"], "offline")

    def test_run_price_shock_readonly_http_live_offline_and_pe_formatter(self):
        """驗證 run_price_shock_readonly (JPY/關稅 HTTP Live + 離線降級) 與 tab_risk Implied P/E 格式化。"""
        captured_payloads = []

        def fake_price_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path == "/api/v1/simulate/price-shock" and method == "POST":
                captured_payloads.append(payload)
                return {
                    "status": "success",
                    "data": {
                        "parameters": payload,
                        "summary": {
                            "affected_count": 32,
                            "downstream_affected_count": 30,
                            "max_propagation_depth": 4,
                            "total_downstream_ebit_impact_bil": -4.85,
                            "max_margin_compression_bps": -185.5,
                            "worst_hit_node_id": "COMP_TSMC",
                            "worst_hit_node_name_zh": "台灣積體電路 (TSMC)",
                            "spectral_radius_upper_bound": 0.4125,
                            "is_convergent": True,
                            "methodology_note": "Leontief 價格傳導測試說明",
                        },
                        "affected_nodes": [
                            {
                                "node_id": "COMP_APPLE_SILICON",
                                "name_zh": "蘋果晶片部門 (內部)",
                                "ticker": "AAPL",
                                "layer_id": 6,
                                "entity_scope": "INTERNAL_DIVISION",
                                "gm_delta_bps": -250.0,
                                "om_delta_bps": -250.0,
                                "ebit_impact_bil": 0.0,
                                "pass_through_rate_pct": 100.0,
                                "valuation_rerating": {"pe_status": "INTERNAL_DIVISION_ISOLATED"},
                            },
                            {
                                "node_id": "COMP_TSMC",
                                "name_zh": "台灣積體電路 (TSMC)",
                                "ticker": "2330.TW",
                                "layer_id": 4,
                                "entity_scope": "CONSOLIDATED",
                                "gm_delta_bps": -185.5,
                                "om_delta_bps": -175.0,
                                "ebit_impact_bil": -1.62,
                                "pass_through_rate_pct": 75.0,
                                "valuation_rerating": {
                                    "pe_status": "VALID",
                                    "pe_rerating_scope": "STANDALONE_PURE_PLAY",
                                    "base_pe": 18.5,
                                    "implied_post_shock_pe": 19.3,
                                    "pe_delta_x": 0.8,
                                },
                            },
                            {
                                "node_id": "COMP_LOW_MARGIN",
                                "name_zh": "薄利封測廠 (LowMargin)",
                                "ticker": "LOWM",
                                "layer_id": 5,
                                "entity_scope": "CONSOLIDATED",
                                "gm_delta_bps": -140.0,
                                "om_delta_bps": -135.0,
                                "ebit_impact_bil": -0.45,
                                "pass_through_rate_pct": 35.0,
                                "valuation_rerating": {
                                    "pe_status": "TURNED_NEGATIVE_NM",
                                    "pe_rerating_scope": "STANDALONE_PURE_PLAY",
                                    "base_pe": 25.0,
                                    "implied_post_shock_pe": None,
                                    "pe_delta_x": None,
                                },
                            },
                        ],
                    },
                }
            return None

        # 1. JPY 拆倉情境 HTTP Live
        with patch("modules.atlas_client._http_json_request", side_effect=fake_price_http):
            res_jpy = atlas_client.run_price_shock_readonly("jpy_carry_unwind_15pct")
            res_tar = atlas_client.run_price_shock_readonly("us_tariff_tw_semi_25pct")

        self.assertTrue(res_jpy["available"])
        self.assertEqual(res_jpy["source_mode"], "http_live")
        self.assertEqual(res_jpy["scenario_key"], "jpy_carry_unwind_15pct")
        self.assertEqual(captured_payloads[0]["shock_mode"], "fx_appreciation")
        self.assertEqual(captured_payloads[0]["appreciating_currency_countries"], ["JP"])
        self.assertAlmostEqual(captured_payloads[0]["fx_appreciation_pct"], 15.0)
        self.assertAlmostEqual(captured_payloads[0]["fx_hedge_ratio"], 0.30)

        self.assertEqual(captured_payloads[1]["shock_mode"], "bilateral_tariff")
        self.assertEqual(captured_payloads[1]["origin_countries"], ["TW"])
        self.assertEqual(captured_payloads[1]["destination_countries"], ["US"])
        self.assertAlmostEqual(captured_payloads[1]["tariff_rate_pct"], 25.0)

        # INTERNAL_DIVISION 必須被過濾掉，僅保留非內部部門
        affected_ids = [n["node_id"] for n in res_jpy["top_affected"]]
        self.assertEqual(affected_ids, ["COMP_TSMC", "COMP_LOW_MARGIN"])
        self.assertAlmostEqual(res_jpy["top_affected"][0]["pass_through_rate"], 75.0)
        self.assertEqual(res_jpy["top_affected"][0]["valuation_rerating"]["pe_status"], "VALID")
        self.assertEqual(res_jpy["top_affected"][1]["valuation_rerating"]["pe_status"], "TURNED_NEGATIVE_NM")

        # 驗證 tab_risk Implied P/E 格式化輔助函式
        pe_valid, sc_valid = tab_risk._format_implied_pe_cell(res_jpy["top_affected"][0]["valuation_rerating"])
        self.assertEqual(pe_valid, "18.5x → 19.3x (+0.8x)")
        self.assertEqual(sc_valid, "純業務獨立股權")
        pe_nm, _ = tab_risk._format_implied_pe_cell(res_jpy["top_affected"][1]["valuation_rerating"])
        self.assertEqual(pe_nm, "轉虧 N/M")
        pe_near, _ = tab_risk._format_implied_pe_cell({"pe_status": "NEAR_ZERO_EARNINGS_NM", "pe_rerating_scope": "PARENT_CONSOLIDATED_DILUTED"})
        self.assertEqual(pe_near, "近零盈餘 N/M")

        # 2. HTTP 離線降級（絕不拋出例外）
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_off = atlas_client.run_price_shock_readonly("jpy_carry_unwind_15pct")
        self.assertFalse(res_off["available"])
        self.assertEqual(res_off["source_mode"], "offline")
        self.assertEqual(res_off["top_affected"], [])

        # 3. 未知情境鍵值優雅降級
        res_unknown = atlas_client.run_price_shock_readonly("nonexistent_scenario")
        self.assertFalse(res_unknown["available"])
        self.assertEqual(res_unknown["top_affected"], [])

    def test_http_json_request_catches_http_client_exceptions(self):
        """P1-3 回歸測試：驗證 _http_json_request 捕獲 http.client.HTTPException 子類別，絕不向上拋出。"""
        for exc in (
            http.client.RemoteDisconnected("peer closed without response"),
            http.client.IncompleteRead(b"partial-json"),
            http.client.BadStatusLine("HTTP/1.1 BROKEN"),
            http.client.HTTPException("generic http protocol error"),
        ):
            with patch("modules.atlas_client.url_request.urlopen", side_effect=exc):
                res = atlas_client._http_json_request("http://127.0.0.1:8000", "/api/v1/health")
            self.assertIsNone(res)

    def test_price_shock_readonly_log_to_db_false_and_dilution_fields(self):
        """P1-2 / P1-4 回歸測試：驗證唯讀情境預設 log_to_db=False、顯式 scenario_label 與稀釋旗標保留。"""
        # 1. 內建預設情境必須顯式帶 scenario_label 與 log_to_db=False
        for key, preset in atlas_client.BUILTIN_PRICE_SHOCK_SCENARIOS.items():
            payload = preset["payload"]
            self.assertIn("scenario_label", payload, f"{key} 缺少 scenario_label")
            self.assertTrue(bool(str(payload["scenario_label"]).strip()))
            self.assertIs(payload.get("log_to_db"), False, f"{key} 必須設 log_to_db=False")

        captured = []

        def fake_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path == "/api/v1/simulate/price-shock" and method == "POST":
                captured.append(dict(payload or {}))
                return {
                    "status": "success",
                    "data": {
                        "parameters": payload,
                        "summary": {
                            "downstream_affected_count": 2,
                            "max_propagation_depth": 2,
                            "total_downstream_ebit_impact_bil": -0.5,
                            "max_margin_compression_bps": -120.0,
                            "worst_hit_node_name_zh": "深虧測試廠",
                            "spectral_radius_upper_bound": 0.35,
                            "is_convergent": True,
                            "methodology_note": "唯讀 Leontief 測試備註",
                        },
                        "affected_nodes": [
                            {
                                "node_id": "COMP_DEEP_LOSS",
                                "name_zh": "深虧測試廠",
                                "ticker": "WOLF",
                                "layer_id": 2,
                                "entity_scope": "CONSOLIDATED",
                                "gm_delta_bps": -120.0,
                                "om_delta_bps": 35.4,
                                "ebit_impact_bil": -0.18,
                                "pass_through_rate_pct": 42.5,
                                "deep_loss_ratio_dilution": True,
                                "valuation_rerating": {
                                    "pe_status": "NEGATIVE_BASE_EARNINGS",
                                    "pe_rerating_scope": "STANDALONE_PURE_PLAY",
                                },
                            },
                            {
                                "node_id": "COMP_NORMAL",
                                "name_zh": "正常測試廠",
                                "ticker": "NORM",
                                "layer_id": 4,
                                "entity_scope": "CONSOLIDATED",
                                "gm_delta_bps": -80.0,
                                "om_delta_bps": -75.0,
                                "ebit_impact_bil": -0.32,
                                "pass_through_rate_pct": 60.0,
                                "deep_loss_ratio_dilution": False,
                                "valuation_rerating": {
                                    "pe_status": "VALID",
                                    "pe_rerating_scope": "STANDALONE_PURE_PLAY",
                                    "base_pe": 20.0,
                                    "implied_post_shock_pe": 21.2,
                                    "pe_delta_x": 1.2,
                                },
                            },
                        ],
                    },
                }
            return None

        with patch("modules.atlas_client._http_json_request", side_effect=fake_http):
            res_jpy = atlas_client.run_price_shock_readonly("jpy_carry_unwind_15pct")
            res_tar = atlas_client.run_price_shock_readonly("us_tariff_tw_semi_25pct")
            res_custom = atlas_client.run_price_shock_readonly(
                {
                    "shock_mode": "fx_appreciation",
                    "appreciating_currency_countries": ["TW"],
                    "fx_appreciation_pct": 10.0,
                }
            )

        self.assertEqual(len(captured), 3)
        for idx, sent in enumerate(captured):
            self.assertIs(sent.get("log_to_db"), False, f"payload[{idx}] 必須強制預設 log_to_db=False")
        self.assertTrue(captured[0].get("scenario_label"))
        self.assertTrue(captured[1].get("scenario_label"))

        self.assertTrue(res_jpy["available"])
        self.assertTrue(res_tar["available"])
        self.assertTrue(res_custom["available"])
        top0, top1 = res_jpy["top_affected"][0], res_jpy["top_affected"][1]
        self.assertAlmostEqual(top0["pass_through_rate_pct"], 42.5)
        self.assertAlmostEqual(top0["pass_through_rate"], 42.5)
        self.assertIs(top0["deep_loss_ratio_dilution"], True)
        self.assertAlmostEqual(top1["pass_through_rate_pct"], 60.0)
        self.assertAlmostEqual(top1["pass_through_rate"], 60.0)
        self.assertIs(top1["deep_loss_ratio_dilution"], False)

    def test_tab_risk_formatters_nan_inf_strings_convergence_and_dilution(self):
        """P1-3 / P1-4 回歸測試：驗證 _format_implied_pe_cell 異常數值防呆、收斂標籤與稀釋標註。"""
        bad_valid_cases = [
            {"pe_status": "VALID", "pe_rerating_scope": "STANDALONE_PURE_PLAY", "base_pe": float("nan"), "implied_post_shock_pe": 19.0, "pe_delta_x": 1.0},
            {"pe_status": "VALID", "pe_rerating_scope": "STANDALONE_PURE_PLAY", "base_pe": 18.0, "implied_post_shock_pe": float("inf"), "pe_delta_x": 1.0},
            {"pe_status": "VALID", "pe_rerating_scope": "STANDALONE_PURE_PLAY", "base_pe": 18.0, "implied_post_shock_pe": 19.0, "pe_delta_x": float("-inf")},
            {"pe_status": "VALID", "pe_rerating_scope": "STANDALONE_PURE_PLAY", "base_pe": "not-a-number", "implied_post_shock_pe": 19.0, "pe_delta_x": 1.0},
            {"pe_status": "VALID", "pe_rerating_scope": "STANDALONE_PURE_PLAY", "base_pe": None, "implied_post_shock_pe": 19.0, "pe_delta_x": 1.0},
            {"pe_status": "VALID", "pe_rerating_scope": "STANDALONE_PURE_PLAY", "base_pe": True, "implied_post_shock_pe": 19.0, "pe_delta_x": 1.0},
        ]
        for case in bad_valid_cases:
            pe_txt, sc_txt = tab_risk._format_implied_pe_cell(case)
            self.assertEqual(pe_txt, "N/A")
            self.assertEqual(sc_txt, "純業務獨立股權")

        # 收斂標籤嚴格區分 True / False / 缺失，不可預設為收斂
        self.assertIn("收斂", tab_risk._format_convergence_label(True))
        self.assertIn("發散", tab_risk._format_convergence_label(False))
        self.assertEqual(tab_risk._format_convergence_label(None), "N/A")
        self.assertEqual(tab_risk._format_convergence_label("true"), "N/A")

        # 營益 Δbps 與深度虧損分母稀釋標註
        self.assertEqual(tab_risk._format_om_delta_cell(-175.0, False), "-175.0")
        self.assertEqual(tab_risk._format_om_delta_cell(35.4, True), "+35.4 (虧損分母稀釋)")
        self.assertEqual(tab_risk._format_om_delta_cell(float("nan"), True), "N/A (虧損分母稀釋)")
        self.assertEqual(tab_risk._format_om_delta_cell(None, False), "N/A")

    def test_tab_industry_quarterly_cycle_data_gate(self):
        """P1-1 回歸測試：舊版無 Phase 6 欄位 DB 不可顯示 4 張全為 0 家的誤導卡片。"""
        legacy_counts = {
            "PEAK_ROLLOVER_ALERT": 0,
            "INVENTORY_BUILD_WATCH": 0,
            "LATE_CYCLE_EXPANSION": 0,
            "TROUGH_DESTOCKING": 0,
            "HEALTHY_UPCYCLE": 0,
            "NEUTRAL_STABLE": 0,
            "INSUFFICIENT_QUARTERLY_DATA": 9,
        }
        self.assertFalse(tab_industry._has_quarterly_cycle_data(legacy_counts))
        self.assertFalse(tab_industry._has_quarterly_cycle_data({}))
        self.assertTrue(
            tab_industry._has_quarterly_cycle_data(
                {"INSUFFICIENT_QUARTERLY_DATA": 14, "PEAK_ROLLOVER_ALERT": 1}
            )
        )

        # 確認不含 Phase 6 欄位的 mock_db 離線簡報會被 gate 擋下
        with patch("modules.atlas_client._http_json_request", return_value=None):
            b_legacy = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path, allow_sqlite_fallback=True
            )
        self.assertFalse(
            tab_industry._has_quarterly_cycle_data(
                b_legacy["universe_stats"]["cycle_phase_counts"]
            )
        )

    def test_offline_macro_exclusion_parity_and_bare_tw_code_resolution(self):
        """P1-5 回歸測試：驗證離線總經排除規則 (^VIX/GC=F/JPY=X/SMH/SOXX/BIL/SGOV/0050.TW) 與 4 碼台股自動對應 (3037/6488)。"""
        for macro_sym in ("SMH", "SOXX", "BIL", "SGOV", "0050.TW", "0050", "^VIX", "^GSPC", "GC=F", "JPY=X", "/MES"):
            self.assertTrue(
                atlas_client.is_non_supply_chain_macro_asset(macro_sym, "STK"),
                f"{macro_sym} 應被排除為總經/ETF 資產",
            )
        self.assertFalse(atlas_client.is_non_supply_chain_macro_asset("3037", "STK"))
        self.assertFalse(atlas_client.is_non_supply_chain_macro_asset("6488", "STK"))

        # 於測試 SQLite 加入不在手寫別名表中的台股 .TW (3037.TW) 與 .TWO (6488.TWO)
        conn = sqlite3.connect(self.mock_db_path)
        conn.execute(
            """
            INSERT INTO companies VALUES (
                10, 'COMP_UNIMICRON', '3037.TW', 'TWSE', '欣興電子 (Unimicron)', 'Unimicron', 'TW',
                10.0, 4.0, 20.0, 12.0, NULL, NULL, 22.0, 14.0, 18.0, 15.0, 8.0, 50.0,
                'CONSOLIDATED', 'STANDALONE_EQUITY', 0, 'CLEAN', '2026-12-22T00:00:00Z'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO companies VALUES (
                11, 'COMP_GLOBALWAFERS', '6488.TWO', 'TPEX', '環球晶 (GlobalWafers)', 'GlobalWafers', 'TW',
                7.0, 2.5, 35.0, 25.0, NULL, NULL, 36.0, 26.0, 20.0, 17.0, 9.0, 45.0,
                'CONSOLIDATED', 'STANDALONE_EQUITY', 0, 'CLEAN', '2026-12-22T00:00:00Z'
            )
            """
        )
        conn.execute(
            "INSERT INTO nodes VALUES ('COMP_UNIMICRON', 'COMPANY', '欣興電子 (Unimicron)', 'Unimicron', 5, 1, 10)"
        )
        conn.execute(
            "INSERT INTO nodes VALUES ('COMP_GLOBALWAFERS', 'COMPANY', '環球晶 (GlobalWafers)', 'GlobalWafers', 2, 1, 11)"
        )
        conn.commit()
        conn.close()

        with patch("modules.atlas_client._http_json_request", return_value=None):
            res = atlas_client.resolve_tickers_via_atlas(
                ["SMH", "SOXX", "BIL", "SGOV", "0050.TW", "^VIX", "GC=F", "JPY=X", "3037", "6488", "COST"],
                db_path=self.mock_db_path,
                allow_sqlite_fallback=True,
            )

        self.assertTrue(res["available"])
        self.assertEqual(res["source_mode"], "sqlite_readonly_fallback")
        by_sym = {it["normalized_symbol"]: it for it in res["items"]}

        for ex_sym in ("SMH", "SOXX", "BIL", "SGOV", "0050.TW", "^VIX", "GC=F", "JPY=X"):
            self.assertEqual(by_sym[ex_sym]["resolution_status"], "EXCLUDED_MACRO", f"{ex_sym} 應為 EXCLUDED_MACRO")

        self.assertEqual(by_sym["3037"]["resolution_status"], "MAPPED")
        self.assertEqual(by_sym["3037"]["node_id"], "COMP_UNIMICRON")
        self.assertEqual(by_sym["6488"]["resolution_status"], "MAPPED")
        self.assertEqual(by_sym["6488"]["node_id"], "COMP_GLOBALWAFERS")
        self.assertEqual(by_sym["COST"]["resolution_status"], "UNMATCHED")
        self.assertEqual(res["mapped_by_symbol"], {"3037": "COMP_UNIMICRON", "6488": "COMP_GLOBALWAFERS"})
        self.assertEqual(res["summary"]["excluded_macro_count"], 8)
        self.assertEqual(res["summary"]["mapped_count"], 2)
        self.assertEqual(res["summary"]["unmatched_count"], 1)

        # 若本機真實 atlas.db 存在，同步驗證真實 109 節點離線解析 3037 與總經排除一致性
        if os.path.isfile(atlas_client.DEFAULT_ATLAS_DB_PATH):
            with patch("modules.atlas_client._http_json_request", return_value=None):
                real_res = atlas_client.resolve_tickers_via_atlas(
                    ["SMH", "^VIX", "JPY=X", "3037"],
                    db_path=atlas_client.DEFAULT_ATLAS_DB_PATH,
                    allow_sqlite_fallback=True,
                )
            real_by_sym = {it["normalized_symbol"]: it for it in real_res["items"]}
            self.assertEqual(real_by_sym["SMH"]["resolution_status"], "EXCLUDED_MACRO")
            self.assertEqual(real_by_sym["^VIX"]["resolution_status"], "EXCLUDED_MACRO")
            self.assertEqual(real_by_sym["JPY=X"]["resolution_status"], "EXCLUDED_MACRO")
            self.assertEqual(real_by_sym["3037"]["resolution_status"], "MAPPED")
            self.assertEqual(real_by_sym["3037"]["node_id"], "COMP_UNIMICRON")

    def test_fetch_capex_pulse_readonly_http_sqlite_dedup_and_legacy_db(self):
        """Phase 9 驗證：fetch_capex_pulse_readonly 涵蓋 HTTP Live、舊版 Schema 降級、005930.KS 去重與本機 atlas.db。"""
        # 1. HTTP Live 模式
        def fake_capex_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path == "/api/v1/capex/pulse" and method == "GET":
                return {
                    "status": "success",
                    "summary": {
                        "as_of_date": "2026-12-28",
                        "total_unique_tickers_with_capex": 93,
                        "methodology_note": "季度 GAAP CapEx 測試說明（005930.KS 去重）",
                    },
                    "data": {
                        "cohorts": [
                            {
                                "cohort_id": "HYPERSCALERS_CSP",
                                "title_zh": "四大北美超大規模雲端商 (Hyperscalers CSP)",
                                "member_count": 4,
                                "dedup_note": "4 家獨立母公司",
                                "latest_quarter_label": "2026Q3",
                                "latest_quarter_total_capex_usd_bil": 201.92,
                                "latest_quarter_covered_count": 4,
                                "ttm_total_capex_usd_bil": 551.17,
                                "ttm_covered_count": 4,
                                "weighted_yoy_pct": 107.59,
                                "yoy_covered_count": 4,
                                "weighted_capex_intensity_pct": 41.61,
                                "cohort_pulse_regime": "SURGING_EXPANSION",
                                "members": [
                                    {
                                        "node_id": "COMP_MICROSOFT",
                                        "name_zh": "微軟 (Microsoft)",
                                        "ticker": "MSFT",
                                        "latest_quarter_label": "2026Q3",
                                        "capex_latest_usd_bil": 60.0,
                                        "ttm_capex_usd_bil": 180.0,
                                        "capex_yoy_pct": 95.0,
                                        "capex_intensity_pct": 38.0,
                                        "capex_pulse_regime": "SURGING_EXPANSION",
                                    }
                                ],
                            },
                            {
                                "cohort_id": "FAB_MEMORY_CAPEX_ANCHORS",
                                "title_zh": "五大先進晶圓代工與記憶體資本支出錨點 (Fab & Memory Anchors)",
                                "member_count": 5,
                                "dedup_note": "005930.KS 單一計入",
                                "latest_quarter_label": "2026Q3",
                                "latest_quarter_total_capex_usd_bil": 59.07,
                                "latest_quarter_covered_count": 5,
                                "ttm_total_capex_usd_bil": 182.82,
                                "ttm_covered_count": 5,
                                "weighted_yoy_pct": 97.88,
                                "yoy_covered_count": 5,
                                "weighted_capex_intensity_pct": 17.37,
                                "cohort_pulse_regime": "SURGING_EXPANSION",
                                "members": [
                                    {
                                        "node_id": "COMP_SAMSUNG_FOUNDRY",
                                        "name_zh": "三星晶圓代工 (Samsung Foundry)",
                                        "ticker": "005930.KS",
                                        "latest_quarter_label": "2026Q3",
                                        "capex_latest_usd_bil": 12.5,
                                        "ttm_capex_usd_bil": 42.0,
                                        "capex_yoy_pct": 40.0,
                                        "capex_intensity_pct": 18.0,
                                        "capex_pulse_regime": "SURGING_EXPANSION",
                                    }
                                ],
                            },
                        ]
                    },
                }
            return None

        with patch("modules.atlas_client._http_json_request", side_effect=fake_capex_http):
            res_live = atlas_client.fetch_capex_pulse_readonly(allow_sqlite_fallback=False)
        self.assertTrue(res_live["available"])
        self.assertEqual(res_live["source_mode"], "http_live")
        self.assertAlmostEqual(res_live["hyperscalers_csp"]["latest_quarter_total_capex_usd_bil"], 201.92)
        self.assertAlmostEqual(res_live["hyperscalers_csp"]["ttm_total_capex_usd_bil"], 551.17)
        self.assertAlmostEqual(res_live["hyperscalers_csp"]["weighted_yoy_pct"], 107.59)
        self.assertAlmostEqual(res_live["fab_memory_capex_anchors"]["latest_quarter_total_capex_usd_bil"], 59.07)
        self.assertEqual(res_live["fab_memory_capex_anchors"]["cohort_pulse_regime"], "SURGING_EXPANSION")

        # 2. 舊版 SQLite Schema（缺少 CapEx 欄位與 company_quarterly_history）必須優雅回傳 available=False，絕不崩潰
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_legacy = atlas_client.fetch_capex_pulse_readonly(
                db_path=self.mock_db_path, allow_sqlite_fallback=True
            )
        self.assertFalse(res_legacy["available"])
        self.assertEqual(res_legacy["source_mode"], "offline")

        # 3. 合成 SQLite 驗證 005930.KS 去重（COMP_SAMSUNG_FOUNDRY 與 COMP_SAMSUNG_MEMORY 同代碼僅計一次）
        capex_db_path = os.path.join(self._tmpdir.name, "atlas_capex.db")
        conn = sqlite3.connect(capex_db_path)
        conn.executescript(
            """
            CREATE TABLE companies (
                company_id INTEGER PRIMARY KEY, node_id TEXT, ticker TEXT,
                name_zh TEXT, headquarters_country TEXT, entity_scope TEXT, valuation_scope TEXT,
                latest_quarter_end TEXT, capex_latest_usd_bil REAL, capex_yoy_pct REAL,
                capex_pulse_regime TEXT, fetched_at TEXT
            );
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY, name_zh TEXT, layer_id INTEGER, company_id INTEGER
            );
            CREATE TABLE company_quarterly_history (
                node_id TEXT, period_end TEXT, fiscal_quarter_label TEXT, currency TEXT,
                revenue_usd_bil REAL, capex_usd_bil REAL, capex_intensity_pct REAL, capex_yoy_pct REAL
            );
            """
        )
        conn.executemany(
            "INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "COMP_MICROSOFT", "MSFT", "微軟", "US", "CONSOLIDATED", "STANDALONE_EQUITY", "2026-09-30", 20.0, 100.0, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
                (2, "COMP_TSMC", "2330.TW", "台積電", "TW", "CONSOLIDATED", "STANDALONE_EQUITY", "2026-09-30", 10.0, 25.0, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
                (3, "COMP_SAMSUNG_FOUNDRY", "005930.KS", "三星代工", "KR", "BUSINESS_UNIT", "PARENT_EQUITY", "2026-09-30", 12.0, 50.0, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
                (4, "COMP_SAMSUNG_MEMORY", "005930.KS", "三星記憶體", "KR", "BUSINESS_UNIT", "PARENT_EQUITY", "2026-09-30", 12.0, 50.0, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?)",
            [
                ("COMP_MICROSOFT", "微軟", 8, 1),
                ("COMP_TSMC", "台積電", 4, 2),
                ("COMP_SAMSUNG_FOUNDRY", "三星代工", 4, 3),
                ("COMP_SAMSUNG_MEMORY", "三星記憶體", 5, 4),
            ],
        )
        q_seed = [
            # MSFT 5 quarters (continuous 4Q TTM = 20+18+16+14=68; YoY = (20-10)/10 = +100%)
            ("COMP_MICROSOFT", "2025-09-30", "2025Q3", "USD", 60.0, 10.0, 16.67, None),
            ("COMP_MICROSOFT", "2025-12-31", "2025Q4", "USD", 62.0, 14.0, 22.58, None),
            ("COMP_MICROSOFT", "2026-03-31", "2026Q1", "USD", 64.0, 16.0, 25.00, None),
            ("COMP_MICROSOFT", "2026-06-30", "2026Q2", "USD", 66.0, 18.0, 27.27, None),
            ("COMP_MICROSOFT", "2026-09-30", "2026Q3", "USD", 80.0, 20.0, 25.00, 100.0),
            # TSMC 5 quarters (4Q TTM = 10+9+8+7=34; YoY prior=8)
            ("COMP_TSMC", "2025-09-30", "2025Q3", "TWD", 25.0, 8.0, 32.0, None),
            ("COMP_TSMC", "2025-12-31", "2025Q4", "TWD", 26.0, 7.0, 26.9, None),
            ("COMP_TSMC", "2026-03-31", "2026Q1", "TWD", 27.0, 8.0, 29.6, None),
            ("COMP_TSMC", "2026-06-30", "2026Q2", "TWD", 28.0, 9.0, 32.1, None),
            ("COMP_TSMC", "2026-09-30", "2026Q3", "TWD", 30.0, 10.0, 33.3, 25.0),
            # Samsung Foundry & Memory (same 005930.KS: latest=12, 4Q TTM=40, prior=8)
            ("COMP_SAMSUNG_FOUNDRY", "2025-09-30", "2025Q3", "KRW", 50.0, 8.0, 16.0, None),
            ("COMP_SAMSUNG_FOUNDRY", "2025-12-31", "2025Q4", "KRW", 52.0, 9.0, 17.3, None),
            ("COMP_SAMSUNG_FOUNDRY", "2026-03-31", "2026Q1", "KRW", 54.0, 9.0, 16.7, None),
            ("COMP_SAMSUNG_FOUNDRY", "2026-06-30", "2026Q2", "KRW", 56.0, 10.0, 17.9, None),
            ("COMP_SAMSUNG_FOUNDRY", "2026-09-30", "2026Q3", "KRW", 70.0, 12.0, 17.1, 50.0),
            ("COMP_SAMSUNG_MEMORY", "2025-09-30", "2025Q3", "KRW", 50.0, 8.0, 16.0, None),
            ("COMP_SAMSUNG_MEMORY", "2025-12-31", "2025Q4", "KRW", 52.0, 9.0, 17.3, None),
            ("COMP_SAMSUNG_MEMORY", "2026-03-31", "2026Q1", "KRW", 54.0, 9.0, 16.7, None),
            ("COMP_SAMSUNG_MEMORY", "2026-06-30", "2026Q2", "KRW", 56.0, 10.0, 17.9, None),
            ("COMP_SAMSUNG_MEMORY", "2026-09-30", "2026Q3", "KRW", 70.0, 12.0, 17.1, 50.0),
        ]
        conn.executemany("INSERT INTO company_quarterly_history VALUES (?,?,?,?,?,?,?,?)", q_seed)
        conn.commit()
        conn.close()

        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_syn = atlas_client.fetch_capex_pulse_readonly(
                db_path=capex_db_path, allow_sqlite_fallback=True
            )
        self.assertTrue(res_syn["available"])
        self.assertEqual(res_syn["source_mode"], "sqlite_readonly_fallback")
        fab_syn = res_syn["fab_memory_capex_anchors"]
        # 嚴格去重：僅含 COMP_TSMC + COMP_SAMSUNG_FOUNDRY（不可重複計入 COMP_SAMSUNG_MEMORY）
        self.assertEqual(fab_syn["member_count"], 2)
        fab_member_ids = {m["node_id"] for m in fab_syn["members"]}
        self.assertEqual(fab_member_ids, {"COMP_TSMC", "COMP_SAMSUNG_FOUNDRY"})
        self.assertAlmostEqual(fab_syn["latest_quarter_total_capex_usd_bil"], 22.0, places=2)  # 10 + 12，絕非 34
        self.assertAlmostEqual(fab_syn["ttm_total_capex_usd_bil"], 74.0, places=2)  # 34 + 40
        self.assertAlmostEqual(fab_syn["weighted_yoy_pct"], 37.5, places=2)  # (22 - 16) / 16 = 37.5%
        self.assertAlmostEqual(fab_syn["weighted_capex_intensity_pct"], 22.0, places=2)  # 22 / (30 + 70)

        # 4. 本機真實 atlas.db 唯讀驗證（驗證 005930.KS 去重與 4/5 成員完整覆蓋）
        if os.path.isfile(atlas_client.DEFAULT_ATLAS_DB_PATH):
            with patch("modules.atlas_client._http_json_request", return_value=None):
                res_real = atlas_client.fetch_capex_pulse_readonly(
                    db_path=atlas_client.DEFAULT_ATLAS_DB_PATH, allow_sqlite_fallback=True
                )
            self.assertTrue(res_real["available"])
            self.assertEqual(res_real["source_mode"], "sqlite_readonly_fallback")
            csp_real = res_real["hyperscalers_csp"]
            fab_real = res_real["fab_memory_capex_anchors"]
            self.assertEqual(csp_real["member_count"], 4)
            self.assertGreater(csp_real["latest_quarter_total_capex_usd_bil"], 50.0)
            self.assertGreater(csp_real["ttm_total_capex_usd_bil"], 200.0)
            self.assertEqual(fab_real["member_count"], 5)
            fab_real_ids = [m["node_id"] for m in fab_real["members"]]
            self.assertIn("COMP_SAMSUNG_FOUNDRY", fab_real_ids)
            self.assertNotIn("COMP_SAMSUNG_MEMORY", fab_real_ids)
            fab_real_tickers = [m["ticker"] for m in fab_real["members"]]
            self.assertEqual(fab_real_tickers.count("005930.KS"), 1)

    def test_fetch_lead_lag_highlights_readonly_http_sqlite_and_legacy_db(self):
        """Phase 8 驗證：fetch_lead_lag_highlights_readonly 涵蓋 HTTP Live、舊版無表降級與本機 atlas.db。"""
        def fake_ll_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path == "/api/v1/econometrics/lead-lag" and method == "GET":
                return {
                    "status": "success",
                    "summary": {
                        "tested_edges_count": 100,
                        "unique_tested_ticker_pairs": 95,
                        "fdr_significant_count": 14,
                        "unique_fdr_significant_pairs": 13,
                        "fdr_significant_rate_pct": 14.0,
                        "signal_counts": {
                            "UPSTREAM_LEADS": 8,
                            "DOWNSTREAM_LEADS": 4,
                            "BIDIRECTIONAL": 2,
                            "SYNCHRONOUS_EFFICIENT": 86,
                            "INSUFFICIENT_PRICE_HISTORY": 5,
                        },
                        "half_sample_consistent_significant_count": 10,
                        "adf_stationary_edge_rate_pct": 100.0,
                        "as_of_date": "2026-12-25",
                    },
                    "data": [
                        {
                            "edge_id": 10,
                            "source_node_id": "COMP_BESI",
                            "target_node_id": "COMP_SK_HYNIX",
                            "source_name_zh": "貝思半導體 (BESI)",
                            "target_name_zh": "SK海力士 (SK Hynix)",
                            "source_ticker": "BESI.AS",
                            "target_ticker": "000660.KS",
                            "signal_type": "UPSTREAM_LEADS",
                            "exclusion_reason": None,
                            "forward_fdr_qvalue": 0.0005,
                            "reverse_fdr_qvalue": 0.65,
                            "forward_best_lag_weeks": 4,
                            "forward_cum_beta": 0.59,
                            "forward_half_sample_consistent": True,
                            "reverse_half_sample_consistent": False,
                            "divergence_zscore_4w": 1.1,
                            "divergence_zscore_12w": 1.5,
                            "divergence_spread_4w_pct": 6.0,
                            "divergence_spread_12w_pct": 12.0,
                            "divergence_status": "ALIGNED",
                            "is_cross_border": True,
                            "both_standalone": True,
                            "min_qvalue": 0.0005,
                            "max_abs_zscore": 1.5,
                        },
                        {
                            "edge_id": 11,
                            "source_node_id": "COMP_A",
                            "target_node_id": "COMP_B",
                            "source_name_zh": "不一致領先廠",
                            "target_name_zh": "測試客戶",
                            "source_ticker": "AAA",
                            "target_ticker": "BBB",
                            "signal_type": "UPSTREAM_LEADS",
                            "exclusion_reason": None,
                            "forward_fdr_qvalue": 0.0001,
                            "reverse_fdr_qvalue": 0.90,
                            "forward_best_lag_weeks": 1,
                            "forward_cum_beta": 0.40,
                            "forward_half_sample_consistent": False,  # 不一致，不可進入 top_consistent_leads
                            "reverse_half_sample_consistent": False,
                            "divergence_zscore_4w": 0.5,
                            "divergence_zscore_12w": 0.3,
                            "divergence_status": "ALIGNED",
                            "min_qvalue": 0.0001,
                            "max_abs_zscore": 0.5,
                        },
                        {
                            "edge_id": 12,
                            "source_node_id": "COMP_IBIDEN",
                            "target_node_id": "COMP_INTEL",
                            "source_name_zh": "揖斐電 (Ibiden)",
                            "target_name_zh": "英特爾 (Intel)",
                            "source_ticker": "4062.T",
                            "target_ticker": "INTC",
                            "signal_type": "DOWNSTREAM_LEADS",
                            "exclusion_reason": None,
                            "forward_fdr_qvalue": 0.50,
                            "reverse_fdr_qvalue": 0.0028,
                            "reverse_best_lag_weeks": 1,
                            "reverse_cum_beta": 0.43,
                            "forward_half_sample_consistent": False,
                            "reverse_half_sample_consistent": True,
                            "divergence_zscore_4w": -2.4,
                            "divergence_zscore_12w": -3.1,
                            "divergence_spread_4w_pct": -14.2,
                            "divergence_spread_12w_pct": -31.5,
                            "divergence_status": "DOWNSTREAM_OUTPERFORMING",
                            "is_cross_border": True,
                            "both_standalone": True,
                            "min_qvalue": 0.0028,
                            "max_abs_zscore": 3.1,
                        },
                        {
                            "edge_id": 13,
                            "source_node_id": "COMP_AJINOMOTO",
                            "target_node_id": "COMP_NAN_YA_PCB",
                            "source_name_zh": "味之素 (Ajinomoto)",
                            "target_name_zh": "南亞電路板 (Nan Ya PCB)",
                            "source_ticker": "2802.T",
                            "target_ticker": "8046.TW",
                            "signal_type": "SYNCHRONOUS_EFFICIENT",
                            "exclusion_reason": None,
                            "forward_fdr_qvalue": 0.45,
                            "reverse_fdr_qvalue": 0.62,
                            "divergence_zscore_4w": 3.18,
                            "divergence_zscore_12w": 6.28,
                            "divergence_spread_4w_pct": 28.4,
                            "divergence_spread_12w_pct": 75.01,
                            "divergence_status": "UPSTREAM_OUTPERFORMING",
                            "is_cross_border": True,
                            "both_standalone": False,
                            "min_qvalue": 0.45,
                            "max_abs_zscore": 6.28,
                        },
                        {
                            "edge_id": 14,
                            "source_node_id": "COMP_BIDIR_BAD",
                            "target_node_id": "COMP_TARGET",
                            "source_name_zh": "半一致雙向廠",
                            "target_name_zh": "雙向客戶",
                            "source_ticker": "BDR",
                            "target_ticker": "TGT",
                            "signal_type": "BIDIRECTIONAL",
                            "exclusion_reason": None,
                            "forward_fdr_qvalue": 0.001,
                            "reverse_fdr_qvalue": 0.002,
                            "forward_half_sample_consistent": True,
                            "reverse_half_sample_consistent": False,  # BIDIRECTIONAL 須雙向一致
                            "divergence_zscore_4w": 0.2,
                            "divergence_zscore_12w": 0.1,
                            "divergence_status": "ALIGNED",
                            "min_qvalue": 0.001,
                            "max_abs_zscore": 0.2,
                        },
                    ],
                }
            return None

        # 1. HTTP Live 驗證
        with patch("modules.atlas_client._http_json_request", side_effect=fake_ll_http):
            res_live = atlas_client.fetch_lead_lag_highlights_readonly(allow_sqlite_fallback=False)
        self.assertTrue(res_live["available"])
        self.assertEqual(res_live["source_mode"], "http_live")
        self.assertAlmostEqual(res_live["summary"]["synchronous_rate_pct"], 86.0, places=2)
        self.assertAlmostEqual(res_live["summary"]["fdr_significant_rate_pct"], 14.0, places=2)
        self.assertAlmostEqual(res_live["summary"]["unique_fdr_significant_rate_pct"], 13.68, places=2)
        self.assertAlmostEqual(res_live["summary"]["adf_stationary_edge_rate_pct"], 100.0, places=2)
        # 僅收錄前後半樣本一致之領先邊，並依 min_qvalue ASC 排序
        self.assertEqual([x["edge_id"] for x in res_live["top_consistent_leads"]], [10, 12])
        self.assertEqual(res_live["top_consistent_leads"][0]["best_lag_weeks"], 4)
        self.assertEqual(res_live["top_consistent_leads"][1]["best_lag_weeks"], 1)
        # 僅收錄 max(|z4|, |z12|) >= 2.0，依 max_abs_zscore DESC 排序
        self.assertEqual([x["edge_id"] for x in res_live["top_strong_divergences"]], [13, 12])
        self.assertIn("僅供實證研究與背離監測參考，非自動交易訊號", res_live["caveat"])

        # 驗證 tab_industry 唯讀表格建構器
        leads_df, div_df = tab_industry._build_lead_lag_tables(res_live)
        self.assertEqual(len(leads_df), 2)
        self.assertEqual(len(div_df), 2)
        self.assertIn("最小 q 值", leads_df.columns)
        self.assertIn("max|Z|", div_df.columns)

        # 2. 舊版 SQLite（無 edge_lead_lag_stats 表）必須優雅回傳 available=False
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_legacy = atlas_client.fetch_lead_lag_highlights_readonly(
                db_path=self.mock_db_path, allow_sqlite_fallback=True
            )
        self.assertFalse(res_legacy["available"])
        self.assertEqual(res_legacy["source_mode"], "offline")

        # 3. 本機真實 atlas.db 唯讀驗證
        if os.path.isfile(atlas_client.DEFAULT_ATLAS_DB_PATH):
            with patch("modules.atlas_client._http_json_request", return_value=None):
                res_real = atlas_client.fetch_lead_lag_highlights_readonly(
                    db_path=atlas_client.DEFAULT_ATLAS_DB_PATH, allow_sqlite_fallback=True
                )
            self.assertTrue(res_real["available"])
            self.assertEqual(res_real["source_mode"], "sqlite_readonly_fallback")
            s = res_real["summary"]
            self.assertGreaterEqual(s["tested_edges_count"], 350)
            self.assertGreaterEqual(s["unique_tested_ticker_pairs"], 350)
            self.assertGreater(s["synchronous_rate_pct"], 70.0)
            self.assertEqual(len(res_real["top_consistent_leads"]), 5)
            q_vals = [x["min_qvalue"] for x in res_real["top_consistent_leads"]]
            self.assertEqual(q_vals, sorted(q_vals))
            self.assertEqual(len(res_real["top_strong_divergences"]), 5)
            z_vals = [x["max_abs_zscore"] for x in res_real["top_strong_divergences"]]
            self.assertTrue(all(z >= 2.0 for z in z_vals))
            self.assertEqual(z_vals, sorted(z_vals, reverse=True))
            self.assertIn("非自動交易訊號", res_real["caveat"])

    def test_run_compound_shock_readonly_http_zero_write_and_offline(self):
        """Phase 7 驗證：run_compound_shock_readonly 100% 鎖死 log_to_db=False、正交拆解、估值重評與離線降級。"""
        # 1. 內建兩組預設情境參數與 100% ZERO-WRITE 驗證
        self.assertEqual(
            set(atlas_client.BUILTIN_COMPOUND_SHOCK_SCENARIOS.keys()),
            {"taiwan_strait_blockade_plus_tariff", "jpy_carry_unwind_plus_jp_material_disruption"},
        )
        for key, preset in atlas_client.BUILTIN_COMPOUND_SHOCK_SCENARIOS.items():
            pl = preset["payload"]
            self.assertIs(pl.get("log_to_db"), False, f"{key} 必須設 log_to_db=False")
            self.assertTrue(bool(str(pl.get("scenario_label") or "").strip()))
            self.assertEqual(pl["quantity_leg"]["correlation_mode"], "common_factor")
            self.assertEqual(pl["price_leg"]["pass_through_regime"], "pricing_power")

        tw_pl = atlas_client.BUILTIN_COMPOUND_SHOCK_SCENARIOS["taiwan_strait_blockade_plus_tariff"]["payload"]
        self.assertEqual(
            [t["node_id"] for t in tw_pl["quantity_leg"]["triggers"]],
            ["COMP_TSMC", "COMP_ASE_GROUP", "COMP_UMC"],
        )
        self.assertEqual(tw_pl["quantity_leg"]["duration_days"], 90)
        self.assertEqual(tw_pl["price_leg"]["shock_mode"], "bilateral_tariff")
        self.assertEqual(tw_pl["price_leg"]["origin_countries"], ["TW"])
        self.assertEqual(tw_pl["price_leg"]["destination_countries"], ["US"])
        self.assertAlmostEqual(tw_pl["price_leg"]["tariff_rate_pct"], 25.0)

        jp_pl = atlas_client.BUILTIN_COMPOUND_SHOCK_SCENARIOS["jpy_carry_unwind_plus_jp_material_disruption"]["payload"]
        self.assertEqual(len(jp_pl["quantity_leg"]["triggers"]), 7)
        self.assertEqual(jp_pl["quantity_leg"]["duration_days"], 60)
        self.assertEqual(jp_pl["price_leg"]["shock_mode"], "fx_appreciation")
        self.assertEqual(jp_pl["price_leg"]["appreciating_currency_countries"], ["JP"])
        self.assertAlmostEqual(jp_pl["price_leg"]["fx_appreciation_pct"], 15.0)
        self.assertAlmostEqual(jp_pl["price_leg"]["fx_hedge_ratio"], 0.30)

        captured_payloads = []

        def fake_compound_http(base_url, path, method="GET", payload=None, timeout=2.5):
            if path == "/api/v1/simulate/compound-shock" and method == "POST":
                captured_payloads.append(dict(payload or {}))
                return {
                    "status": "success",
                    "data": {
                        "parameters": payload,
                        "summary": {
                            "affected_count": 42,
                            "qty_affected_count": 40,
                            "price_affected_count": 31,
                            "dual_hit_count": 29,
                            "qty_total_ebit_impact_bil": -28.852,
                            "price_standalone_ebit_impact_bil": -15.024,
                            "price_surviving_ebit_impact_bil": -14.375,
                            "interaction_overlap_adjustment_bil": 0.649,
                            "compound_total_ebit_impact_bil": -43.227,
                            "max_margin_compression_bps": -497.9,
                            "turned_negative_count": 1,
                            "near_zero_earnings_count": 0,
                            "methodology_note": "非重疊正交複合衝擊拆解測試備註",
                        },
                        "affected_nodes": [
                            {
                                "node_id": "COMP_APPLE_SILICON",
                                "name_zh": "蘋果晶片部門 (內部)",
                                "ticker": "AAPL",
                                "layer_id": 6,
                                "entity_scope": "INTERNAL_DIVISION",
                                "qty_ebit_impact_bil": 0.0,
                                "price_ebit_impact_surviving_bil": 0.0,
                                "compound_ebit_impact_bil": 0.0,
                                "gm_delta_bps": -120.0,
                                "valuation_rerating": {"pe_status": "INTERNAL_DIVISION_ISOLATED"},
                            },
                            {
                                "node_id": "COMP_APPLE",
                                "name_zh": "蘋果公司 (Apple)",
                                "ticker": "AAPL",
                                "layer_id": 8,
                                "entity_scope": "BUSINESS_UNIT",
                                "qty_ebit_impact_bil": -4.744,
                                "price_ebit_impact_surviving_bil": -8.196,
                                "interaction_overlap_adjustment_bil": 0.481,
                                "compound_ebit_impact_bil": -12.94,
                                "gm_delta_bps": -399.5,
                                "om_delta_bps": -345.3,
                                "valuation_rerating": {
                                    "pe_status": "VALID",
                                    "pe_rerating_scope": "PARENT_CONSOLIDATED_DILUTED",
                                    "base_pe": 32.5,
                                    "implied_post_shock_pe": 35.4,
                                    "pe_delta_x": 2.9,
                                },
                            },
                            {
                                "node_id": "COMP_NVIDIA",
                                "name_zh": "輝達 (NVIDIA)",
                                "ticker": "NVDA",
                                "layer_id": 4,
                                "entity_scope": "CONSOLIDATED",
                                "qty_ebit_impact_bil": -10.138,
                                "price_ebit_impact_surviving_bil": -0.35,
                                "interaction_overlap_adjustment_bil": 0.019,
                                "compound_ebit_impact_bil": -10.488,
                                "gm_delta_bps": -63.3,
                                "om_delta_bps": -56.8,
                                "valuation_rerating": {
                                    "pe_status": "TURNED_NEGATIVE_NM",
                                    "pe_rerating_scope": "STANDALONE_PURE_PLAY",
                                },
                            },
                        ],
                    },
                }
            return None

        # 2. HTTP Live（含自訂 dict 試圖傳 log_to_db=True 亦須強制覆寫為 False）
        with patch("modules.atlas_client._http_json_request", side_effect=fake_compound_http):
            res_tw = atlas_client.run_compound_shock_readonly("taiwan_strait_blockade_plus_tariff")
            res_jp = atlas_client.run_compound_shock_readonly("jpy_carry_unwind_plus_jp_material_disruption")
            res_custom = atlas_client.run_compound_shock_readonly(
                {
                    "quantity_leg": tw_pl["quantity_leg"],
                    "price_leg": tw_pl["price_leg"],
                    "log_to_db": True,
                }
            )

        self.assertEqual(len(captured_payloads), 3)
        for idx, sent in enumerate(captured_payloads):
            self.assertIs(sent.get("log_to_db"), False, f"compound payload[{idx}] 必須強制 log_to_db=False")

        self.assertTrue(res_tw["available"])
        self.assertTrue(res_jp["available"])
        self.assertTrue(res_custom["available"])
        self.assertEqual(res_tw["source_mode"], "http_live")
        self.assertAlmostEqual(res_tw["summary"]["qty_total_ebit_impact_bil"], -28.852)
        self.assertAlmostEqual(res_tw["summary"]["price_surviving_ebit_impact_bil"], -14.375)
        self.assertAlmostEqual(res_tw["summary"]["interaction_overlap_adjustment_bil"], 0.649)
        self.assertAlmostEqual(res_tw["summary"]["compound_total_ebit_impact_bil"], -43.227)
        self.assertAlmostEqual(res_tw["summary"]["max_margin_compression_bps"], -497.9)
        self.assertEqual(res_tw["summary"]["turned_negative_count"], 1)

        # INTERNAL_DIVISION 必須被過濾掉
        self.assertEqual([n["node_id"] for n in res_tw["top_affected"]], ["COMP_APPLE", "COMP_NVIDIA"])
        self.assertAlmostEqual(res_tw["top_affected"][0]["qty_ebit"], -4.744)
        self.assertAlmostEqual(res_tw["top_affected"][0]["price_surviving_ebit"], -8.196)
        self.assertAlmostEqual(res_tw["top_affected"][0]["compound_ebit"], -12.94)
        self.assertEqual(res_tw["top_affected"][0]["valuation_rerating"]["pe_status"], "VALID")

        # 驗證 tab_risk 複合衝擊表格列格式化器
        comp_rows = tab_risk._build_compound_shock_table_rows(res_tw["top_affected"])
        self.assertEqual(len(comp_rows), 2)
        self.assertEqual(comp_rows[0]["基期 → 衝擊後隱含 P/E"], "32.5x → 35.4x (+2.9x)")
        self.assertEqual(comp_rows[0]["估值口徑"], "母公司合併稀釋")
        self.assertEqual(comp_rows[1]["基期 → 衝擊後隱含 P/E"], "轉虧 N/M")
        self.assertAlmostEqual(comp_rows[0]["純量損 ($B)"], -4.744)
        self.assertAlmostEqual(comp_rows[0]["剩餘價損 ($B)"], -8.196)
        self.assertAlmostEqual(comp_rows[0]["複合 EBIT ($B)"], -12.94)

        # 3. 離線與未知鍵值優雅降級
        with patch("modules.atlas_client._http_json_request", return_value=None):
            res_off = atlas_client.run_compound_shock_readonly("taiwan_strait_blockade_plus_tariff")
        self.assertFalse(res_off["available"])
        self.assertEqual(res_off["source_mode"], "offline")
        self.assertEqual(res_off["top_affected"], [])

        res_bad = atlas_client.run_compound_shock_readonly("unknown_compound_preset")
        self.assertFalse(res_bad["available"])
        self.assertEqual(res_bad["top_affected"], [])

    def test_format_briefing_markdown_and_llm_prompt_with_capex_and_lead_lag_backward_compat(self):
        """驗證 format_briefing_markdown 與 format_briefing_for_llm_prompt 向下相容性及 CapEx / Lead-Lag 注入。"""
        with patch("modules.atlas_client._http_json_request", return_value=None):
            briefing = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path, allow_sqlite_fallback=True
            )

        # 1. 未傳可選參數：100% 向下相容（不出現 CapEx / Lead-Lag 與鐵律 #5）
        md_plain = atlas_client.format_briefing_markdown(briefing)
        self.assertNotIn("AI 算力 CapEx 脈衝", md_plain)
        self.assertNotIn("實證股價 Lead-Lag", md_plain)
        prompt_plain = atlas_client.format_briefing_for_llm_prompt(briefing)
        self.assertNotIn("5. 若快照包含", prompt_plain)

        # 2. 傳入 capex_pulse 與 lead_lag_highlights：附加精煉摘要與「非交易訊號」反幻覺鐵律
        sample_capex = {
            "available": True,
            "source_mode": "http_live",
            "hyperscalers_csp": {
                "latest_quarter_label": "2026Q3",
                "latest_quarter_total_capex_usd_bil": 201.92,
                "ttm_total_capex_usd_bil": 551.17,
                "weighted_yoy_pct": 107.59,
                "weighted_capex_intensity_pct": 41.61,
                "cohort_pulse_regime": "SURGING_EXPANSION",
                "cohort_pulse_regime_zh": "高速擴張 (≥+25%)",
            },
            "fab_memory_capex_anchors": {
                "latest_quarter_label": "2026Q3",
                "latest_quarter_total_capex_usd_bil": 59.07,
                "ttm_total_capex_usd_bil": 182.82,
                "weighted_yoy_pct": 97.88,
                "weighted_capex_intensity_pct": 17.37,
                "cohort_pulse_regime": "SURGING_EXPANSION",
                "cohort_pulse_regime_zh": "高速擴張 (≥+25%)",
            },
        }
        sample_ll = {
            "available": True,
            "source_mode": "http_live",
            "summary": {
                "tested_edges_count": 371,
                "unique_tested_ticker_pairs": 367,
                "fdr_significant_count": 52,
                "unique_fdr_significant_pairs": 50,
                "fdr_significant_rate_pct": 14.02,
                "unique_fdr_significant_rate_pct": 13.62,
                "synchronous_rate_pct": 85.98,
                "adf_stationary_edge_rate_pct": 100.0,
                "as_of_date": "2026-12-25",
            },
            "top_consistent_leads": [
                {
                    "source_name_zh": "貝思半導體 (BESI)",
                    "source_ticker": "BESI.AS",
                    "target_name_zh": "SK海力士 (SK Hynix)",
                    "target_ticker": "000660.KS",
                    "signal_type": "UPSTREAM_LEADS",
                    "signal_type_zh": "上游領先",
                    "min_qvalue": 0.0005,
                    "best_lag_weeks": 4,
                    "cum_beta": 0.59,
                }
            ],
            "top_strong_divergences": [
                {
                    "source_name_zh": "味之素 (Ajinomoto)",
                    "source_ticker": "2802.T",
                    "target_name_zh": "南亞電路板 (Nan Ya PCB)",
                    "target_ticker": "8046.TW",
                    "divergence_status": "UPSTREAM_OUTPERFORMING",
                    "divergence_status_zh": "上游顯著領漲",
                    "max_abs_zscore": 6.28,
                }
            ],
            "caveat": atlas_client.LEAD_LAG_RESEARCH_CAVEAT,
        }

        md_rich = atlas_client.format_briefing_markdown(
            briefing,
            capex_pulse=sample_capex,
            lead_lag_highlights=sample_ll,
        )
        self.assertIn("AI 算力 CapEx 脈衝", md_rich)
        self.assertIn("$201.92B", md_rich)
        self.assertIn("+107.6%", md_rich)
        self.assertIn("$551.17B", md_rich)
        self.assertIn("005930.KS", md_rich)
        self.assertIn("$59.07B", md_rich)
        self.assertIn("86.0%", md_rich)
        self.assertIn("13.6%", md_rich)
        self.assertIn("貝思半導體 (BESI)", md_rich)
        self.assertIn("味之素 (Ajinomoto)", md_rich)
        self.assertIn("max|Z|=6.28", md_rich)
        self.assertIn("非自動交易訊號", md_rich)

        prompt_rich = atlas_client.format_briefing_for_llm_prompt(
            briefing,
            capex_pulse=sample_capex,
            lead_lag_highlights=sample_ll,
        )
        self.assertIn("5. 若快照包含", prompt_rich)
        self.assertIn("005930.KS", prompt_rich)
        self.assertIn("絕非自動交易訊號", prompt_rich)

    def test_p1_1_signed_usd_bil_formatter_and_null_capex_no_dollar_na(self):
        """P1-1 回歸測試：驗證 _format_signed_usd_bil 正負號置於 $ 之前，且 None CapEx/VAaR 絕不出現 '$N/A'。"""
        # 1. tab_risk._format_signed_usd_bil 格式規則
        self.assertEqual(tab_risk._format_signed_usd_bil(-43.227), "-$43.23B")
        self.assertEqual(tab_risk._format_signed_usd_bil(0.649), "+$0.65B")
        self.assertEqual(tab_risk._format_signed_usd_bil(-0.001), "$0.00B")
        self.assertEqual(tab_risk._format_signed_usd_bil(0.001), "$0.00B")
        self.assertEqual(tab_risk._format_signed_usd_bil(0.0), "$0.00B")
        self.assertEqual(tab_risk._format_signed_usd_bil(-0.0), "$0.00B")
        self.assertEqual(tab_risk._format_signed_usd_bil(1234.567), "+$1,234.57B")
        self.assertEqual(tab_risk._format_signed_usd_bil(-1234.567), "-$1,234.57B")
        for bad_val in (None, float("nan"), float("inf"), float("-inf"), "bad", True, False):
            self.assertEqual(tab_risk._format_signed_usd_bil(bad_val), "N/A")

        # 2. atlas_client._fmt_usd_bil 與 format_briefing_markdown 對 None CapEx / VAaR 絕不輸出 '$N/A'
        self.assertEqual(atlas_client._fmt_usd_bil(None), "N/A")
        self.assertEqual(atlas_client._fmt_usd_bil(float("nan")), "N/A")
        self.assertEqual(atlas_client._fmt_usd_bil(True), "N/A")
        self.assertEqual(atlas_client._fmt_usd_bil(400.16), "$400.16B")

        with patch("modules.atlas_client._http_json_request", return_value=None):
            briefing = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path, allow_sqlite_fallback=True
            )
        briefing["top_bottlenecks"] = [
            {
                "node_id": "COMP_ASML",
                "name_zh": "艾司摩爾 (ASML)",
                "ticker": "ASML.AS",
                "metric_type": "ghosh_spillover_vaar",
                "spillover_value_added_loss_bil": None,
                "downstream_affected_count": 10,
                "ghosh_linear_multiplier": None,
            }
        ]
        null_capex = {
            "available": True,
            "source_mode": "http_live",
            "hyperscalers_csp": {
                "latest_quarter_label": "2026Q3",
                "latest_quarter_total_capex_usd_bil": None,
                "ttm_total_capex_usd_bil": None,
                "weighted_yoy_pct": None,
                "weighted_capex_intensity_pct": None,
                "cohort_pulse_regime": "INSUFFICIENT_CAPEX_DATA",
                "cohort_pulse_regime_zh": "無季報 CapEx 資料",
            },
            "fab_memory_capex_anchors": {
                "latest_quarter_label": "2026Q3",
                "latest_quarter_total_capex_usd_bil": None,
                "ttm_total_capex_usd_bil": None,
                "weighted_yoy_pct": None,
                "weighted_capex_intensity_pct": None,
            },
        }
        md = atlas_client.format_briefing_markdown(briefing, capex_pulse=null_capex)
        self.assertNotIn("$N/A", md)
        self.assertIn("`N/A`", md)
        self.assertIn("4Q TTM N/A", md)

    def _create_synthetic_capex_and_lead_lag_db(self, filename: str = "atlas_syn_phase9.db") -> str:
        """建立獨立於本機 atlas.db 之合成唯讀測試庫（含 CapEx 季報與 25 欄 edge_lead_lag_stats）。"""
        db_path = os.path.join(self._tmpdir.name, filename)
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE companies (
                company_id INTEGER PRIMARY KEY, node_id TEXT, ticker TEXT,
                name_zh TEXT, headquarters_country TEXT, entity_scope TEXT, valuation_scope TEXT,
                latest_quarter_end TEXT, capex_latest_usd_bil REAL, capex_yoy_pct REAL,
                capex_pulse_regime TEXT, fetched_at TEXT
            );
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY, name_zh TEXT, layer_id INTEGER, company_id INTEGER
            );
            CREATE TABLE edges (
                edge_id INTEGER PRIMARY KEY, source_node_id TEXT, target_node_id TEXT, flow_channel TEXT
            );
            CREATE TABLE company_quarterly_history (
                node_id TEXT, period_end TEXT, fiscal_quarter_label TEXT, currency TEXT,
                revenue_usd_bil REAL, capex_usd_bil REAL, capex_intensity_pct REAL, capex_yoy_pct REAL
            );
            CREATE TABLE edge_lead_lag_stats (
                edge_id INTEGER PRIMARY KEY,
                source_node_id TEXT,
                target_node_id TEXT,
                source_ticker TEXT,
                target_ticker TEXT,
                both_standalone INTEGER,
                is_cross_border INTEGER,
                signal_type TEXT,
                exclusion_reason TEXT,
                source_adf_stationary INTEGER,
                target_adf_stationary INTEGER,
                forward_fdr_qvalue REAL,
                reverse_fdr_qvalue REAL,
                forward_best_lag_weeks INTEGER,
                reverse_best_lag_weeks INTEGER,
                forward_cum_beta REAL,
                reverse_cum_beta REAL,
                forward_half_sample_consistent INTEGER,
                reverse_half_sample_consistent INTEGER,
                divergence_spread_4w_pct REAL,
                divergence_zscore_4w REAL,
                divergence_spread_12w_pct REAL,
                divergence_zscore_12w REAL,
                divergence_status TEXT,
                as_of_date TEXT
            );
            """
        )
        # 4 家 CSP：MSFT / GOOGL / META 連續 4 季（合計 TTM = 135.921 + 159.804 + 104.438 = 400.163 -> 400.16），
        # AMZN 缺 2026Q2（183d 斷層），但有更早連續 4 季（2026Q1..2025Q2）作為防滑動陷阱測試
        conn.executemany(
            "INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "COMP_MICROSOFT", "MSFT", "微軟", "US", "CONSOLIDATED", "STANDALONE_EQUITY", "2026-09-30", 39.367, 103.0, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
                (2, "COMP_AMAZON", "AMZN", "亞馬遜", "US", "CONSOLIDATED", "STANDALONE_EQUITY", "2026-09-30", 77.259, 120.1, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
                (3, "COMP_GOOGLE", "GOOGL", "Alphabet", "US", "CONSOLIDATED", "STANDALONE_EQUITY", "2026-09-30", 51.355, 114.4, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
                (4, "COMP_META", "META", "Meta", "US", "CONSOLIDATED", "STANDALONE_EQUITY", "2026-09-30", 33.942, 80.3, "SURGING_EXPANSION", "2026-12-28T00:00:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?)",
            [
                ("COMP_MICROSOFT", "微軟 (Microsoft)", 8, 1),
                ("COMP_AMAZON", "亞馬遜 (Amazon)", 8, 2),
                ("COMP_GOOGLE", "谷歌 (Alphabet)", 8, 3),
                ("COMP_META", "Meta", 8, 4),
                ("COMP_LAM_RESEARCH", "科林研發 (Lam Research)", 3, None),
                ("COMP_SAMSUNG_FOUNDRY", "三星代工 (Samsung Foundry)", 4, None),
                ("COMP_SAMSUNG_MEMORY", "三星記憶體 (Samsung Memory)", 5, None),
                ("COMP_KIOXIA", "鎧俠 (Kioxia)", 5, None),
                ("COMP_SANDISK", "晟碟 (SanDisk)", 5, None),
                ("COMP_DISCO", "迪思科 (DISCO)", 3, None),
                ("COMP_TSMC", "台積電 (TSMC)", 4, None),
                ("COMP_BESI", "貝思 (BESI)", 3, None),
                ("COMP_SK_HYNIX", "SK海力士", 5, None),
            ],
        )
        conn.executemany(
            "INSERT INTO company_quarterly_history VALUES (?,?,?,?,?,?,?,?)",
            [
                # MSFT: TTM = 135.921
                ("COMP_MICROSOFT", "2025-09-30", "2025Q3", "USD", 65.0, 19.394, 29.8, None),
                ("COMP_MICROSOFT", "2025-12-31", "2025Q4", "USD", 69.0, 29.876, 43.3, None),
                ("COMP_MICROSOFT", "2026-03-31", "2026Q1", "USD", 70.0, 30.876, 44.1, None),
                ("COMP_MICROSOFT", "2026-06-30", "2026Q2", "USD", 74.0, 35.802, 48.4, None),
                ("COMP_MICROSOFT", "2026-09-30", "2026Q3", "USD", 80.0, 39.367, 49.2, 102.99),
                # AMZN: 缺 2026-06-30 (183d gap)，不可滑動回退採用 2026Q1..2025Q2 的舊視窗
                ("COMP_AMAZON", "2025-06-30", "2025Q2", "USD", 150.0, 32.183, 21.5, None),
                ("COMP_AMAZON", "2025-09-30", "2025Q3", "USD", 160.0, 35.095, 21.9, None),
                ("COMP_AMAZON", "2025-12-31", "2025Q4", "USD", 170.0, 39.522, 23.2, None),
                ("COMP_AMAZON", "2026-03-31", "2026Q1", "USD", 175.0, 44.203, 25.3, None),
                ("COMP_AMAZON", "2026-09-30", "2026Q3", "USD", 185.0, 77.259, 41.8, 120.14),
                # GOOGL: TTM = 159.804
                ("COMP_GOOGLE", "2025-09-30", "2025Q3", "USD", 88.0, 23.953, 27.2, None),
                ("COMP_GOOGLE", "2025-12-31", "2025Q4", "USD", 92.0, 27.851, 30.3, None),
                ("COMP_GOOGLE", "2026-03-31", "2026Q1", "USD", 94.0, 35.674, 38.0, None),
                ("COMP_GOOGLE", "2026-06-30", "2026Q2", "USD", 98.0, 44.924, 45.8, None),
                ("COMP_GOOGLE", "2026-09-30", "2026Q3", "USD", 102.0, 51.355, 50.3, 114.40),
                # META: TTM = 104.438
                ("COMP_META", "2025-09-30", "2025Q3", "USD", 42.0, 18.829, 44.8, None),
                ("COMP_META", "2025-12-31", "2025Q4", "USD", 45.0, 21.383, 47.5, None),
                ("COMP_META", "2026-03-31", "2026Q1", "USD", 46.0, 18.997, 41.3, None),
                ("COMP_META", "2026-06-30", "2026Q2", "USD", 49.0, 30.116, 61.5, None),
                ("COMP_META", "2026-09-30", "2026Q3", "USD", 52.0, 33.942, 65.3, 80.26),
            ],
        )
        conn.executemany(
            "INSERT INTO edges VALUES (?,?,?,?)",
            [
                (101, "COMP_LAM_RESEARCH", "COMP_SAMSUNG_FOUNDRY", "ETCH_EQUIPMENT"),
                (102, "COMP_LAM_RESEARCH", "COMP_SAMSUNG_MEMORY", "ETCH_EQUIPMENT"),
                (103, "COMP_KIOXIA", "COMP_SANDISK", "NAND_JV"),
                (104, "COMP_DISCO", "COMP_TSMC", "DICING_EQUIPMENT"),
                (105, "COMP_BESI", "COMP_SK_HYNIX", "HYBRID_BONDING"),
                (106, "COMP_MICROSOFT", "COMP_GOOGLE", "CLOUD_PEER"),
            ],
        )
        conn.executemany(
            "INSERT INTO edge_lead_lag_stats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                # 101 & 102: 同代碼對 (LRCX, 005930.KS) 三星雙事業部，Top-5 必去重僅保留 edge 101
                (101, "COMP_LAM_RESEARCH", "COMP_SAMSUNG_FOUNDRY", "LRCX", "005930.KS", 0, 1, "UPSTREAM_LEADS", None, 1, 1, 0.002, 0.80, 2, 1, 0.45, 0.05, 1, 0, 18.0, 2.6, 42.0, 4.5, "UPSTREAM_OUTPERFORMING", "2026-12-25"),
                (102, "COMP_LAM_RESEARCH", "COMP_SAMSUNG_MEMORY", "LRCX", "005930.KS", 0, 1, "UPSTREAM_LEADS", None, 1, 1, 0.002, 0.80, 2, 1, 0.45, 0.05, 1, 0, 18.0, 2.6, 42.0, 4.5, "UPSTREAM_OUTPERFORMING", "2026-12-25"),
                # 103: BIDIRECTIONAL 且 q_rev < q_fwd (下游領先主導)
                (103, "COMP_KIOXIA", "COMP_SANDISK", "285A.T", "SNDK", 1, 1, "BIDIRECTIONAL", None, 1, 1, 0.048, 0.012, 3, 1, 0.31, 0.62, 1, 1, -12.0, -2.1, -28.0, -3.4, "DOWNSTREAM_OUTPERFORMING", "2026-12-25"),
                # 104: BIDIRECTIONAL 且 q_fwd <= q_rev (上游領先主導)
                (104, "COMP_DISCO", "COMP_TSMC", "6146.T", "2330.TW", 1, 1, "BIDIRECTIONAL", None, 1, 1, 0.008, 0.025, 4, 2, 0.54, 0.22, 1, 1, 8.0, 1.2, 14.0, 1.5, "ALIGNED", "2026-12-25"),
                # 105: UPSTREAM_LEADS 單一有效邊
                (105, "COMP_BESI", "COMP_SK_HYNIX", "BESI.AS", "000660.KS", 1, 1, "UPSTREAM_LEADS", None, 1, 1, 0.0005, 0.65, 4, 1, 0.59, 0.04, 1, 0, 22.0, 3.1, 50.0, 5.2, "UPSTREAM_OUTPERFORMING", "2026-12-25"),
                # 106: SYNCHRONOUS_EFFICIENT
                (106, "COMP_MICROSOFT", "COMP_GOOGLE", "MSFT", "GOOGL", 1, 0, "SYNCHRONOUS_EFFICIENT", None, 1, 1, 0.55, 0.62, 1, 1, 0.10, 0.08, 0, 0, 2.0, 0.4, 3.0, 0.6, "ALIGNED", "2026-12-25"),
            ],
        )
        conn.commit()
        conn.close()
        return db_path

    def test_p1_2_malformed_http_json_resilience_and_tab_industry_bad_lag(self):
        """P1-2 回歸測試：驗證異常 HTTP JSON 與非序列化自訂參數絕不拋出例外，能乾淨降級至 SQLite 或 offline。"""
        # 1. _safe_int / _safe_opt_int 嚴格拒絕 bool / None / NaN / Inf / 非數值字串
        for bad in (None, "", True, False, float("nan"), float("inf"), float("-inf"), "bad", [], {}):
            self.assertIsNone(atlas_client._safe_opt_int(bad))
            self.assertEqual(atlas_client._safe_int(bad, 7), 7)
        self.assertEqual(atlas_client._safe_opt_int(4), 4)
        self.assertEqual(atlas_client._safe_opt_int("4"), 4)
        self.assertEqual(atlas_client._safe_opt_int(4.0), 4)
        self.assertEqual(atlas_client._safe_int(-3), -3)

        syn_db = self._create_synthetic_capex_and_lead_lag_db("atlas_malformed_fb.db")

        # 2. CapEx Pulse：cohorts=123 與 summary='unexpected' 乾淨降級至 SQLite mode=ro
        for bad_resp in (
            {"status": "success", "data": {"cohorts": 123}, "summary": {}},
            {
                "status": "success",
                "data": {"cohorts": [{"cohort_id": "HYPERSCALERS_CSP", "members": "bad"}]},
                "summary": "unexpected",
            },
        ):
            with patch("modules.atlas_client._http_json_request", return_value=bad_resp):
                res_fb = atlas_client.fetch_capex_pulse_readonly(
                    db_path=syn_db, allow_sqlite_fallback=True
                )
                res_no_fb = atlas_client.fetch_capex_pulse_readonly(
                    db_path=syn_db, allow_sqlite_fallback=False
                )
            self.assertTrue(res_fb["available"])
            self.assertEqual(res_fb["source_mode"], "sqlite_readonly_fallback")
            self.assertFalse(res_no_fb["available"])
            self.assertEqual(res_no_fb["source_mode"], "offline")

        # _normalize_capex_cohort_summary 面對非 list members 與非整數計數不崩潰
        norm_c = atlas_client._normalize_capex_cohort_summary(
            {
                "cohort_id": "HYPERSCALERS_CSP",
                "members": 999,
                "member_count": "bad",
                "ttm_covered_count": True,
                "yoy_covered_count": float("nan"),
            }
        )
        self.assertEqual(norm_c["members"], [])
        self.assertEqual(norm_c["member_count"], 0)
        self.assertEqual(norm_c["ttm_covered_count"], 0)
        self.assertEqual(norm_c["yoy_covered_count"], 0)

        # 3. Lead-Lag：edge_id='bad'、summary='unexpected' 與非 list data 絕不崩潰並可降級 SQLite
        bad_edge_id_resp = {
            "status": "success",
            "summary": {"tested_edges_count": "bad"},
            "data": [
                {
                    "edge_id": "bad",
                    "source_node_id": "COMP_A",
                    "target_node_id": "COMP_B",
                    "source_ticker": "AAA",
                    "target_ticker": "BBB",
                    "signal_type": "UPSTREAM_LEADS",
                    "exclusion_reason": None,
                    "forward_fdr_qvalue": 0.01,
                    "forward_best_lag_weeks": "bad",
                    "forward_cum_beta": 0.42,
                    "forward_half_sample_consistent": True,
                }
            ],
        }
        with patch("modules.atlas_client._http_json_request", return_value=bad_edge_id_resp):
            res_bad_eid = atlas_client.fetch_lead_lag_highlights_readonly(
                db_path=syn_db, allow_sqlite_fallback=False
            )
        self.assertTrue(res_bad_eid["available"])
        self.assertEqual(res_bad_eid["top_consistent_leads"][0]["edge_id"], 0)
        self.assertIsNone(res_bad_eid["top_consistent_leads"][0]["best_lag_weeks"])
        self.assertEqual(res_bad_eid["summary"]["tested_edges_count"], 1)

        for bad_ll_resp in (
            {"status": "success", "data": [{"edge_id": "bad"}], "summary": "unexpected"},
            {"status": "success", "data": "not-a-list", "summary": {}},
        ):
            with patch("modules.atlas_client._http_json_request", return_value=bad_ll_resp):
                res_ll_fb = atlas_client.fetch_lead_lag_highlights_readonly(
                    db_path=syn_db, allow_sqlite_fallback=True
                )
            self.assertTrue(res_ll_fb["available"])
            self.assertEqual(res_ll_fb["source_mode"], "sqlite_readonly_fallback")

        # 4. run_compound_shock_readonly 與 run_price_shock_readonly：summary='unexpected'、affected_nodes=123、不可 JSON 序列化自訂 dict
        for bad_shock_resp in (
            {"status": "success", "data": {"summary": "unexpected", "affected_nodes": []}},
            {"status": "success", "data": {"summary": {}, "affected_nodes": 123}},
        ):
            with patch("modules.atlas_client._http_json_request", return_value=bad_shock_resp):
                cs_res = atlas_client.run_compound_shock_readonly("taiwan_strait_blockade_plus_tariff")
                ps_res = atlas_client.run_price_shock_readonly("jpy_carry_unwind_15pct")
            self.assertFalse(cs_res["available"])
            self.assertEqual(cs_res["source_mode"], "offline")
            self.assertFalse(ps_res["available"])
            self.assertEqual(ps_res["source_mode"], "offline")

        non_serializable = {"scenario_label": "bad", "bad_obj": object()}
        cs_non_ser = atlas_client.run_compound_shock_readonly(non_serializable)
        ps_non_ser = atlas_client.run_price_shock_readonly(non_serializable)
        self.assertFalse(cs_non_ser["available"])
        self.assertEqual(cs_non_ser["source_mode"], "offline")
        self.assertFalse(ps_non_ser["available"])
        self.assertEqual(ps_non_ser["source_mode"], "offline")

        # 5. tab_industry._build_lead_lag_tables 防禦非法 best_lag_weeks（字串/bool/NaN/Inf）
        leads_df, div_df = tab_industry._build_lead_lag_tables(
            {
                "available": True,
                "top_consistent_leads": [
                    {"source_name_zh": "A", "target_name_zh": "B", "signal_type": "UPSTREAM_LEADS", "best_lag_weeks": "bad"},
                    {"source_name_zh": "C", "target_name_zh": "D", "signal_type": "UPSTREAM_LEADS", "best_lag_weeks": True},
                    {"source_name_zh": "E", "target_name_zh": "F", "signal_type": "UPSTREAM_LEADS", "best_lag_weeks": float("nan")},
                    {"source_name_zh": "G", "target_name_zh": "H", "signal_type": "UPSTREAM_LEADS", "best_lag_weeks": 3.0},
                ],
                "top_strong_divergences": "not-a-list",
            }
        )
        self.assertEqual(list(leads_df["最佳領先週"]), ["N/A", "N/A", "N/A", "3w"])
        self.assertTrue(div_df.empty)

    def test_p0_2_anchored_4q_ttm_no_stale_window_and_coverage_formatting(self):
        """跨倉 P0-2 對齊：嚴格最新季錨定 4Q TTM（AMZN 斷層回傳 None 不混入過期視窗）與 3/4 覆蓋率揭露。"""
        # 1. 直接測試 _compute_strict_4q_ttm_capex 錨定邏輯
        amzn_like_desc = [
            {"period_end": "2026-09-30", "capex_usd_bil": 77.259},
            {"period_end": "2026-03-31", "capex_usd_bil": 44.203},  # 183d 斷層
            {"period_end": "2025-12-31", "capex_usd_bil": 39.522},
            {"period_end": "2025-09-30", "capex_usd_bil": 35.095},
            {"period_end": "2025-06-30", "capex_usd_bil": 32.183},
        ]
        self.assertIsNone(atlas_client._compute_strict_4q_ttm_capex(amzn_like_desc))

        latest_null_desc = [
            {"period_end": "2026-09-30", "capex_usd_bil": None},  # 最新季缺值，不可滑動至 1..4
            {"period_end": "2026-06-30", "capex_usd_bil": 30.0},
            {"period_end": "2026-03-31", "capex_usd_bil": 28.0},
            {"period_end": "2025-12-31", "capex_usd_bil": 26.0},
            {"period_end": "2025-09-30", "capex_usd_bil": 24.0},
        ]
        self.assertIsNone(atlas_client._compute_strict_4q_ttm_capex(latest_null_desc))

        continuous_desc = [
            {"period_end": "2026-09-30", "capex_usd_bil": 39.367},
            {"period_end": "2026-06-30", "capex_usd_bil": 35.802},
            {"period_end": "2026-03-31", "capex_usd_bil": 30.876},
            {"period_end": "2025-12-31", "capex_usd_bil": 29.876},
        ]
        self.assertAlmostEqual(
            atlas_client._compute_strict_4q_ttm_capex(continuous_desc), 135.921, places=4
        )

        # 2. 合成 SQLite 驗證 3/4 覆蓋與 $400.16B 精確對齊，以及 Tab 2 / Markdown / LLM Prompt 揭露格式
        syn_db = self._create_synthetic_capex_and_lead_lag_db("atlas_p02_ttm.db")
        res_syn = atlas_client.fetch_capex_pulse_readonly(
            db_path=syn_db, allow_sqlite_fallback=True, prefer_http=False
        )
        self.assertTrue(res_syn["available"])
        csp = res_syn["hyperscalers_csp"]
        self.assertEqual(csp["member_count"], 4)
        self.assertEqual(csp["ttm_covered_count"], 3)
        self.assertAlmostEqual(csp["ttm_total_capex_usd_bil"], 400.16, places=2)
        members_by_id = {m["node_id"]: m for m in csp["members"]}
        self.assertIsNone(members_by_id["COMP_AMAZON"]["ttm_capex_usd_bil"])
        self.assertAlmostEqual(members_by_id["COMP_MICROSOFT"]["ttm_capex_usd_bil"], 135.921, places=3)

        # Tab 2 卡片與 Markdown / LLM Prompt 均明確顯示 "4Q TTM $400.16B (3/4 家連續)"
        self.assertEqual(tab_industry._format_capex_ttm_delta(csp), "4Q TTM $400.16B (3/4 家連續)")
        self.assertEqual(
            tab_industry._format_capex_ttm_delta(
                {"ttm_total_capex_usd_bil": 182.82, "ttm_covered_count": 5, "member_count": 5}
            ),
            "4Q TTM $182.82B",
        )
        with patch("modules.atlas_client._http_json_request", return_value=None):
            briefing = atlas_client.fetch_supply_chain_briefing(
                db_path=self.mock_db_path, allow_sqlite_fallback=True
            )
        md = atlas_client.format_briefing_markdown(briefing, capex_pulse=res_syn)
        prompt_txt = atlas_client.format_briefing_for_llm_prompt(briefing, capex_pulse=res_syn)
        self.assertIn("4Q TTM $400.16B (3/4 家連續)", md)
        self.assertIn("4Q TTM $400.16B (3/4 家連續)", prompt_txt)

        # 3. 若本機真實 atlas.db 存在，同步驗證 1:1 數值對齊
        if os.path.isfile(atlas_client.DEFAULT_ATLAS_DB_PATH):
            res_real = atlas_client.fetch_capex_pulse_readonly(
                db_path=atlas_client.DEFAULT_ATLAS_DB_PATH,
                allow_sqlite_fallback=True,
                prefer_http=False,
            )
            csp_real = res_real["hyperscalers_csp"]
            self.assertEqual(csp_real["member_count"], 4)
            self.assertEqual(csp_real["ttm_covered_count"], 3)
            self.assertAlmostEqual(csp_real["ttm_total_capex_usd_bil"], 400.16, places=2)
            amzn_real = next(m for m in csp_real["members"] if m["node_id"] == "COMP_AMAZON")
            self.assertIsNone(amzn_real["ttm_capex_usd_bil"])

    def test_p2_synthetic_sqlite_lead_lag_dedup_bidirectional_and_hardening(self):
        """P2-1~P2-5 回歸測試：合成 SQLite Lead-Lag、代碼對去重、雙向主導方向、INTERNAL_DIVISION 防禦、prefer_http=False 與 price-shock 零寫入。"""
        # P2-3: _LEAD_LAG_REQUIRED_COLS 必含 both_standalone 與 is_cross_border
        self.assertIn("both_standalone", atlas_client._LEAD_LAG_REQUIRED_COLS)
        self.assertIn("is_cross_border", atlas_client._LEAD_LAG_REQUIRED_COLS)

        syn_db = self._create_synthetic_capex_and_lead_lag_db("atlas_p2_hardening.db")

        # P2-1: prefer_http=False 必須完全略過 HTTP 探測，直走 SQLite mode=ro
        with patch(
            "modules.atlas_client._http_json_request",
            side_effect=AssertionError("prefer_http=False 不應呼叫 HTTP"),
        ) as mock_http:
            capex_fast = atlas_client.fetch_capex_pulse_readonly(
                db_path=syn_db, allow_sqlite_fallback=True, prefer_http=False
            )
            ll_fast = atlas_client.fetch_lead_lag_highlights_readonly(
                db_path=syn_db, allow_sqlite_fallback=True, prefer_http=False
            )
        self.assertEqual(mock_http.call_count, 0)
        self.assertTrue(capex_fast["available"])
        self.assertEqual(capex_fast["source_mode"], "sqlite_readonly_fallback")
        self.assertTrue(ll_fast["available"])
        self.assertEqual(ll_fast["source_mode"], "sqlite_readonly_fallback")

        # P2-4: 合成 SQLite 驗證同代碼對 (LRCX, 005930.KS) 於 Top-5 去重，且 BIDIRECTIONAL 雙向主導方向與 lag/beta 嚴格配對
        top_leads = ll_fast["top_consistent_leads"]
        top_divs = ll_fast["top_strong_divergences"]
        lead_pairs = [(x["source_ticker"], x["target_ticker"]) for x in top_leads]
        div_pairs = [(x["source_ticker"], x["target_ticker"]) for x in top_divs]
        self.assertEqual(len(lead_pairs), len(set(lead_pairs)))
        self.assertEqual(len(div_pairs), len(set(div_pairs)))
        self.assertEqual(lead_pairs.count(("LRCX", "005930.KS")), 1)
        self.assertEqual(div_pairs.count(("LRCX", "005930.KS")), 1)
        # 依 min_qvalue ASC 排序：[105 (0.0005), 101 (0.002), 104 (0.008), 103 (0.012)]（102 已被去重）
        self.assertEqual([x["edge_id"] for x in top_leads], [105, 101, 104, 103])

        by_eid = {x["edge_id"]: x for x in top_leads}
        # Edge 104: BIDIRECTIONAL q_fwd=0.008 <= q_rev=0.025 -> 上游領先，lag=4, beta=0.54
        self.assertEqual(by_eid[104]["dominant_direction_zh"], "上游領先")
        self.assertEqual(by_eid[104]["best_lag_weeks"], 4)
        self.assertAlmostEqual(by_eid[104]["cum_beta"], 0.54, places=2)
        # Edge 103: BIDIRECTIONAL q_rev=0.012 < q_fwd=0.048 -> 下游領先，lag=1, beta=0.62
        self.assertEqual(by_eid[103]["dominant_direction_zh"], "下游領先")
        self.assertEqual(by_eid[103]["best_lag_weeks"], 1)
        self.assertAlmostEqual(by_eid[103]["cum_beta"], 0.62, places=2)

        # tab_industry 表格清楚顯示雙向主導方向
        leads_df, _ = tab_industry._build_lead_lag_tables(ll_fast)
        dir_by_up = dict(zip(leads_df["上游企業"], leads_df["領先方向"]))
        self.assertEqual(dir_by_up["迪思科 (DISCO) (6146.T)"], "雙向領先（主導：上游領先）")
        self.assertEqual(dir_by_up["鎧俠 (Kioxia) (285A.T)"], "雙向領先（主導：下游領先）")
        self.assertEqual(dir_by_up["貝思 (BESI) (BESI.AS)"], "上游領先")

        # P2-3: 若舊版 edge_lead_lag_stats 缺少 both_standalone，SQLite fallback 必須優雅回傳 None/offline
        missing_col_db = os.path.join(self._tmpdir.name, "atlas_ll_missing_col.db")
        conn_mc = sqlite3.connect(missing_col_db)
        conn_mc.execute("CREATE TABLE edge_lead_lag_stats (edge_id INTEGER, source_node_id TEXT)")
        conn_mc.commit()
        conn_mc.close()
        self.assertIsNone(
            atlas_client._build_lead_lag_highlights_from_sqlite_readonly(missing_col_db, 5, 5, 2.0)
        )

        # P2-2: tab_risk._build_compound_shock_table_rows 先過濾 INTERNAL_DIVISION 再取 [:10]
        raw_comp_nodes = [
            {"node_id": "INT_0", "name_zh": "內部部門0", "ticker": "AAPL", "entity_scope": "INTERNAL_DIVISION", "compound_ebit": -9.0},
            {"node_id": "EXT_1", "name_zh": "外部廠1", "ticker": "E1", "entity_scope": "CONSOLIDATED", "compound_ebit": -8.0},
            {"node_id": "INT_2", "name_zh": "內部部門2", "ticker": "NVDA", "entity_scope": "internal_division", "compound_ebit": -7.5},
        ] + [
            {"node_id": f"EXT_{i}", "name_zh": f"外部廠{i}", "ticker": f"E{i}", "entity_scope": "CONSOLIDATED", "compound_ebit": -float(i)}
            for i in range(2, 12)
        ]
        comp_rows = tab_risk._build_compound_shock_table_rows(raw_comp_nodes)
        self.assertEqual(len(comp_rows), 10)
        self.assertNotIn("內部部門0", [r["企業"] for r in comp_rows])
        self.assertNotIn("內部部門2", [r["企業"] for r in comp_rows])
        self.assertEqual(comp_rows[0]["企業"], "外部廠1")
        self.assertEqual(comp_rows[-1]["企業"], "外部廠10")

        # P2-5: run_price_shock_readonly 面對自訂 dict 試圖設 log_to_db=True 亦須無條件覆寫為 False
        captured_ps = []

        def fake_ps_http(base_url, path, method="GET", payload=None, timeout=2.5):
            captured_ps.append(dict(payload or {}))
            return {
                "status": "success",
                "data": {"parameters": payload, "summary": {"downstream_affected_count": 1}, "affected_nodes": []},
            }

        with patch("modules.atlas_client._http_json_request", side_effect=fake_ps_http):
            res_ps_override = atlas_client.run_price_shock_readonly(
                {
                    "shock_mode": "fx_appreciation",
                    "appreciating_currency_countries": ["JP"],
                    "fx_appreciation_pct": 15.0,
                    "log_to_db": True,
                }
            )
        self.assertTrue(res_ps_override["available"])
        self.assertEqual(len(captured_ps), 1)
        self.assertIs(captured_ps[0]["log_to_db"], False)


if __name__ == "__main__":
    unittest.main()
