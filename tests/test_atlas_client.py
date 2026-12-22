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


if __name__ == "__main__":
    unittest.main()
