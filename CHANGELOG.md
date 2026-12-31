# 更新日誌 (Changelog)

本專案遵循 [Keep a Changelog](https://keepachangelog.com/zh-TW/1.0.0/) 格式，並依據標準軟體工程規範記錄版本迭代、模型優化與架構調整。

---

## [1.26.2] - 2026-12-31

### 🛡️ 跨倉 P0-2 / P1 / P2 加固：最新季錨定 4Q TTM CapEx、畸形 HTTP JSON 容錯與唯讀格式化防呆

#### 修復與加固 (Fixed & Hardened)
- **📐 最新季錨定嚴格 4Q TTM 與畸形回傳容錯 (`modules/atlas_client.py`)**：
  - 跨倉對齊 Atlas `89c2ac4` 審計修復（P0-2）：`_compute_strict_4q_ttm_capex()` 嚴格以最新季 (`index 0`) 為錨點（首尾 `240~335` 天、相鄰 `55~125` 天），財報斷層（如 AMZN）回傳 `None` 絕不混入過期視窗；透過 `_format_capex_ttm_phrase()` 於簡報與 LLM Prompt 明確標註部分連續覆蓋率（如 `4Q TTM $400.16B (3/4 家連續)`），並以 `_fmt_usd_bil()` 杜絕 `None` 輸出 `$N/A`。
  - 強化 `run_compound_shock_readonly()`、`run_price_shock_readonly()`、`fetch_capex_pulse_readonly()` 與 `fetch_lead_lag_highlights_readonly()` 對畸形 HTTP JSON、異常欄位型別與不可 JSON 序列化自訂 payload 之離線安全降級，全線強制鎖死 `log_to_db=False`，並新增 `_dedup_top_by_ticker_pair()` 雙向去重與 `_safe_int()` / `_safe_opt_int()` 防禦轉換。
- **📊 產業與風控唯讀展示防呆 (`views/tab_industry.py` & `views/tab_risk.py`)**：
  - `tab_industry.py` 新增 `_format_capex_ttm_delta()` 呈現部分連續覆蓋率註記、支援 `prefer_http` 快取切換，並防禦異常 lag 型別。
  - `tab_risk.py` 新增 `_format_signed_usd_bil()`（正負號嚴格置於 `$` 之前）、`_safe_int_val()` 與異常 `summary` 防呆，並修正 `_build_compound_shock_table_rows()` 先過濾 `INTERNAL_DIVISION` 後再截取 Top 10（**零交易核心與風控熔斷異動**）。
- **🧪 擴充跨倉審計回歸測試 (`tests/test_atlas_client.py`)**：
  - 新增 4 項 P0-2 / P1-1 / P1-2 / P2 回歸測試（涵蓋最新季錨定 4Q TTM 與 3/4 覆蓋格式化、符號與 `$N/A` 防呆、畸形 HTTP JSON／非序列化參數降級、Lead-Lag 雙向去重與 `INTERNAL_DIVISION` 先濾後取 Top 10），Atlas 測試擴充至 **27 項**，全專案 **71 項單元測試 100% 通過**。

---

## [1.26.1] - 2026-12-29

### 🔗 對接 Atlas Phase 7–9 唯讀研究引擎（複合量×價衝擊、Lead-Lag 實證、AI CapEx 脈衝）與 `12/27` 週報對帳校正

#### 新增與強化 (Added & Enhanced)
- **🔌 升級唯讀供應鏈研究轉接器 (`modules/atlas_client.py`)**：
  - **Phase 9 AI 算力 CapEx 脈衝**：新增 `fetch_capex_pulse_readonly()`（優先呼叫 `GET /api/v1/capex/pulse`，逾時 `2.5s` 自動降級至 SQLite `mode=ro` 唯讀計算）與 `_CAPEX_COHORT_SPECS`，涵蓋 `HYPERSCALERS_CSP`（`MSFT/AMZN/GOOGL/META`）與 `FAB_MEMORY_CAPEX_ANCHORS`（五大晶圓代工／記憶體錨點，嚴格以唯一母公司代號去重，`005930.KS` 僅以 `COMP_SAMSUNG_FOUNDRY` 計入一次），具備同幣別 YoY 匹配與嚴格 4Q TTM 檢核。
  - **Phase 8 跨市場 Lead-Lag 與殘差背離精選**：新增 `fetch_lead_lag_highlights_readonly()`（優先呼叫 `GET /api/v1/econometrics/lead-lag`，離線降級至 SQLite `mode=ro` 並支援舊版無表降級與半樣本方向一致性過濾），嚴格定位為研究監測而非自動交易訊號。
  - **Phase 7 非重疊複合「量 × 價」正交衝擊模擬**：新增 `run_compound_shock_readonly()`（呼叫 `POST /api/v1/simulate/compound-shock`，強制鎖死 `log_to_db=False` 零寫入）與 `BUILTIN_COMPOUND_SHOCK_SCENARIOS` 兩組預設情境（`taiwan_strait_blockade_plus_tariff` 台海受阻 30%/90d ＋ 美對台 25% 關稅；`jpy_carry_unwind_plus_jp_material_disruption` 日圓急升 15% ＋ 日本關鍵材料 20%/60d 瓶頸）。
  - 擴充 `format_briefing_markdown()` 與 `format_briefing_for_llm_prompt()` 支援選擇性注入 CapEx 脈衝與 Lead-Lag 精選摘要（100% 向下相容，並新增「非交易訊號」反幻覺防呆鐵律）。
- **📊 產業與風控唯讀視圖升級 (`views/tab_industry.py` & `views/tab_risk.py`)**：
  - `tab_industry.py` 於 Phase 6 季報週期卡下方新增唯讀「💰 AI 算力 CapEx 脈衝（季度 GAAP 資本支出｜唯一母公司去重）」指標列與 Lead-Lag 實證精選表格（`_load_industry_atlas_capex_pulse()`、`_load_industry_atlas_lead_lag_highlights()`、`_build_lead_lag_tables()`），全程例外隔離不影響既有板塊行情。
  - `tab_risk.py` 升級區塊 `7B` 為「💴 Atlas 實體供應鏈宏觀壓力對照（匯率／關稅／量×價複合衝擊與 Implied P/E 重估）」，新增 `_load_atlas_compound_shock_readonly()` 與 `_build_compound_shock_table_rows()`，**零交易核心（`daemon_auto_trader.py`、`ibkr_engine.py`）與風控熔斷異動**。
- **🧪 擴充自動化回歸測試 (`tests/test_atlas_client.py`)**：
  - 新增 4 項 Phase 7–9 回歸測試（涵蓋 CapEx `005930.KS` 去重與舊版 Schema 降級、Lead-Lag 離線與真實 `atlas.db` 唯讀驗證、複合衝擊強制 `log_to_db=False` 鎖死及簡報／Prompt 向下相容），Atlas 測試擴充至 **23 項**，全專案 **67 項單元測試 100% 通過**。

#### 文件與審計校正 (Docs & Audit Reconciliation)
- **📒 校正 `2026-12-27` 週報審計數據 (`docs/STRATEGY_IMPROVEMENTS.md`)**：
  - 核對 `modules/quant_firm.db` (`trade_logs`) 真實成交紀錄後，修正週報腳本 naive FIFO 因跨合約換月庫存錯配導致之 **`$822.93`** 偏差（原誤報 61 筆 / `-$1,941.01` / 虛假 `MCL -$743.16`），校正回 IBKR 官方 `realizedPNL` 口徑（`2026-12-21 ~ 2026-12-27` 共 70 筆成交 / 26 筆獨立平倉單、勝率 `38.5%`、真實淨損益 **`-$1,118.08`**、真實 `PF 0.50`、手續費 `$147.30`；`TLT +$176.50`、`/MCL +$31.40`、`/MGC -$384.28`、`/M2K -$941.70`，全數發生於 `12/25 20:04` `v1.26.0` 上線前）。
  - 補記兩項實證檢出之待辦技術債：`daily_report_dispatcher.py` 改用 IBKR 官方平倉單歸併口徑，以及補上 NYSE/CME 國定假日休市濾網（實證 `12/25` 聖誕假日排隊單延至 `12/28 07:10` 成交後止損 `-$264.10`）。

---

## [1.26.0] - 2026-12-25

### 🎄 聖誕休市三合一實盤升級：平倉 45 分鐘冷卻鎖、高原驗證差異化停損、美東冬/夏令自動對齊與 EIA 保護窗

#### 風控與交易架構升級 (Risk & Execution Hardening)
- **🧊 P0 平倉後 45 分鐘冷卻鎖 (`scripts/daemon_auto_trader.py`)**：
  - 根治實盤中「持倉逾 45 分鐘遭停損/停利平倉後，因原 `last_order_times` 僅在開倉時寫入，導致 10~51 秒內立刻報復性重進並連續打損」之結構漏洞（如 `12/24 22:41:02 -> 22:41:17` `/M2K` 止損後 15 秒重進）。
  - 新增獨立狀態 `last_close_times` 與 `prev_tracked_positions`，透過 `update_post_close_cooldowns()` 監測部位 `!=0 -> 0` 歸零轉移（並於 `Position Netting` 沖銷時同步寫入），搭配雙重守衛 `is_in_entry_cooldown()`，徹底與陳舊單撤單重置隔離；啟動時由 `seed_recent_close_times_from_db()` 唯讀回補 `trade_logs` 近 45 分鐘平倉紀錄，防止重啟繞過冷卻鎖。
- **📐 P1 高原驗證差異化停損參數與週三 EIA 原油保護窗 (`scripts/daemon_auto_trader.py`)**：
  - 依據 60 日樣本內外 Walk-Forward 與 `q_min` 單口美元風險下限壓力測試，調整三檔期貨參數（維持 `TLT` 既有 `k2=2.0 / k3=3.0`）：
    - **`/M2K`**：`k2: 1.8 → 2.4`、`k3: 2.8 → 3.6`、`min_sl: 4.0 → 6.0`（放寬噪音容忍度並壓制低波動過槓桿）。
    - **`/MGC`**：`k2: 1.8 → 2.0`、`k3: 2.8 → 3.0`（嚴守 `q_min=1` 單口尾端虧損下限）。
    - **`/MCL`**：`k2: 2.0 → 2.2`、`k3: 3.0 → 3.3`（IS/OOS 雙正收益高原點），並新增 **`is_eia_inventory_window()`**（美東每週三 `10:15–11:15`，自動對應冬令台北週三 `23:15–00:15` / 夏令 `22:15–23:15`），於 EIA 庫存數據窗阻斷 `/MCL` 新開倉。
  - 同步對齊 `compute_volatility_sized_quantity()` 採用 `max(k2 * atr_val, min_sl)`，消除定規模公式與實際 IBKR 掛單停損距離不一致之誤差。
- **🕒 P1 美東時區 (`America/New_York`) 冬／夏令自動對齊 (`scripts/daemon_auto_trader.py`)**：
  - 導入 `zoneinfo.ZoneInfo("America/New_York")` 與 `_to_new_york_time()`，全面升級既有台北硬編碼時段守衛：
    - 新增 **`is_us_equity_cash_rth()`**（美東週一至週五 `09:30–16:00`），限定美股指數期貨（`/M2K` 等）與現股 ETF（`TLT`）新開倉，消除冬令 `21:30–22:30 TST` 低流動性盤前假訊號；既有部位仍保有保本停損與淨部位沖銷保護。
    - 全面升級 `is_session_open_quiet_period()`（美東 `09:30–09:40`，同時保護指數期貨與現股 ETF）、`is_equity_close_cutoff()`（美東 `15:00–16:00`）與 `is_weekend_entry_cutoff()`（美東週五 `14:00` 起至台北週六 `05:00 WEEKEND_CLOSED` 接管，冬夏令均無防護缺口）。
- **🧪 擴充單元測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `test_v1260_post_close_cooldown_stops_and_dst_guards`，涵蓋差異化停損、平倉冷卻鎖、SQLite 啟動回補、冬/夏令 5 組美東時區守衛與 EIA 跨日邊界，全專案 **63 項單元測試 100% 通過**。

---

## [1.25.2] - 2026-12-23

### 📝 重構每日／每週交易報告改進診斷為數據驅動，校正 `2026-12-20` 週報審計紀錄

#### 修復與優化 (Fixed & Enhanced)
- **📊 動態計量歸因診斷 (`scripts/daily_report_dispatcher.py`)**：
  - 重構 `get_improvements_for_date()` 與 `get_weekly_improvements()`，徹底移除早期寫死的過時靜態罐頭建議（如「將引入 ADX < 20」、「PF 由 0.70 提升至 1.20」、「USD/JPY 掛單重置」）。
  - 全面改依當期真實 `Profit Factor`、勝率、手續費摩擦占比、單筆尾端虧損（`<= -$250`）與各品種 `by_symbol` 損益歸因動態生成診斷（支援零交易期優雅回傳與 `persist_doc=False` 測試隔離），不影響運行中之自動交易守護進程。
- **📒 校正每週審計檔案 (`docs/STRATEGY_IMPROVEMENTS.md`)**：
  - 將 `2026-12-20` 週報段落校正為 IBKR 真實對帳口徑（286 筆成交 / 100 筆獨立平倉單 / 淨損益 `-$2,458.01`，明確剝離 12/18 原油換月清倉 `-$1,914.08` 與正常策略 `-$543.95`），並記錄 `v1.25.0` 已落實項目與聖誕休市 `v1.26.0` 待辦清單。
- **🧪 擴充單元測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `test_dispatcher_dynamic_improvements_no_stale_boilerplate`，全專案 **62 項單元測試 100% 通過**。

---

## [1.25.1] - 2026-12-23

### 🔗 對接 Atlas Phase 5/6 季報景氣拐點、單埠唯讀嵌入與宏觀價格衝擊對照

#### 新增與強化 (Added & Enhanced)
- **🔌 升級唯讀供應鏈研究轉接器 (`modules/atlas_client.py`)**：
  - 支援 Phase 5/6 1-shot `/api/v1/briefing` 快速端點與 `/api/v1/health` `status='healthy'` 判定，補齊 `http.client.HTTPException` 離線容錯與離線總經資產排除清單。
  - 新增季報景氣拐點分類（`cycle_phase_counts`）、`resolve_tickers_via_atlas()`（含台股裸碼如 `2383/2368/3037/6488` 與美股 `ANET/GEV`）及唯讀宏觀價格衝擊 `run_price_shock_readonly()`（預設 `log_to_db=False`）。
- **📊 產業與風控唯讀視圖增強 (`views/tab_industry.py` & `views/tab_risk.py`)**：
  - `tab_industry.py` 新增 4 張 Phase 6 季報景氣拐點指標卡（具無資料門檻保護）與預設收合之 Atlas 單埠互動全景折疊區（`?embed=1`）。
  - `tab_risk.py` 新增唯讀區塊 `7B`「Atlas 實體供應鏈宏觀壓力對照（日圓拆倉 / 關稅毛利與 Implied P/E 重估）」，零交易核心與風控熔斷異動。
- **🧪 擴充單元測試 (`tests/test_atlas_client.py`)**：
  - 擴充至 19 項 Atlas 唯讀回歸測試，全專案 **61 項單元測試 100% 通過**。

---

## [1.25.0] - 2026-12-18

### 🎯 階段一標的收斂（9 → 4 檔正交主力）、消除歐盤假突破與週末跳空防護

#### 優化與風控強化 (Enhanced & Risk Hardening)
- **🎯 標的池收斂開關 (`scripts/daemon_auto_trader.py`)**：
  - 依據 `2026-11-29 ~ 2026-12-18` 全量交易復盤結果（239 筆獨立平倉），於 `ASSET_CONFIG` 新增 `enabled_for_new_entries` 與 `is_symbol_enabled_for_new_entries()`：
    - 啟用開新倉（4 檔正交主力）：**`/MCL`（能源）、`/M2K`（美股羅素）、`/MGC`（黃金）、`TLT`（長債負相關壓艙石）**。
    - 暫停開新倉（5 檔高摩擦/顯著負期望/高度共線）：`/MES`（統計顯著虧損 `p=0.023`）、`/MBT`（佔全場 42% 手續費且 `Payoff 0.46`）、`/M6E`、`/M6J`、`/MNQ`；仍完整保留其合約規格於 `ASSET_CONFIG`，確保既有在倉部位持續享有裸倉停損守護、動態 ATR 保本追蹤止損、淨部位反向沖銷與空倉殘留 GTC 停損清掃。
- **🕒 消除歐盤低流動性假突破 (`scripts/daemon_auto_trader.py`)**：
  - 將 `/MCL` 與 `/MGC` 的 `allowed_sessions` 收斂為純 **`["US_RTH"]`**（移除 `LONDON` 歐盤開倉），回歸 NYMEX / COMEX 主流動性定價時段。
- **🛡️ 週末休市前夕禁開新倉保護窗 (`scripts/daemon_auto_trader.py`)**：
  - 新增 `is_weekend_entry_cutoff()`（台北時間週六 `03:00–05:00`，對應美東週五收盤前最後 2 小時），全面禁止週末前夕新開倉以規避 48 小時週末跳空風險。
- **🔬 Walk-Forward 歷史回測研究引擎 (`scripts/research_focus_backtest.py`)**：
  - 新增可重現之 4 檔主力 60 日 15M × 120 日 1H 無未來函數回測腳本（含真實來回手續費 + 雙邊 2 ticks 滑價 + 樣本內外 50/50 切分檢定）。
- **🚨 P0 緊急修復：期貨換月日跨合約誤單與爆倉防護 (`modules/ibkr_engine.py` & `scripts/daemon_auto_trader.py`)**：
  - 根因修復：`place_protective_stop_order()`、裸倉停損守護 (`5.6a`) 與淨部位智能沖銷 (`Position Netting`) 原先以 `make_contract(sym)` 重新解析合約，導致舊月到期合約（如 `2026-12-18` 到期之 `MCLF7 +4`）觸發防護與沖銷時，反覆誤送 `SELL` 單至次月 `MCLG7`，釀成 `-60` 口跨月異常曝險。
  - 新增 `is_contract_expiring_today_or_past()`、`is_matching_stop_for_position()`（強制 `conId` 一致）、`prepare_position_contract_for_order()`（嚴格沿用持倉原合約 `conId` 與到期月下單），並新增 `q_max × 2` 異常大部位自動沖銷鎖，杜絕換月日誤單與無控制市價倒貨。
- **🧪 擴充單元測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `test_phase_b_focus_universe_us_rth_and_weekend_cutoff` 與 `test_contract_rollover_conid_isolation`，全專案 **50 項單元測試 100% 通過**。

---

## [1.24.1] - 2026-12-17

### 📊 產業分頁新增免 AI 直覽「估值防呆散點圖 × 瓶頸條形圖」與預設展開供應鏈簡報

#### 新增與優化 (Added & Enhanced)
- **📈 擴充散點圖計量欄位 (`modules/atlas_client.py`)**：
  - 於 HTTP Live 與 SQLite `mode=ro` 降級模式同步輸出 `cycle_scatter_points`（涵蓋全部 `STANDALONE_EQUITY` 純業務標的之 `price_52w_position_pct`、`om_spread_pp = 當期營益率 − 跨週期均值`、市值、P/E、次產業與地緣標記）。
- **🖼️ 免問 AI 直接可視化研報區塊 (`views/tab_industry.py`)**：
  - 新增 `build_atlas_cycle_scatter_fig()`（76 家純業務「營益率週期超額 × 52W 價格位階」散點圖，紅點突顯 9 家 `CYCLICAL_PEAK_TRAP` 與左下角週期谷底標的，對數縮放氣泡）與 `build_atlas_bottleneck_bar_fig()`（Top 5 瓶頸橫向長條圖，自動區分 Live Ghosh VAaR 與離線單一獨家邊代理）。
  - 將供應鏈實證文字簡報改為預設直接展開顯示於圖表下方，開啟 `🏭 產業研究與個股圖表` 免點 AI 即可直接閱讀完整圖文簡報。
- **🧪 擴充圖表與數據單元測試 (`tests/test_atlas_client.py`)**：
  - 補齊 `cycle_scatter_points` 精確計算與 Plotly 雙圖表建構驗證，全專案 **48 項單元測試 100% 通過**。

---

## [1.24.0] - 2026-12-16

### 🔗 唯讀串接 Tech_Supply_Chain_Atlas 實體供應鏈研究報告與投資分析引擎

#### 新增與強化 (Added & Enhanced)
- **🔌 唯讀供應鏈研究轉接器 (`modules/atlas_client.py`)**：
  - 以本機 `Tech_Supply_Chain_Atlas` 為單一真相來源（不複製資料表、不重寫 Ghosh 模擬器、完全隔離自動交易與風控邏輯）。
  - 採用 **HTTP 優先（`timeout=2.5s`）＋ SQLite 嚴格唯讀 (`mode=ro`) 降級快照**架構：FastAPI 啟動時取用即時共單調 Ghosh 外溢 VAaR 與多階投組穿透；離線時優雅降級至 `atlas.db` 唯讀欄位（景氣高點陷阱、跨週期營益率、35 條出口管制、單一獨家邊結構代理與 1-hop 直連上游），並於研報明確揭露基準時間與口徑差異。
  - 實作嚴格標的口徑防呆與覆蓋率守恆：排除總經期貨 (`/MES`, `/MGC`, `/M6J` 等)、外匯、公債 (`TLT`) 與寬基 ETF，內建美股 ADR（`TSM → COMP_TSMC`、`ASML → COMP_ASML` 等）與多事業部主實體去重（`AAPL → COMP_APPLE`），強制揭露「已覆蓋部位 % vs 未覆蓋資產 %」。
  - 估值摘要嚴格區分 `STANDALONE_EQUITY` 與母公司綜合體 (`PARENT_EQUITY`)，標示 `CYCLICAL_PEAK_TRAP`（當期營益率遠高於跨週期均值之低 P/E 景氣高點假象）並附帶 LLM 反幻覺實證引用鐵律。
- **📊 自動排程產業研報升級 (`modules/industry_engine.py`)**：
  - 每 6 小時自動持久化至 `macro_daily_reports` 並寄送 Email 的 `每日產業與標的價格動態研報` 新增「全球半導體與 AI 供應鏈瓶頸與景氣位階摘要」章節，附完整例外隔離保護。
- **🤖 既有平台投研報告與 IC 會議升級 (`views/tab_industry.py` & `views/tab_audit.py`)**：
  - 不新增分頁、不嵌拓撲圖 iframe，直接將 Atlas 實證快照注入 `🏭 產業研究與個股圖表` 首席跨資產研究員 Agent（附預設收合之摘要預覽折疊區）與 `📝 稽核覆盤與 AI 投委會` 之 `🏛️ IC 聯席會議`、`🏭 產業鏈跨資產定價報告`（補齊即時 11 大板塊數據與自選觀察個股 / Atlas Preset / 帳戶唯讀口徑 X-Ray），並支援一鍵自動歸檔至歷史研報庫。
- **🧪 擴充自動化回歸測試 (`tests/test_atlas_client.py`)**：
  - 新增 8 項完整測試涵蓋口徑排除、ADR 去重與覆蓋率守恆、HTTP Live / SQLite `mode=ro` 降級 / 全離線保護、`industry_engine` 異常隔離與本機真實 `atlas.db` 唯讀冒煙測試，全專案 **48 項單元測試 100% 通過**。

---

## [1.23.1] - 2026-12-08

### 🔒 修復重連 `clientId` 隨機飄移、跨 Client 改單 `Error 103` 與空倉殘留 GTC 停損清掃

#### 修復與強化 (Fixed & Enhanced)
- **📌 固定主 `clientId` 重連策略 (`modules/ibkr_engine.py`)**：
  - 新增 `_preferred_client_id`、`is_client_id_conflict_error()` 與 `build_reconnect_client_id_candidates()`：移除隨機 `500–899` 備援 ID；當 IB Gateway 重啟發生一般連線拒絕/超時時不再跳號，僅在明確遭遇 `Error 326` 佔用衝突時才短暫嘗試備用 ID，且下次乾淨重連永遠回歸固定主 ID (`401`)，確保 GTC 舊單改單與撤單權限不遺失。
- **🛡️ 保本改單權限守衛與空倉殘留停損清掃 (`scripts/daemon_auto_trader.py`)**：
  - 新增 `can_modify_stop_order()`：保本追蹤止損修改前嚴格核對 `clientId` 權限，徹底杜絕跨 Client 改單觸發 `Error 103` 每 20 秒洗版重試。
  - 新增 `is_flat_orphan_standalone_stop()`：巡檢時若發現部位已平倉歸零、但交易所仍殘留同 Client 之獨立 (`parentId == 0`) GTC 停損單，自動撤銷以防止日後意外反向開立裸倉（不影響排隊中括號母單之子單）。
- **🧪 擴充單元測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `test_client_id_pinning_and_cross_client_stop_guards`，全專案 **40 項單元測試 100% 通過**。

---

## [1.23.0] - 2026-12-06

### 🛡️ 週度審計全面整改 (P0–P2)：GTC 全時段停損、裸倉守護、帳房修復、全品種濾網與 Gemini 配額防護

#### 關鍵安全與帳務修復 (P0 Fixed)
- **🛑 修復括號子單過期與盤外停損癱瘓 (`modules/ibkr_engine.py`)**：
  - 新增 `configure_bracket_order_params()`：母單維持 `tif="DAY"`，保護子單（停利/停損）全面改為 **`tif="GTC"`**，杜絕日結/跨日後停損單自動作廢導致隔夜裸倉。
  - 期貨合約（`FUT`/`CONTFUT`）強制啟用 **`outsideRth=True`**，根除歐盤/美盤前停損單卡死於 `PreSubmitted (whyHeld='trigger')` 釀成 `4x–6x` 預算爆虧之缺陷；美股現股 (`STK`) 依規定維持 `outsideRth=False`。
  - 新增 `place_protective_stop_order()` 支援為無保護部位單獨補掛 GTC 停損單；並為市價單與外匯平帳單補齊 `tif="DAY"` 及歐元應計負息清償計算。
- **🚨 新增裸倉停損守護 (`scripts/daemon_auto_trader.py`)**：
  - 新增 `compute_orphan_protective_stop()` 與 `Orphan Position Guard`：活躍盤面巡檢若發現任何在倉部位缺少正確平倉方向之有效停損單，自動依即時 ATR 與 `minTick` 補掛 GTC 保護停損（含 10 分鐘防連發冷卻）。
- **📒 修復 SQLite 三大生產會計與時區 Bug (`modules/database.py` & `modules/ibkr_engine.py`)**：
  - 移除 `record_execution_fill()` 與 `update_fill_commission_pnl()` 對 IBKR `realizedPNL` 重複扣除手續費之錯誤（IBKR 回報本身已扣雙邊費用，並同步修復本週 197 筆歷史帳目，精準對齊 `-$2,601.16`）。
  - `order_id` 掛單配對新增同品種比對 `_symbols_match()`（相容 `/M6J`↔`/MJY`），杜絕 IB Gateway 重啟後 `orderId` 重置造成 `/MJY` 覆寫 `/MBT` 並偽造假虧損（並已清理 `id=624, 698` 兩筆受污染紀錄）。
  - 新增 `resolve_execution_timestamp_taipei()` 防護 `ib_insync` 即時 `execDetails` `-8h` 時區偏移，恢復美盤午後單日硬熔斷精準度。

#### 策略風控與配額優化 (P1 & P2 Enhanced)
- **📐 全品種 15M ADX 濾網與移除 `NEUTRAL` 強推開倉 (`scripts/daemon_auto_trader.py`)**：
  - 將 `15M ADX >= 20` 震盪攔截從僅限 `/MNQ` 推廣至全 9 檔資產（且淨部位沖銷優先執行不受新開倉濾網阻擋，並加設 120 秒防重複平倉鎖）。
  - 廢除 `NEUTRAL` 技術體制下以宏觀新聞情緒強行開倉的覆寫邏輯，情緒專注透過 `risk_multiplier` 調節部位規模。
- **🎯 動態 ATR 保本追蹤止損與 `TLT` 限倉保護 (`scripts/daemon_auto_trader.py`)**：
  - 以 `compute_dynamic_breakeven_params()`（`max(1.5*ATR, 0.85*min_sl)` 觸發、鎖利 `max(0.25*ATR, 2*tick)`）取代硬編碼門檻，解決 `/MGC` `+$10` 雜訊過早掃保本的負偏態陷阱。
  - 下調 `TLT` 最大規模 `q_max` 至 `300` 股（時段上限 2 次），並新增 `04:00–05:00 TST` 美股收盤前 60 分鐘禁開現股新倉保護窗 (`is_equity_close_cutoff`)。
- **🤖 Gemini 429 配額退避與標題快取 (`modules/sentiment_engine.py` & `scripts/daemon_auto_trader.py`)**：
  - 新增前 8 則新聞標題 SHA-256 快取（3 小時內標題未變動直接複用，零 API 消耗）與 429 配額 2 小時退避冷卻，同時記錄明確 `fallback_reason`。
  - 守護進程活躍盤面情緒輪詢由 30 分鐘調為 60 分鐘，休市/結算時段不再空耗 LLM 配額。
- **🧪 擴充自動化回歸測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `TestWeeklyAuditP0P1P2Fixes`（6 項完整測試涵蓋全部 P0–P2 修復），全專案 **39 項單元測試 100% 通過**。

---

## [1.22.3] - 2026-12-05

### 🔌 修復 IBKR API Client 連線洩漏與 Streamlit 熱重載孤兒 Socket 問題 (Singleton Connection Pool & Reload Safety)

#### 修復與優化 (Fixed & Enhanced)
- **♻️ 進程級單例連線複用與跨重載保護 (`modules/ibkr_engine.py`)**：
  - 將 `_engine_instance` 升級為掛載於 `sys._pqf_ibkr_engine_registry` 的進程級連線註冊表（按 `port` 複用），徹底解決 `app.py` 執行 `importlib.reload(modules.ibkr_engine)` 時清空單例並遺留孤兒連線之問題。
  - 同進程、同執行緒中各子模組（如情緒矩陣 `450`、新聞模組 `460`、宏觀分頁 `470`）直接複用既有活躍主連線（如 AutoTrader `401` 或 Streamlit `10`），不再重複開啟多個 API Client。
  - 新增執行緒歸屬檢查 (`_owner_thread_id`)、`disconnect()` 無條件底層清理與 `atexit` 進程退出自動釋放機制：換執行緒、斷線重建或 `force_new=True` 前必定先安全關閉舊 Socket，消除 `FinWait1` 殭屍連線與 `Error 326` 隨機 ID 膨脹。
- **🧪 新增回歸測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `test_ibkr_engine_singleton_reuse_and_reload_no_socket_leak` 驗證跨子模組複用、`importlib.reload` 保活與跨執行緒安全釋放，全套 33 項單元測試 100% 通過。

---

## [1.22.2] - 2026-12-04

### 🎯 實盤委託合規熱修：CME 微型日圓跳動點校正、保本停損規整與重連報價防呆 (Execution Tick & Reconnect Compliance)

#### 修復與優化 (Fixed & Enhanced)
- **📏 修正 `/M6J` (`MJY`) CME 微型日圓期貨最小跳動點 (`scripts/daemon_auto_trader.py` & `modules/ibkr_engine.py`)**：
  - 經實盤向 IBKR `reqContractDetails` 校驗確認 `MJY` 官方真實 `minTick = 1e-06`（6 位小數），修正原先誤套大日圓 `0.0000005`（7 位）導致 `0.0062345` 等尾數委託觸發 `Warning 110` 與子單 `Error 135` 全面作廢之實盤缺陷。
- **🛡️ 保本追蹤停損價強制貼齊交易所跳動點 (`scripts/daemon_auto_trader.py`)**：
  - 新增 `round_price_to_tick()` 並導入自適應保本追蹤停損計算，修正 `/MBT`（`minTick=5.0`）改單送出 `51389.9` 等非合法跳動點價位之問題（自動規整為 `51390.0`）。
- **📡 重連成功自動宣告延遲報價模式 Type 3 (`modules/ibkr_engine.py` & `scripts/daemon_auto_trader.py`)**：
  - 於 `IBKREngine.connect()` 成功後立即自動執行 `reqMarketDataType(3)`，並在保本追蹤停損區塊雙重防護，徹底消除 IB Gateway 重啟重連首輪連發 `Error 354`。
- **⏱️ 淨部位沖銷市價單補上 `tif="DAY"` (`scripts/daemon_auto_trader.py`)**：
  - 消除 TLT 與期貨平倉時觸發 `Error 10349: Order TIF was set to DAY based on order preset` 之噪音告警。
- **🧪 擴充單元測試 (`tests/test_audit_remediation.py`)**：
  - 新增 `/M6J` `minTick` 與 `/MBT` / `/MGC` / `/MES` 保本停損跳動點規整測試，全專案 32 項單元測試 100% 通過。

---

## [1.22.1] - 2026-12-03

### 🪟 修復 Watchdog 背景啟動 IB Gateway 時視窗開在隱藏虛擬桌面問題 (Interactive Desktop Projection)

#### 修復與優化 (Fixed & Enhanced)
- **🖥️ 顯式投射 IB Gateway 至使用者主桌面 `WinSta0\Default` (`scripts/watchdog_ibgateway.py`)**：
  - 新增 `spawn_on_interactive_desktop()`，改採 Win32 `CreateProcessW` 並將 `STARTUPINFOW.lpDesktop` 鎖定為 `WinSta0\Default`。
  - 徹底解決 Watchdog 執行於背景虛擬桌面（如 CLI 終端機沙盒桌面）時，雖成功於 `13:15` 自動登入與連線交易、但 IB Gateway 視窗未顯示在使用者工作列之困擾。
  - 優化排程冷重啟時的進程清理日誌文字，明確區分定時維護與異常假死。
- **🧪 新增回歸測試 (`tests/test_watchdog.py`)**：
  - 新增 `test_11_spawn_on_interactive_desktop` 驗證主桌面進程投射，全套 30 項單元測試 100% 通過。

---

## [1.22.0] - 2026-12-02

### 🧟 里程碑：Watchdog v2 假活著死鎖自癒、平日 13:15 定時冷重啟與 IBKR API 請求超時鎖 (Zombie Self-Healing & Scheduled Cold Restart)

#### 核心新增與架構升級 (Added & Enhanced)
- **⏰ 平日每日 13:15 預防性冷重啟排程 (`scripts/watchdog_ibgateway.py` & `run_gateway_watchdog.bat`)**：
  - 新增 `should_trigger_daily_cold_restart()` 與 CLI 參數 `--daily-restart HH:MM`（預設 `13:15` 台北時間，週一至週五執行，每日鎖定單次並具 20 分鐘防重啟震盪保護）。
  - 主動終止舊 Gateway Java 進程並由 IBC 執行完整冷登入，不受內建 `AutoRestart` 被錯誤彈窗卡死之限制。
- **🧟 假活著（Half-Dead Zombie）雙軌偵測與 30 秒自動冷重啟 (`scripts/watchdog_ibgateway.py`)**：
  - 徹底解決「IBKR 遠端斷線（`Error 1100`）且彈出 `Unrecognized Username or Password` 鎖死，但本機 Port 7497 仍開著導致 Watchdog 誤報健康」之致命盲區。
  - **視窗層偵測 (`is_fatal_auth_dialog`)**：偵測 `Unrecognized Username or Password`、`Log In`、`Re-login is required` 等認證死鎖對話框持續逾 30 秒，立即無視 Port 7497 狀態發動完整冷重啟（同時維持連續 3 次失敗即 15 分鐘防鎖號保護）。
  - **應用層 L7 心跳交叉驗證 (`check_daemon_heartbeat_stale`)**：當 AutoTrader 進程存活但 `daemon_status.json` 心跳凍結逾 180 秒，主動判定遠端通道假死並觸發自癒。
- **⏱️ IBKR Socket 請求超時防護鎖 (`modules/ibkr_engine.py`)**：
  - 連線初始化強制設定 `self.ib.RequestTimeout = 20.0`（取代 `ib_insync` 預設 0 秒無限期等待），杜絕遠端斷線時交易主循環無限掛起。
- **🖥️ 看板顯示平日定時冷重啟與自癒狀態 (`views/tab_daemon.py`)**：
  - Watchdog 狀態列同步顯示平日定時刷新時間（`13:15`）、累計冷重啟次數與假死異常狀態。
- **🧪 擴充單元測試套件 (`tests/test_watchdog.py`)**：
  - 新增定時冷重啟窗口、認證死鎖視窗與 L7 心跳停滯共 3 組回歸測試，全專案 29 項單元測試 100% 通過。

---

## [1.21.1] - 2026-12-02

### 🔧 實盤日誌缺陷快速熱修與可觀測性補完 (Production Hotfix & Watchdog Dashboard)

#### 修復與優化 (Fixed & Enhanced)
- **🐛 修復 Watchdog 自動重啟觸發 Windows `WinError 87` 與殘留進程問題 (`scripts/watchdog_ibgateway.py`)**：
  - 移除互斥之 `DETACHED_PROCESS` 旗標，改採合法單一 `CREATE_NEW_CONSOLE` (`get_launch_creationflags()`)，解決今日清晨自動重啟連續 3 次報錯 `[WinError 87] 參數錯誤` 之致命缺陷。
  - 進程查詢改採 `Win32_Process` 命令列過濾（僅鎖定 IB Gateway / IBC Java 進程），並於 Port 7497 逾時重啟前自動清理無回應之殘留 Java 進程（`terminate_stale_ib_java_processes`）。
  - 修正重試次數與冷卻解除狀態機，並新增 `total_dismissed_popups` 累計攔截計數。
- **🛑 修復陳舊掛單刷新「逾時 10 億分鐘」溢位與 `Error 10147` 無限撤單迴圈 (`scripts/daemon_auto_trader.py`)**：
  - 新增 `resolve_order_submission_time()` 過濾 `datetime.min`（西元 1 年）哨兵值，根除逾時顯示 `1,065,527,949.5 分鐘` 之數值溢位。
  - 新增 `can_manage_stale_order()` 權限守門：僅刷新屬於本進程 `clientId`（或 master `0`）、非 `PendingCancel` 且重試次數未達上限（預設 2 次）之母單；同步套用至淨部位沖銷撤單，徹底阻斷 `Error 10147` 洗版與 521 MB 日誌爆炸。
- **📐 修復 `/M6J` 微型日圓期貨 ATR 被四捨五入歸零 (`scripts/daemon_auto_trader.py` & `views/tab_daemon.py`)**：
  - 新增 `round_asset_atr(atr, dec)`，對 7 位小數報價商品保留完整精度（`max(5, dec)`），並修正 yfinance 下載異常時之 ATR 預設值為商品專屬尺度，消除 `/M6J` `atr = 0.0` 問題。
  - 前台 9 大資產矩陣依各商品 `dec` 動態格式化 ATR、遲滯帶與報價小數位。
- **🖥️ Streamlit 看板整合 Watchdog 外層守護狀態列 (`views/tab_daemon.py`)**：
  - 新增 `read_watchdog_status()`，即時呈現 Watchdog PID、Port 7497 監聽狀態、防鎖號冷卻倒數、累計攔截彈窗次數與一鍵啟動按鈕；強化 Windows `is_pid_alive()` 採用 `GetExitCodeProcess == STILL_ACTIVE` 精確檢驗。
- **🧪 擴充回歸單元測試 (`tests/test_watchdog.py` & `tests/test_audit_remediation.py`)**：
  - 新增 5 項針對本次熱修的回歸測試，全套 26 項單元測試 100% 通過。

---

## [1.21.0] - 2026-11-30

### 🛡️ 里程碑：IB Gateway 外層獨立守護進程 (Outer Watchdog)、阻塞性彈窗自動消除與防鎖號熔斷上線 (Outer Watchdog & Dialog Automation)

#### 核心新增與架構落地 (Added & Architecture)
- **🤖 IB Gateway 獨立外層守護進程 (`scripts/watchdog_ibgateway.py` & `run_gateway_watchdog.bat`)**：
  - 實作無人值守外層監控中樞，定時探測本地 Java 進程存活性與 Port 7497 監聽狀態。
  - 當 Port 7497 斷線超過容忍門檻（45 秒），自動呼叫 `C:\IBC\StartGateway.bat` 執行自癒重啟。
- **🧹 Win32 API 跨 Session 阻塞性宣傳彈窗自動消除引擎 (Issue #382 Resolution)**：
  - 掛載至 `winsta0\default` 互動桌面，以純 Python `ctypes` 枚舉系統頂層視窗。
  - 精確鎖定標題為 `Gateway`、`Bulletin` 或宣傳廣告之阻塞性對話框（`SunAwtDialog`），自動發送 `WM_CLOSE`（`0x0010`）信號予以平滑關閉，徹底根除官方廣告卡死自動登入之長年缺陷。
- **🚨 防暴力破解與帳號鎖死熔斷保護 (Anti-Lockout Circuit Breaker)**：
  - 嚴格追蹤連續重啟失敗次數；若連續 3 次無法順利拉起服務，立即觸發 15 分鐘（900 秒）安全冷卻保護期，杜絕狂暴重試導致 IBKR 官方永久凍結帳號。
- **⏸️ 每日清晨 06:28 ~ 06:33 IBC 原生重啟排程豁免窗口**：
  - 在每日例行重啟窗口內主動進入觀察靜默期，禮讓 IBC 原生 Auto-Restart 流程，杜絕競爭衝突。
- **📊 全域狀態持久化與桌面捷徑 (`watchdog_status.json` & 桌面批次檔)**：
  - 即時輸出心跳與探針指標至 `watchdog_status.json`；於使用者桌面建立一鍵啟動批次檔。
- **🧪 5 項自動化單元測試全數通過 (`tests/test_watchdog.py`)**：
  - 覆蓋靜默窗口邊界、端口探針、特徵比對與防鎖號狀態機，保證 100% 可重現性。

---

## [1.20.0] - 2026-11-29

### 🛡️ 里程碑：實盤審計重大缺陷修復、成交回報事件綁定、CME 微型外匯期貨遷移與 Bad-Tick 防禦過濾 (Production Audit Remediation & Defense Suite)

#### 核心新增與架構修復 (Added & Fixed)
- **⚡ IBKR 成交回報（`execDetails` & `commissionReport`）即時回呼與原子性入庫 (`modules/ibkr_engine.py` & `modules/database.py`)**：
  - 廢除舊版下單即以限價預估成交之缺陷，全面綁定 IBKR 原生 `execDetailsEvent` 與 `commissionReportEvent` 回呼事件。
  - `trade_logs` 資料庫表擴充結構：新增 `order_id`、`exec_id`、`price`、`quantity`、`commission` 等欄位，確保真實撮合價格、成交時間與佣金成本原子性落盤。
- **🚨 單日最大虧損（-1.5% NAV）硬熔斷實作校正 (`scripts/daemon_auto_trader.py` & `modules/database.py`)**：
  - 修復 `get_today_realized_pnl()` 漏計 `action='SELL'` 實現損益之嚴重漏洞。
  - 實裝保守雙軌比對機制：同時比對 SQLite 本地成交累計損益與 IBKR 帳戶摘要之 `realized_pnl`，強制取兩者較差值（$\min(PnL_{\text{DB}}, PnL_{\text{IB}})$），破標立即凍結所有新開倉與沖銷。
  - 修復熔斷跨日鎖定旗標，確保每日午夜（00:00 台北時間）自動平滑重置熔斷狀態。
- **💱 CME 微型外匯期貨全面遷移 (`modules/ibkr_engine.py`, `scripts/daemon_auto_trader.py` & `views/tab_daemon.py`)**：
  - 全面將歐元與日圓交易標的由 IDEALPRO 現貨實體交割（`CASH`）升級遷移至 CME 微型外匯期貨：微型歐元 `/M6E`（乘數 12,500）與微型日圓 `/M6J` / `MJY`（乘數 1,250,000）。
  - 徹底杜絕實體現貨外幣負債所衍生之隔夜拆借融資利息（Margin Interest Debt）。
- **⚖️ 雙向外匯現金餘額自動軋平引擎 (`scripts/rebalance_fx_balances.py` & `modules/ibkr_engine.py`)**：
  - 實作 `flatten_fx_cash_balances()`，自動辨識各幣別負債（如 -60,000 EUR）與過剩資產（如 +18,949,770 JPY），以標準手數與跳動點透過 IDEALPRO 掛單自動軋平歸零至 USD 本位。
  - 支援 `--dry-run` 模擬試算與 `--execute` 實盤直送。
- **🛡️ 防禦性異常報價過濾器 (Bad-Tick Anomaly Filter - `scripts/daemon_auto_trader.py`)**：
  - 實作 `extract_safe_market_price()`：嚴格校驗買賣盤價差合法性（Bid $\le$ Ask），並引入基準偏離安全閥（美債/外匯最大偏離 3.0%，股票指數 15.0%）。
  - 阻斷如 TLT 81.4 跌至 40.75 等行情源異常單一 Tick 觸發非理性停損平倉。
- **📐 期貨合約移動停損單位成本換算修正 (`scripts/daemon_auto_trader.py`)**：
  - 修正 IBKR API 對於期貨回傳 `pos.avgCost` 包含合約乘數之結構特性，以 `entry_price = pos.avgCost / mult` 換算合約單價，解決因單位錯位導致期貨移動停損無法正常追蹤之嚴重缺陷。
- **📊 每日/每週投研郵件排程計量動態計算重構 (`scripts/daily_report_dispatcher.py`)**：
  - 廢棄寫死靜態檔案讀取，改為直接查詢 live SQLite 資料庫動態計算損益。
  - 完整適配多資產期貨乘數與間接匯率除數定價，自動根據資產類別動態格式化小數位數。
- **⏸️ 週末全時段休市保護與 Windows 記錄檔安全輪轉 (`scripts/daemon_auto_trader.py`)**：
  - 新增 `WEEKEND_CLOSED` 交易時段狀態（週六 05:00 ~ 週一 07:00 台北時間），全時段自動抑制掛單與無效重試。
  - 實裝 `SafeRotatingFileHandler` 具備 Windows 檔案鎖衝突自動降級 copy-truncate 機制，安全切分巨量日誌。
- **🧪 16 項單元測試套件全數通過 (`tests/test_audit_remediation.py`)**：
  - 針對壞報價過濾、期貨成本乘數換算、時段判定、熔斷判定等 16 個關鍵邏輯建立自動化測試，100% 綠燈通過。

---

## [1.19.0] - 2026-11-22

### 📰 里程碑：TWS Generic Tick 292 原生新聞流、Loughran-McDonald 財經詞典即時情緒矩陣與美國國債券支援 (TWS Real-time News Stream & Lexicon Sentiment Matrix)

#### 核心新增與架構升級 (Added & Enhanced)
- **📡 TWS Generic Tick 292 原生新聞串流整合 (`modules/ibkr_engine.py` & `modules/news_fetcher.py`)**：
  - 透過 IBKR Socket 訂閱 Tick 292 即時新聞串流廣播，毫秒級監聽彭博、道瓊、路透新聞標題與文章 ID。
  - 實作自動文章內容拉取與 SQLite 原生新聞快取庫（`tws_news_cache`），杜絕依賴外部爬蟲之斷流風險。
- **📚 Loughran-McDonald 財經專業情感詞典即時評分中樞 (`modules/news_sentiment_scorer.py` & `modules/sentiment_engine.py`)**：
  - 捨棄通用英文 NLP 詞庫，全面導入華爾街計量專用之 Loughran-McDonald 情感詞典（負面詞、正面詞、不確定性、法律訴訟與情態強弱）。
  - 實作黑天鵝外生衝擊偵測器（Geopolitical Shock / Liquidity Crisis），即時調節全域風險乘數（`risk_multiplier`）。
- **📊 雙支柱市場隱含情緒矩陣 (`modules/market_sentiment_matrix.py` & `modules/database.py`)**：
  - 結合「文本情緒得分（News Text Sentiment）」與「市場隱含情緒（VIX 期限結構、股債比值、美元信用利差）」，輸出動態加權複合情緒指標。
- **🖥️ 前台原生新聞專題看板與內嵌閱讀器 (`views/tab_macro.py` & `views/tab_daemon.py`)**：
  - 即時展示 TWS 原生快訊，點擊直接展開新聞全文與計量詞頻分析報告。
  - 前台計量對沖解讀改採高對比淺色色塊橫條（High-Contrast Light Strips），徹底杜絕深淺模式錯位。
- **🏛️ 美國政府固定收益公債合約支援 (`modules/ibkr_engine.py`)**：
  - 在 `make_contract` 中原生擴充支援 `BOND` 證券類型，為宏觀利率與曲線調控提供實盤介面。

---

## [1.18.0] - 2026-11-20

### ⚖️ 里程碑：風險平價波動率頭寸規模、股票組合 Beta 約束與雙模態動量突破 (Risk Parity Sizing & Portfolio Beta Constraints)

#### 核心新增與模型優化 (Added & Enhanced)
- **📐 風險平價波動率頭寸規模模型 (Risk Parity Volatility Sizing - `scripts/daemon_auto_trader.py`)**：
  - 以每筆交易錨定固定風險預算 $200 USD（約佔總 NAV 0.02%），根據 14 期 ATR 與各資產保證金乘數動態推導開倉口數：
    $$Q = \text{clamp}\left(\left\lfloor \frac{\text{Target Risk}}{\text{SL Dist} \times \text{Multiplier}} \right\rfloor, Q_{\min}, Q_{\max}\right)$$
  - 杜絕齊頭式單一合約下單，實現波動率反比的均勻風險配置。
- **🛡️ 投組股票指數 Beta 總敞口硬約束 (Portfolio Equity Beta Constraint - `scripts/daemon_auto_trader.py`)**：
  - 針對 `/MES`, `/MNQ`, `/M2K` 三大股票指數期貨，實施同方向合併總口數上限約束（`MAX_TOTAL_INDEX_CONTRACTS = 4`），嚴防高相關性股票資產疊加導致單邊曝險超標。
- **🚀 超強單邊雙模態突破機制 (Dual-Mode Momentum Entry - `scripts/daemon_auto_trader.py`)**：
  - 當 ADX 展現超強動量趨勢（$\text{ADX} \ge 35$）且均線斜率呈陡峭發散時，動態啟動雙模突破掛單，貼近現價抓取強勢趨勢波段。
- **⏰ 每日投研報告固定於 21:00 台北時間定錨派發 (`scripts/daily_report_dispatcher.py`)**：
  - 採用牆鐘時間鎖定（Wall-Clock 21:00 TST），並引入日期鎖狀態防重派機制，保證美股開盤前準時送達投研摘要。

---

## [1.17.0] - 2026-11-18

### 🔬 里程碑：微觀結構全面精進——體制遲滯帶、自適應進場緩衝、智能部位沖銷與時段感知風控 (Market Microstructure & Session-Aware Budgeting)

#### 核心新增與演算法精進 (Added & Microstructure)
- **〰️ 體制切換遲滯帶 (Hysteresis Band $\pm 0.25 \cdot \text{ATR}$ - `scripts/daemon_auto_trader.py`)**：
  - 在 50 EMA 基準線上外加上下 $\pm 0.25 \cdot \text{ATR}$ 緩衝通道，徹底消除價格在均線微幅震盪時產生的過度頻繁多空翻轉與假突破磨損。
- **🎯 ADX 動態自適應進場緩衝 ($k_1(\text{ADX})$ - `scripts/daemon_auto_trader.py`)**：
  - 當 $\text{ADX} \ge 30.0$ 強趨勢時收縮 $k_1$，貼近現價避免踏空；當 $\text{ADX} \le 20.0$ 震盪整理時放大 $k_1$，要求深幅回調提高安全邊際。
- **🔄 淨部位智能沖銷機制 (Position Netting Engine - `scripts/daemon_auto_trader.py`)**：
  - 當系統產生反向體制信號時，優先發送市價單平反向庫存，杜絕期貨多空雙向鎖倉與保證金浪費。
- **🔢 交易所跳動點整數倍規整算法 (Tick Size Rounder - `modules/ibkr_engine.py` & `scripts/daemon_auto_trader.py`)**：
  - 內建各合約最小跳動點四捨五入算法（如 `/MBT` 5.0、`/MES` 0.25、`/MGC` 0.10、`EURUSD` 0.00005），根除小數點精度違規導致之 `Error 135` 報錯。
- **🕒 時段感知風險預算與活躍時段過濾器 (Session-Aware Budgeting & Active Hours Filter - `scripts/daemon_auto_trader.py`)**：
  - 劃分 `ASIA`（亞洲盤）、`LONDON`（倫敦歐洲盤）、`US_RTH`（美股常規盤）、`US_ETH`（美股電子盤）四個獨立時段。
  - 各商品僅在其高流動性時段開倉（例如歐美外匯與原油僅在倫敦與美盤掛單），各時段配置獨立交易配額，時段交接時自動重置。

---

## [1.16.0] - 2026-11-16

### 🌐 里程碑：9 大全資產覆蓋拓展、14 期 ATR 動態自適應定價中樞與多空雙向狀態機 (Multi-Asset Expansion & Dynamic ATR Engine)

#### 核心新增與模型落地 (Added & Models)
- **🌍 9 大核心商品跨資產覆蓋拓展 (`scripts/daemon_auto_trader.py` & `modules/ibkr_engine.py`)**：
  - 覆蓋標的擴充至：`/MES` (微型標普)、`/MNQ` (微型那指)、`USDJPY` (日圓套息)、`/MGC` (微型黃金)、`EURUSD` (歐美外匯)、`/MCL` (微型輕原油)、`TLT` (長天期公債)、`/M2K` (微型羅素2000)、`/MBT` (微型比特幣)。
  - 涵蓋股票 Beta、科技成長、小盤規模、實質利率、去美元化、能源滯脹、長存續期減震與全球貨幣流動性全光譜。
- **📏 14 期 Wilder ATR 動態自適應定價中樞 (Priority 1: ATR Dynamic Pricing Engine)**：
  - 告別固定點數停損停利，全面改採 $k_1 \cdot \text{ATR}$（進場緩衝）、$k_2 \cdot \text{ATR}$（動態停損）與 $k_3 \cdot \text{ATR}$（動態獲利），自適應當前市場波幅擴張與擠壓。
- **🔁 多空雙向 50 EMA 體制狀態機與對稱保本追蹤止損 (Priority 2: Long/Short Regime Engine)**：
  - 實現多頭回調做多、空頭反彈做空之對稱交易邏輯；持倉浮盈達 50% TP 目標時，多空雙向自動平移 Stop Order 至開倉保本價。
- **📈 前台 9 大多元資產體制矩陣看板與 30 日滾動相關性熱圖 (Priority 3: Risk Dashboard & Correlation Heatmap - `views/tab_daemon.py`)**：
  - 整合 `views/tab_daemon.py`，展示 9 大資產實時 ATR、ADX、體制狀態與動態掛單參數；Plotly 動態繪製跨資產滾動協方差與相關性矩陣。

---

## [1.15.0] - 2026-11-15

### 📬 里程碑：自動化每日/每週投研郵件派發系統、ADX 體制濾網與黃金外匯擴展 (Automated Dispatcher & ADX Regime Filtering)

#### 核心新增與優化 (Added & Enhanced)
- **📧 自動化每日/每週交易報告郵件派發系統 (`scripts/daily_report_dispatcher.py`)**：
  - 整合 Gmail SMTP SSL/TLS 安全加密通訊，定時自動向投資人與投委會派發當日交易日誌、損益歸因、持倉結構與宏觀洞見。
  - 支援週日派發每週覆盤總結報告，並自動根據當前星期進行週報/日報智慧路由。
- **🛡️ 15M ADX 趨勢體制過濾器 (`scripts/daemon_auto_trader.py`)**：
  - 當 14 期 $\text{ADX} < 20$ 時判定為中性窄幅震盪，強制壓制動量突破開倉，有效杜絕假突破洗盤磨損。
- **🔒 自適應保本追蹤止損機制 (Adaptive Break-even Trailing Stop)**：
  - 監控進行中部位，浮盈達 50% 時自動將 IBKR 止損單修訂至開倉成本價，全面鎖定無風險交易。
- **🔇 美股正規開盤前 10 分鐘噪聲靜默期**:
  - 22:30 ~ 22:40 台北時間實施下單靜默，規避現貨開盤瞬間的非理性跳空震盪與極端滑點。
- **🥇 多元資產擴展至黃金與歐美外匯 (`/MGC`, `EURUSD`)**：
  - 正式將 COMEX 微型黃金期貨與 IDEALPRO 5 位小數外匯接入背景自動交易守護進程。

---

## [1.14.0] - 2026-11-13

### 🛡️ 里程碑：守護進程穩定性大幅強化、TWS 斷線自癒循環與逾時掛單動態刷新 (Resilient Reconnect & Stale Order Management)

#### 核心新增與修復 (Added & Fixed)
- **🔌 TWS 斷線自癒機制 (Resilient Auto-Reconnect Loop - `scripts/daemon_auto_trader.py`)**：
  - 針對 IB Gateway / TWS 深夜每日伺服器例行維護斷線，實作智慧重連退避循環（30 秒間隔輪詢），通訊恢復後無縫接軌繼續交易，杜絕進程崩潰退出。
- **🔁 Client ID 衝突自動輪詢重試 (Error 326 Collision Retry - `modules/ibkr_engine.py`)**：
  - 當遇到本地多進程搶佔同一 Client ID 時，自動在候選 ID 池中逐一嘗試，達成毫秒級平滑連線。
- **⏱️ 20 分鐘逾時單動態撤單刷新 (Stale Order Dynamic Refresh with Spatial Drift)**：
  - 偵測掛單超過 20 分鐘且市場現價偏離超過閾值之未成交死單，自動發起撤單重評估，釋放保證金並保持資金流動性。
- **⚡ 實時報價容錯與前台即時指標綁定 (`app.py` & `scripts/daemon_auto_trader.py`)**：
  - 強化 Tick 報價提取之 NaN 容錯機制；將平台頂部導覽列之資產淨值、當日損益與保證金佔用率即時動態綁定至 live TWS 帳戶資料。

---

## [1.13.0] - 2026-11-11

### 🤖 里程碑：全自動背景交易守護進程、解耦情緒核心與產業定價矩陣正式落地 (Autonomous Trading Daemon & Decoupled Quant Ecosystem)

#### 核心新增與工程落地 (Added & Architecture)
- **🤖 全自動背景監控交易守護進程 (`scripts/daemon_auto_trader.py` & `run_daemon.bat`)**：
  - 實作 24 小時無人值守定時輪詢守護進程，自動監控 TWS 模擬交易帳戶（Port 7497）。
  - **三道多層級風控安全閥**：單日 -1.5% 總淨值硬熔斷（DLL）、標的 30 分鐘冷卻期（防洗盤過度交易）、部位名目曝險上限。
  - **心跳與狀態對齊**：輸出 `daemon_status.json`，支援 TWS 斷線自動重連與活動委託原子性對齊。
- **🌐 宏觀情緒核心與可插拔架構 (`modules/sentiment_engine.py` & `docs/SENTIMENT_ENGINE_SPEC.md`)**：
  - 定義並封裝標準數據契約（`sentiment_score`, `volatility_shock_flag`, `risk_multiplier`）。
  - 現行由「Yahoo Finance / Google News RSS + Gemini-3.6-flash」與詞典啟發式雙重備援驅動。
  - **自建模型熱插拔接口**：在 `docs/SENTIMENT_ENGINE_SPEC.md` 中詳細定義未來使用者自建深度學習模型或外部平台的替換步驟。
- **📊 產業研究與標的價格動態定價引擎 (`modules/industry_engine.py`)**：
  - 定期拉取 11 大 S&P 板塊與核心資產（SPY, QQQ, NVDA, TLT, GLD）最新價格。
  - 實作「超買過熱懲罰機制 (Overbought Penalty)」：結合 50MA Z-Score 與 14D RSI，防止在高估值泡沫點位追高好產業。
  - 分析結果自動存入 SQLite 研報庫（`macro_daily_reports`）。
- **🖥️ 旗艦前端專屬看板整合 (`views/tab_daemon.py` & `app.py`)**：
  - 新增首頁「🤖 全自動交易看板」：一鍵啟停背景進程、一鍵單次輪詢、一鍵全面撤單。
  - 實時展示情緒儀表、產業價格矩陣、今日交易結果明細（Execution Blotter）與歷史研究報告瀏覽器。

---

## [1.12.0] - 2026-11-11

### 🎯 里程碑：三大日內量化策略實盤模擬括號單全數掛單成功 (Live TWS Bracket Order Deployment)

#### 核心優化與下單實測 (Execution & Enhancements)
- **⚡ CME 微型期貨與外匯括號單 TIF（Time In Force）協定修復**：
  - 修復 IBKR 期貨委託必須指定 `TIF='DAY'` 之規則限制（避免 TWS 預設規則阻斷 `Error 10349`）。
  - 在 `modules/ibkr_engine.py` 括號單建構函式中強制同步 Parent、Take Profit、Stop Loss 三筆子單之 TIF，達成 IBKR 撮合引擎的原子性送單。
- **🚀 三大量化策略全自動掛入 TWS 模擬伺服器 (帳號 DUR346381)**：
  - **策略 1（/MES 日內 VWAP 均值回歸）**：買進 1 口 `/MES`，限價 $7610.00，停利 $7632.50，伺服器硬停損 $7595.00（OrderId: 16, 17, 18）。
  - **策略 2（/MNQ 開盤 15M 動量突破）**：買進 1 口 `/MNQ`，限價 $28350.00，停利 $28416.00，伺服器硬停損 $28320.00（OrderId: 20, 21, 22）。
  - **策略 3（USD/JPY 倫敦突破 Carry）**：買進 10,000 單位 `USD/JPY`，限價 ¥159.50，停利 ¥160.00，伺服器硬停損 ¥159.25（OrderId: 24, 25, 26）。
- **📊 委託狀態即時驗證**：
  - 經由 `ib.openTrades()` 雙向確認：3 筆 Parent 限價單處於 `Submitted` 活躍掛單狀態，6 筆子單處於 `PreSubmitted`（由母單成交後自動觸發）守護狀態。

---

## [1.11.0] - 2026-11-10

### 🚀 里程碑：Interactive Brokers (IBKR) API 實盤模擬交易引擎與 TWS 直送下單正式上線

#### 新增與優化 (Added & Enhanced)
- **🔌 核心 IBKR Socket 交易引擎實作 (`modules/ibkr_engine.py`)**：
  - 基於 `ib_insync` 封裝高可用 Socket 介面，安全對接本地 TWS / IB Gateway 模擬交易通訊埠（Port 7497）。
  - **實時資產與保證金同步**：自動獲取真實模擬帳號（`DUR346381`）、淨資產（NetLiquidation $1,000,000 USD）、總購買力 ($4,000,000 USD) 與持倉明細。
  - **合約智能解析 (Contract Qualifier)**：原生相容 CME 微型期貨連續合約 (`/MES`, `/MNQ`, `/MGC`)、美股現貨/ETF (`SPY`) 與即期外匯 (`USD/JPY`)。
  - **機構級全自動括號單 (Bracket Orders)**：Parent 限價單與伺服器端 Stop-Loss、Take-Profit 三聯單一次性原子送出，保證本地斷線時硬停損仍由 IBKR 主機執行。
- **🏛️ 側邊欄即時連線控制台與資金同步 (`app.py`)**：
  - 新增「📡 IBKR 模擬交易連線」卡片，自動辨識本地 TWS 運行狀態並顯示帳號、即時淨值與購買力。
  - 支援「🔄 一鍵同步資金」：將 TWS 真實淨值直接注入全域資本配置控制台與風控看板。
- **🧪 板塊調倉單一鍵直送 TWS (`views/tab_backtest.py`)**：
  - 新增「🚀 直送 IBKR 模擬帳戶實盤下單」按鈕，可一鍵將 11 大宏觀板塊整股調倉單批量送入 TWS 撮合。
- **⚡ 微型期貨括號單沙盒 (`views/tab_backtest.py`)**：
  - 在第 4 節新增「IBKR 模擬交易即時括號單沙盒」，支援在前端介面手動指定進場、停損與 1.5R 停利點位，並一鍵直發 TWS。

---

## [1.10.0] - 2026-11-09

### ⚡ 里程碑：微型期貨與外匯日內多策略回測實驗室 (Intraday Multi-Strategy Quant Lab) 正式上線

#### 新增與優化 (Added & Enhanced)
- **🚀 微型期貨與外匯日內多策略回測引擎 (`views/tab_backtest.py`)**：
  - **策略 1（/MES 日內 VWAP 均值回歸）**：高勝率 (60%~65%) 偏離 $\pm 2.0\sigma$ 均值回歸模型，具備 ADX 趨勢過濾與 $1.5R$ 目標位，單筆來回扣除 IBKR Pro Tiered $1.24/口。
  - **策略 2（/MNQ 美股開盤 15M 動量突破 ORB）**：捕捉美東 09:30 開盤流動性，放量 1.5 倍突破進場，高盈虧比 ($2.2R$)，單筆來回扣除 $1.24/口。
  - **策略 3（USD/JPY 倫敦開盤突破 Carry）**：捕捉台北 15:00 歐洲外匯流動性，突破亞洲箱體並順政策正利差方向，單筆來回扣除 $4.00/手。
  - **三合一正交疊加組合 (Ensemble Portfolio)**：透過非相關因子對沖，呈現夏普比率疊加 ($SR \approx 1.90+$) 與回撤平滑效應。
- **🏆 Prop Firm 自營考核標準全維度檢驗看板**：
  - **4.0% 動態回撤 (MTD) 即時檢驗**：實時計算峰值回撤，呈現合格/破標警示。
  - **1.5% 單日最大虧損 (DLL) 每日檢驗**：嚴格鎖定單日最差虧損。
  - **Prop +8.0% 達標速度推算**：推算組合在第幾天通過考核門檻（實證約 28 天通關）。
  - **互動視圖切換**：支援「三合一組合」與各單一策略獨立累積淨值曲線、每日盈虧柱狀圖與執行狀態機備忘錄。

---

## [1.9.0] - 2026-11-08

### ⚡ 里程碑：對接 Interactive Brokers (IBKR) 官方真實費率矩陣與 Prop Firm 自營考核風控標準 (Topstep/Apex/FTMO)

#### 新增與優化 (Added & Enhanced)
- **🏛️ 全域頂部戰情室新增「⚡ Prop Firm 自營考核模式」(`app.py`)**：
  - **動態高水位線追蹤 (High-Water Mark, Peak NAV)**：實時記錄歷史最高資產淨值，杜絕傳統靜態本金造成的盲區。
  - **最大動態追蹤回撤硬熔斷 (Max Trailing Drawdown 4.0%)**：計算動態爆倉違規線 $\text{Breach Line} = \text{Peak NAV} \times 96\%$，並實時呈現「距離爆倉線緩衝金額 ($)」與安全警示。
  - **單日最大虧損熔斷 (Daily Loss Limit 1.5%)**：即時聯動 SQLite 真實當日已實現損益，破標時強制發動硬熔斷警報。
- **🛡️ CME 微型期貨與即期外匯 $R$-Unit 倉位精算機 (`views/tab_risk.py`)**：
  - 專為 `/MES` (微型標普)、`/MNQ` (微型那指)、`/MGC` (微型黃金) 與 `USD/JPY` (IDEALPRO 外匯) 打造之自營商考核開倉口數精算器。
  - **全包摩擦成本扣除**：每口成本完整納入 CME/NFA 交易所規費與 IBKR Pro Tiered 來回佣金 ($1.24/口 MES/MNQ, $1.70/口 MGC)。
  - **整數下限 (Floor) 絕對控險**：嚴格依單筆風險預算 ($R\%$) 倒推合規口數，徹底根除情緒化超額下單。
  - **實時考核合規判定**：動態檢核單筆停損是否擊穿當日 DLL (1.5%) 或動態回撤水線。
- **🧪 宏觀板塊調倉單對接 IBKR Pro Tiered 階梯式精算模型 (`views/tab_backtest.py`)**：
  - 支援「IBKR Pro Tiered 階梯式精算」與「保守百分比模型」雙軌切換。
  - 精確套用 IBKR Pro 官方階梯費率（$0.0035/股，低消 $0.35/單）並在賣出時精算 SEC 交易費 (0.00278%) 與 FINRA TAF 規費 ($0.000166/股)。
  - 批次調倉清單與資料庫交易日誌即時記載真實摩擦成本。
- **🤖 首席風控官 (CRO) 審計備忘錄全面整合 Prop 考核維度 (`views/tab_risk.py`)**：
  - AI CRO 提示詞全面導入動態高水位線 (Peak NAV)、距違規線緩衝金額與 Prop 合規姿態診斷。

## [1.8.2] - 2026-11-08

### 🎨 全域深淺色適配：全面修復淺色白底模式下文字對比度，報告改用 Streamlit 原生高對比 Info 容器

#### 修復與優化 (Fixed & Enhanced)
- **徹底移除全域白字樣式強制覆蓋 (`app.py`)**：
  - 拔除先前注入的 `color: #f1f5f9` 等淺白文字強制規則，杜絕在白底淺色模式下產生「白字在白底上」完全無法閱讀的致命衝突。
  - 將頁籤頂部吸頂列底色改為 `var(--background-color)` 響應式 CSS 變數，完美貼合使用者的淺色/深色主題。
- **CRO 風控備忘錄與 IC 投審會決議全面改採原生 `st.info` (`views/tab_risk.py` & `views/tab_audit.py`)**：
  - 比照獲使用者高度認可的 Tab 1 與 Tab 2 研報呈現模式，改用 Streamlit 原生 `st.info(...)`。
  - 在白底淺色模式下自動套用冰藍柔和底色搭配高對比深藍文字 (`#004085`)，在深色模式下自動切換為深藍底白字，100% 免疫任何主題色調錯位。
- **指標卡與狀態橫幅全面改為柔和 `rgba(...)` 半透明色階**：
  - `views/tab_risk.py`：四重宏觀熔斷卡片由原先死黑底色改為柔和紅綠黃 `rgba(...)`，在白底背景下呈現現代清新色調，深色字體層次分明。
  - `views/tab_backtest.py`：即時市場信號卡片全面升級為半透明 `rgba(...)` 現代輕量徽章。
  - `views/tab_industry.py`：宏觀情境橫幅改為輕柔半透明冰藍底色 (`rgba(49, 130, 206, 0.1)`)。

---

## [1.8.1] - 2026-11-08

### 🎨 UI 視覺與對比度全面優化：CRO 風控報告與 IC 投審會備忘錄導入原生高對比卡片

#### 修復與優化 (Fixed & Enhanced)
- **徹底修復 AI 研報在深色背景下字跡不明顯問題 (`views/tab_risk.py` & `views/tab_audit.py`)**：
  - 移除原先硬編碼暗黑底色 (`#1a1d28`) 導致內文與標題對比度不足的 HTML `<div>` 容器。
  - 改用 Streamlit 原生卡片容器 (`st.container(border=True)`) 與高雅漸層職能識別橫幅（CRO 科技天藍橫幅、IC 皇家金靛橫幅）。
  - 將 Gemini 輸出的多段落 Markdown 文字直接交由 Streamlit 原生 Markdown 引擎渲染，完美呈現標題階層、重點加粗與有序/無序清單。
- **全域文字高對比度樣式注入 (`app.py`)**：
  - 在全域 CSS 注入 Markdown 階層色彩規範：
    - `H1~H3` 主標題強化為高亮天藍色 (`#63b3ed`, 700 粗體)；
    - `H4~H5` 副標題強化為暖金色 (`#ecc94b`, 600 粗體)；
    - `strong` 與 `b` 加粗文字強化為金黃亮色 (`#f6e05e`)；
    - 內文段落 `p` 與清單 `li` 採用清晰高雅的高對比白板岩色 (`#f1f5f9`)，並優化行距至 1.7 倍，無論在任何螢幕或深淺模式下均具備極致閱讀舒適度。

---

## [1.8.0] - 2026-11-08

### 🚀 里程碑：第四階段（Phase 4.3）Brinson 績效歸因瀑布圖、實盤訂單審計與 AI 投委會治理正式上線

#### 新增與優化 (Added & Enhanced)
- **🏆 Brinson-Fachler 績效歸因計量引擎 (`views/tab_audit.py`)**：
  - **嚴格正交分解 Active Alpha**：將宏觀輪動的超額收益精確拆解為資產配置效應 (Allocation Effect)、標的選擇效應 (Selection Effect) 與交互效應 (Interaction Effect)。
  - **Plotly 歸因瀑布圖 (Waterfall Chart)**：以視覺化階梯直觀展示基準大盤報酬如何疊加配置 Alpha 形成最終組合報酬。
  - **11 大板塊 Alpha 貢獻橫向長條圖與計量矩陣**：清晰標註科技股超配、公用事業低配等對超額報酬的精確數值貢獻。
- **📋 實盤調倉訂單審計與摩擦追蹤 (`views/tab_audit.py` & `modules/database.py`)**：
  - **完整接軌 Tab 3 調倉指令**：全面追蹤 SQLite `trade_logs` 中的調倉動作、整股股數、實現損益與摩擦滑價。
  - **手續費與滑價精算**：累計已發生的調倉交易摩擦，保證回測假設與實盤記帳無縫對齊。
  - **一鍵批量審計核可**：新增 `update_all_pending_trades_status`，支援投審會一鍵核准所有待審計調倉單。
- **🏛️ 多 Agent 投資審計委員會 (IC Governance Meeting - Gemini-3.6-flash)**：
  - **三方聯席審計**：整合首席投資官 (CIO)、首席風控官 (CRO) 與首席量化交易員 (Quant Trader) 之專業視角。
  - **合規決議備忘錄 (IC Resolution & Mandate)**：自動輸出治理評級 (AAA/AA)、調倉授權許可、風險對衝指引與白話決策總結。

---

## [1.7.0] - 2026-11-08

### 🚀 里程碑：第四階段（Phase 4.2）四重宏觀風控熔斷閘門、蒙地卡羅 10,000 次 VaR/CVaR 與尾部 Put 對衝精算正式上線

#### 新增與優化 (Added & Enhanced)
- **🚨 四重宏觀條件動態風控熔斷閘門 (`views/tab_risk.py`)**：
  - **薩姆規則衰退熔斷 (≥ 0.50%)**：全域監控衰退指標，破標時自動觸發 Risk-Off 硬防禦警報，建議將高 Beta 成長板塊減半轉移至現金或短天期國庫券。
  - **維持保證金佔用率警報 (≥ 55.0%)**：嚴格鎖定維持保證金上限，超過 55% 自動啟動硬熔斷，嚴禁任何新增部位，僅准平倉減碼。
  - **USD/JPY Carry 拆倉監控 (跌破 20MA)**：實時監測日圓套利平倉風險，跌破 20MA 時自動亮起停損與科技股流動性踩踏避險信號。
  - **股債同向雙殺警報 (ρ > +0.30)**：60D 滾動相關係數翻正過高時提示長債避險失效，指引存續期收縮。
- **🎲 蒙地卡羅 10,000 次多資產相關路徑模擬 (VaR & CVaR Engine)**：
  - **喬里斯基分解 (Cholesky Factorization)**：對股票、公債、外匯、黃金之協方差矩陣 $\Sigma$ 進行分解 ($\Sigma = L L^T$)，保留跨市場動態耦合結構。
  - **巴塞爾協議 III 規範在險價值輸出**：精算 1-Day VaR (95%/99%)、1-Day CVaR (Expected Shortfall 期望損失) 與 10-Day VaR 監管儲備資本。
  - **損益分佈直方圖與分位切線**：以 Plotly 繪製 10,000 次情境損益機率分佈，直觀標註 VaR 95%、VaR 99% 與 CVaR 95% 極端尾部分界線。
- **🔄 全資產實時持倉、槓桿與保證金結構**：
  - 動態匯總股票、外匯 Carry、選擇權與黃金之名目本金 (Gross Exposure)、總槓桿倍數、淨系統性 Delta 與 Vega，搭配雙色儀表盤實時警示保證金佔用率。
- **🛡️ 尾部黑天鵝 Put 選擇權對衝精算機**：
  - 輸入對衝保護覆蓋率與標的 (SPY/QQQ)，自動精算 30DTE 5% OTM Put 所需買進口數、預估總權利金支出、每月保險費率 (% of NAV) 與崩盤保護力。
- **⚡ 歷史極端危機情境動態回放**：
  - 依據目前投資組合真實持倉結構，動態模擬重現 2020 疫情崩盤 (VIX 82)、2024 日圓拆倉暴跌、2022 Fed 暴力升息與 2008 雷曼次貸風暴之預估損益衝擊。
- **🤖 升級版首席風控官 (AI CRO Agent - Gemini-3.6-flash)**：
  - 自動注入即時 VaR/CVaR、保證金率、宏觀四重熔斷狀態與財經快訊，生成投行級風險審計備忘錄與白話防禦指引。

---

## [1.6.0] - 2026-11-08

### 🚀 里程碑：第四階段（Phase 4.1）宏觀輪動實盤調倉指令計算機與 3 年滾動回測引擎正式上線

#### 新增與優化 (Added & Enhanced)
- **⚡ 宏觀輪動實盤調倉指令計算機 (`views/tab_backtest.py`)**：
  - **自動對接 Tab 2 宏觀目標配置**：無縫讀取 11 大 S&P 板塊動態權重與跨資產疊加指引，精算目標美元資金。
  - **整股調倉與最小敏感度過濾**：設定可調敏感度閾值（預設 0.5%），自動剔除微幅隨機噪聲，避免過度交易；買進單整股向下取整以防保證金超標。
  - **精確交易摩擦模型**：納入 5 bps 滑價與 0.02% 手續費損耗精算，實時揭示預估摩擦成本與調倉後現金留存水位。
  - **雙持倉模式**：支援「全現金全新建倉」與「自訂既有部位 Delta 調倉」。
  - **批次寫入審計日誌庫**：點擊「確認模擬執行」即可透過 `modules/database.py` 的 `insert_batch_trade_logs` 將整批調倉指令自動記錄至 SQLite，杜絕紙上談兵。
- **📈 宏觀板塊動態輪動 3 年滾動回測引擎 (`views/tab_backtest.py`)**：
  - **嚴格剔除前視偏誤 (No Look-ahead Bias)**：每月首個交易日依據過去歷史窗口的多因子宏觀適應度與動量超額進行月度再平衡。
  - **真實換手摩擦損耗扣除**：每筆換手均依據 Turnover 扣除滑價與券商佣金。
  - **基準對比與水下回撤圖**：同時對比 SPY（標普 500 買入持有）與 60/40 經典股債組合，清晰呈現 2022 年抗通膨急遽升息期間的優異防守能力（最大回撤顯著優於基準）。
  - **八大機構級計量指標**：完整輸出 CAGR、年化波動率、夏普比率 (Sharpe)、索提諾比率 (Sortino)、最大回撤 (MDD)、卡爾瑪比率 (Calmar)、資訊比率 (IR vs SPY)、詹森阿爾法 (Alpha) 與貝塔 (Beta)。
  - **歷史動態板塊持倉演變面積圖**：視覺化展示過去 3 年中科技、能源、金融、公用事業等板塊之動態權重流轉。
- **🔬 核心量化對衝子策略矩陣保留與整合**：
  - 維持 Hedged Carry (USD/JPY 20MA)、SPY Delta-Neutral (DTE 換約與 Theta 監控)、VRP 波動率溢價套利、Pair Trading 與策略庫自訂管理功能。
- **SQLite 批次交易記錄支援 (`modules/database.py`)**：
  - 新增 `insert_batch_trade_logs(trades: list) -> int`，支援以單一資料庫事務批次儲存多筆調倉指令與手續費記帳。

---

## [1.5.0] - 2026-11-07

### 🚀 里程碑：第三階段宏觀向 11 大 S&P 產業板塊傳導雷達、雙時區時鐘與自動化排程派送正式上線

#### 修復與防禦 (Fixed & Resilience)
- **修復 Tab 2 產業頁 etch_macro_matrix 元組解包異常 (iews/tab_industry.py)**：
  - 修正接收 etch_macro_matrix 回傳之 (data_dict, is_live) Tuple 結構，杜絕 	uple object has no attribute 'get' 導致的前端崩潰。
  - 於 calculate_macro_sector_allocation 注入防禦型型別檢查，相容 Tuple 與 Dict 雙重輸入格式。

#### 新增與優化 (Added & Enhanced)
- **全球雙時區標準化模組 (`modules/time_utils.py`)**：
  - 嚴格錨定台北時間 (`Asia/Taipei`, UTC+8) 與美東時間 (`America/New_York`, ET)，杜絕雲端容器預設 UTC 導致的時間偏離。
  - 側邊欄注入美觀實時的雙時鐘指示卡片，清晰標註台北 HQ 時間與華爾街美東交易時間。
  - 全域 SQLite 資料庫交易日誌、損益統計及宏觀研報存檔時間戳全面轉為台北標準時間。
- **宏觀向 11 大 S&P 產業板塊傳導雷達 (`views/tab_industry.py`)**：
  - **全域宏觀情境定位橫幅 (Macro Regime Banner)**：動態識別「流動性擴張與金髮女孩軟著陸」、「衰退防禦」、「利差倒掛壓制」等不同景氣週期階段。
  - **四大底層宏觀指標聯動**：直接同步美聯儲淨水庫水位 ($\text{Net Liq}$)、薩姆衰退指標 ($\text{Sahm}$)、10Y-2Y 殖利率曲線與股債 60 日相關性。
  - **多因子敏感度反應函數 (Sector Macro Betas)**：建立 11 大板塊對流動性、衰退、曲線斜率、降息與通膨之學理計量 Beta 矩陣。
  - **動態推薦權重與投資委員會姿態 (IC Stance)**：輸出宏觀適應評分、強烈超配/中性/防禦低配決議，並計算加總 100% 之板塊配置推薦比例。
  - **雙圖表視覺化對比**：直觀對照「宏觀輪動建議權重 (%)」與「近 1 個月市場實際超額 Alpha (%)」，揭示潛在定價錯估與超額套利機會。
  - **跨資產防禦與對衝疊加建議 (Cross-Asset Overlay)**：提供長天期美債 TLT 存續期調整、黃金 GLD 實質利率避險、以及日圓 USD/JPY 套息踩踏風控指引。
  - **升級版跨資產產業研究員 Agent**：提問時自動將當前宏觀情境、對應板塊評分與上游指標全要素注入 Prompt，產出深度跨資產研報。
- **Windows 工作排程一鍵配置與自動派送腳本 (`scripts/`)**：
  - 新增 `scripts/run_daily_dispatch.bat`：一鍵背景喚醒 Python 執行宏觀派送與資料庫歸檔。
  - 新增 `scripts/setup_windows_scheduler.bat`：一鍵透過 Windows `schtasks` 註冊每日上午 07:00 (台北時間) 的定時派送任務。

---

## [1.4.1] - 2026-11-06

### 🛡️ 全域高可用：AI 推理引擎 (AI Engine) 模組化與多模型自動容錯切換 (Auto-Failover)

#### 修復與架構升級 (Fixed & Architectural Upgrade)
- **獨立建立全域 AI 備援引擎 (`modules/ai_engine.py`)**：
  - 封裝 `generate_content_with_fallback(api_key, prompt)` 統一調用介面。
  - 將實測最速（22 秒完稿）且高穩定的 `gemini-3.6-flash` 置頂，備援佇列：`gemini-3.6-flash` ➔ `gemini-flash-latest` ➔ `gemini-3.5-flash` ➔ `gemini-pro-latest`。
  - 將超時門檻由 20 秒放寬至 120 秒，徹底修復三千字深度投研長篇生成時因時間不足觸發的 `504 Deadline expired` 異常。
  - 徹底根絕 Google API 因個別模型停用（如 `404 models/gemini-1.5-flash is not found`）或配額觸頂（429）導致前端中斷的隱患。
- **Streamlit 全域視圖強制熱重載機制 (`app.py`)**：
  - 注入 `importlib.reload` 動態熱重載機制，強制每次運行刷新 `views` 與 `modules` 記憶體空間，杜絕 Python `sys.modules` 快取造成舊程式碼殘留問題。
- **全系統各業務視圖全面導入**：
  - `views/tab_macro.py`：首席宏觀策略官研報生成全面接入。
  - `scripts/macro_dispatcher.py`：後台自動化派送腳本全面接入。
  - `views/tab_industry.py`：產業鏈跨資產傳導推演全面接入。
  - `views/tab_risk.py`：CRO 動態黑天鵝壓力測試全面接入。
  - `views/tab_audit.py`：IC 投資委員會週報合成全面接入。

---

## [1.4.0] - 2026-11-05

### 🤖 里程碑：第二階段自動化投研派送引擎與歷史資料庫存檔系統正式上線

#### 新增與優化 (Added & Enhanced)
- **SQLite 歷史宏觀研報存檔架構 (`modules/database.py`)**：
  - 新增 `macro_daily_reports` 結構化資料庫表，支援每日晨報、夕報與即時投研的永久歸檔。
  - 實作 `save_macro_report`、`get_macro_reports` 與 `get_macro_report_by_id` 存取介面，保存指標快照與完整 Markdown 內文。
- **後台自動化定時宏觀派送引擎 (`scripts/macro_dispatcher.py`)**：
  - 建立獨立 CLI 與定時排程引擎，支援以指令 `python scripts/macro_dispatcher.py --type morning/evening` 背景執行。
  - 自動完成跨市場指標抓取、Gemini AI 投研推理及 SQLite 結構化入庫，相容 Windows 工作排程器與 Cron。
- **前端歷史研報存檔翻閱器 (`views/tab_macro.py`)**：
  - 新增「📚 歷史每日宏觀投研存檔庫」區塊，支援下拉選單隨時調閱過去 30 篇宏觀研報。
  - 在生成研報時提供「🌅 生成並歸檔【晨間全球宏觀速遞】」一鍵按鈕，生成後自動永久歸檔。
- **AI 模型升級與錯誤修復**：
  - 全面將已棄用之 `gemini-1.5-flash` 升級為新一代 `gemini-3.5-flash`（並具備 `gemini-flash-latest` 自動容錯機制）。
  - 修復 Windows 終端環境下 Unicode/Emoji 編碼異常。

---

## [1.3.0] - 2026-11-04

### 🌊 里程碑：第一階段宏觀量化指標庫全面擴充（淨流動性水庫、薩姆規則、動態股債相關性與全球央行 Carry）

#### 新增與優化 (Added & Enhanced)
- **美聯儲淨流動性模型 (Fed Net Liquidity Pool Tracker, `views/tab_macro.py`)**：
  - 導入 Fed 總資產 (`WALCL`)、財政部 TGA 存款 (`WTREGEN`) 與隔夜逆回購 (`RRPONTSYD`)，實作嚴格跨單位對齊的淨流動性計算公式。
  - 增設四大流動性指標卡片（淨流動性總量、Fed 縮表規模、TGA 抽水效應、ON RRP 緩衝水位），揭示市場真實資金水庫。
- **薩姆規則衰退計量警報 (Sahm Rule Recession Indicator, `views/tab_macro.py`)**：
  - 串接 FRED 官方 `SAHMREALTIME`，提供具備 100% 歷史驗證零誤報的景氣先導警報。
  - 實作三級狀態判定（🟢 安全擴張 / 🟡 警戒醞釀 / 🚨 衰退觸發），克服失業率與 CPI 的落後盲點。
- **股債動態 60 日滾動相關係數 ($\rho_{60}(\text{SPY}, \text{TLT})$, `views/tab_macro.py`)**：
  - 即時計算美股大盤（SPY）與長天期美債（TLT）的滾動皮爾森相關係數，量化「股債避險互補」vs「股債雙殺風險」，指導 60/40 資產配置動態防禦。
- **全球主要央行政策分歧與外匯 Carry 監控 (`views/tab_macro.py`)**：
  - 建立 G4 央行（Fed, ECB, BOJ, CBC）政策利率橫向對比矩陣。
  - 串接即時 USD/JPY 與 EUR/USD 外匯行情，計算美日政策利差（+3.63%），實作 Yen Carry Trade 套息平倉踩踏黑天鵝警報機制。
- **AI 深入研報 Prompt 跨市場數據全要素注入**：
  - 將淨流動性總量、薩姆規則數值、股債動態相關係數、美日利差及 Carry 風險同步注入 Gemini 提示詞，產出機構級深度策略研報。

---

## [1.2.0] - 2026-11-03

### 🎯 里程碑：聯準會政策基準利率整合、下次 FOMC 升降息預測模型與全域表格渲染修復

#### 新增與優化 (Added & Enhanced)
- **聯準會官方政策基準利率 (`DFF`, `DFEDTARU`, `DFEDTARL`) 整合 (`views/tab_macro.py`)**：
  - 導入聯邦基金有效利率（DFF）與目標區間（DFEDTARU / DFEDTARL），作為貨幣政策之絕對水源頭。
  - 將「聯準會基準利率」置於總經戰情室第一行，下方串聯 CPI/PCE 與就業數據，完整落實央行雙重使命（Dual Mandate）反饋邏輯。
- **下次 FOMC 升降息預測與華爾街共識矩陣**：
  - **CME FedWatch 期貨定價模組**：可視化呈現市場最新押注（降息 1 碼 82.5%、按兵不動 17.5%、升息 0.0%）。
  - **泰勒法則（Taylor Rule 1993/1999）計量反應函數**：代入核心 PCE 通膨與自然失業率缺口，純數學推導理論中性利率，量化政策限制性偏離值。
  - **華爾街四大頂級投行共識追蹤**：整理高盛、小摩、大摩、瑞銀對下次會議與終點利率（Terminal Rate）之預測與核心博弈論點。
- **UI 表格渲染全面回歸原生 Streamlit 架構 (`views/tab_macro.py`)**：
  - 徹底摒棄易受 Markdown/DOMPurify 攔截之脆弱 HTML 字串拼接，全面回歸 Streamlit 官方原生 `st.dataframe`。
  - 雙矩陣（通膨政策 vs 美債利率）與投行共識矩陣全面採用原生 DataFrame 渲染，保證在任何瀏覽器、行動裝置與深淺色主題下 100% 正常顯示。
- **AI 研報生成器 Prompt 升級**：
  - 納入聯邦基金基準利率、泰勒法則理論利率偏離度、期貨押注機率與投行終點利率共識，產出具備計量深度與直觀白話結論之機構級宏觀策略報告。

---

## [1.1.0] - 2026-11-02

### 🏛️ 里程碑：借鑑高盛 gs-quant 利率架構，升級總經與美債傳導戰情室（直觀白話版）

#### 新增與優化 (Added & Enhanced)
- **美債殖利率曲線與流動性傳導矩陣 (`views/tab_macro.py`)**：
  - 導入 10 年期美債殖利率 (`DGS10`) 與 2 年期美債殖利率 (`DGS2`)，作為全球權益資產無風險折現基準。
  - 實作 10Y - 2Y 殖利率利差 (`T10Y2Y`) 動態形態判別（倒掛 Inverted / 陡峭化解掛 Un-inverting / 正常正斜率 Normal），建立景氣衰退預警機制。
  - 整合 10 年期 TIPS 實質殖利率 (`DFII10`)，量化真實資金成本，直接連動黃金與大宗商品估值分析。
  - 納入高收益債信用利差 (`BAMLH0A0HYM2`)，即時監控金融體系流動性與企業信用違約風險。
- **高盛級利率可視化圖表 (Yield Curve Term Structure)**：
  - 採用 Plotly 建立長短天期殖利率與期限利差結構圖，即時標註當前利率曲線斜率與實質緊縮程度。
- **UI 直觀化與白話陳述重構**：
  - 全面將艱澀之金融名詞轉化為直觀好懂的白話說明（例如將 10Y 美債標記為「各行各業借錢基準」、TIPS 標記為「扣除通膨後的真成本」、VIX 標記為「股市心跳指數」）。
  - 在跨市場操作指南中以白話直述「債券利息、股票選股、黃金防身、外匯避險」之核心策略。
  - AI 研報生成器加入雙層格式規範：內文維持投行級專業深度，每章節結尾強制附上「白話大白話總結」。
- **高強健性 REST API 連線機制**：
  - 在 `views/tab_macro.py` 中導入純標準庫之 REST 數據抓取函式，消除套件相依與連線異常風險。

---

## [1.0.0] - 2026-11-01

### 🚀 里程碑：量化與總經戰情中心基礎設施建立與雲端上線

#### 新增 (Added)
- **版本控制與開源基礎設施**：
  - 初始化 Git 版本控制與遠端儲存庫管線。
  - 導入標準軟體工程專案結構與模組化分層架構。
- **Streamlit 主入口架構 (`app.py`)**：
  - 構建 `Personal Quant Office | 旗艦戰情中心` 主頁面。
  - 設計五大核心業務 Tab 導航（總經、產業、回測、風控、稽核）。
  - 實作側邊欄 API 金鑰配置介面（支援 Gemini 與 FRED API）與全域風控模式切換開關。
- **基礎設施層 (`modules/`)**：
  - `database.py`：實作 SQLite 本地資料庫初始化與交易審計日誌 (`trade_logs`) 存取介面。
  - `news_fetcher.py`：串接全球財經即時新聞 RSS 資訊流。
  - `tradingview.py`：封裝 TradingView 互動式行情圖表組件。
- **戰情業務邏輯層 (`views/`)**：
  - `tab_macro.py`：整合總體經濟數據與公債殖利率曲線（10Y-2Y / 10Y-3M 利差）及 AI 總經情勢導讀。
  - `tab_industry.py`：各大板塊與 ETF 輪動分析、技術面多空訊號。
  - `tab_backtest.py`：多因子策略回測框架、累計報酬率與滾動最大回撤（MDD）可視化。
  - `tab_risk.py`：即時部位曝險評估、保證金佔用率監控與 VaR（風險值）計算模組。
  - `tab_audit.py`：交易日誌檢視、每日已實現損益（PnL）統計與風控審查。
- **相依套件與文檔**：
  - `requirements.txt`：列舉核心套件依賴，支援雲端自動化環境建置。
  - `.env.example`：提供標準環境變數結構範本。
  - `README.md`：撰寫專案功能概覽、啟動說明與雲端部署指南。

#### 安全性 (Security)
- **機密憑證防護**：
  - 配置 `.gitignore`，徹底隔離環境變數、本地資料庫及暫存快取檔案，杜絕真實 API Key 推送至公開儲存庫。
  - 在 `app.py` 中導入雲端環境變數自動相容機制，支援 Streamlit Community Cloud 安全託管。

#### 移除與優化 (Removed)
- 移除未模組化之舊版腳本，確保架構符合單一真理原則（Single Source of Truth）。
- 移除各類離線除錯腳本與暫存測試檔案。

#### 部署 (Deployment)
- 成功連動 GitHub 與 Streamlit Community Cloud，完成持續部署（CD）管線串接。

---

## [待辦進度 / Next Roadmap]
- [ ] **總經模組**：加入時間序列平穩性檢定（ADF Test）與 Probit 景氣衰退機率預測模型。
- [ ] **策略回測**：實作真實摩擦成本（手續費、滑價）與 Deflated Sharpe Ratio 顯著性檢驗。
- [ ] **風控模組**：導入歷史模擬法與蒙地卡羅法計算 CVaR（條件風險值 / 預期損失）。
