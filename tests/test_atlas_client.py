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

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from modules import atlas_client
from modules import industry_engine
from views import tab_industry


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


if __name__ == "__main__":
    unittest.main()
