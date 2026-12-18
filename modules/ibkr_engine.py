#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | Interactive Brokers (IBKR) API 實盤/模擬交易引擎模組
========================================================================
基於 ib_insync 封裝之高可用 TWS / IB Gateway 本地 Socket 通訊引擎：
1. 實時帳戶概況（淨資產 NetLiquidation、現金、可用保證金、購買力、損益）
2. 即時持倉清單與微觀市值查詢 (Positions)
3. 標的合約自動辨識 (Stock, CME Micro Futures /MES /MNQ, Forex IDEALPRO USD/JPY)
4. 機構級全自動括號限價單 (Bracket Orders: Parent + Stop Loss + Take Profit)
5. 交易日誌自動入庫 SQLite (modules.database)
"""

import sys
import atexit
import threading
import logging
import math
from typing import Dict, Any, List, Optional
import pandas as pd
from datetime import datetime, timezone, timedelta

try:
    from ib_insync import IB, Stock, Future, ContFuture, Forex, MarketOrder, LimitOrder, StopOrder, Contract, Bond, Index, util
    HAS_IB_INSYNC = True
except ImportError:
    HAS_IB_INSYNC = False

TAIPEI_TZ = timezone(timedelta(hours=8))

# 各商品交易所最小跳動點 (Minimum Price Variation / minTick) 與報價小數位
CONTRACT_TICK_SPECS = {
    "MBT": (5.0, 1),
    "MES": (0.25, 2),
    "MNQ": (0.25, 2),
    "M2K": (0.10, 2),
    "MGC": (0.10, 2),
    "GC": (0.10, 2),
    "MCL": (0.01, 2),
    "CL": (0.01, 2),
    "TLT": (0.01, 2),
    "M6E": (0.0001, 4),
    "6E": (0.0001, 4),
    # 經 IBKR reqContractDetails 實測：CME 微型日圓 MJY minTick = 1e-06 (6 位小數)，6J 大日圓為 5e-07
    "M6J": (0.000001, 6),
    "MJY": (0.000001, 6),
    "6J": (0.0000005, 7),
    "USDJPY": (0.001, 3),
    "EURUSD": (0.00005, 5),
}


def snap_price_to_contract_tick(symbol: str, price: float) -> float:
    """依交易所 minTick 精確規整價格"""
    sym_clean = str(symbol or "").replace("/", "").strip().upper()
    tick, dec = CONTRACT_TICK_SPECS.get(sym_clean, (0.01, 2))
    if tick <= 0:
        return round(float(price), dec)
    return round(round(float(price) / tick) * tick, dec)


def configure_bracket_order_params(bracket: List[Any], sec_type: str) -> List[Any]:
    """
    配置括號單三聯件之 TIF 與盤外觸發 (outsideRth) 參數：
    1. 母單 (Parent Limit, idx=0)：維持 tif='DAY'，當日未成交自動失效，避免隔日意外補進。
       期貨母單設 outsideRth=True 以完整覆蓋 CME/COMEX 23 小時電子盤；現股維持 False。
    2. 保護子單 (TakeProfit idx=1, StopLoss idx=2)：強制設 tif='GTC'，杜絕日結/跨日後停損過期裸倉！
       期貨子單強制 outsideRth=True，根除歐盤/盤前停損卡死於 PreSubmitted (whyHeld='trigger')；
       美股現股 (STK) 停損依法不可設 outsideRth=True，維持 False。
    """
    is_futures = str(sec_type or "").upper() in ("FUT", "CONTFUT")
    for idx, o in enumerate(bracket):
        if idx == 0:
            o.tif = "DAY"
            o.outsideRth = is_futures
        else:
            o.tif = "GTC"
            o.outsideRth = is_futures
    return bracket


def resolve_execution_timestamp_taipei(
    exec_time: Any,
    now_tpe: Optional[datetime] = None,
    is_live_callback: bool = False,
    live_max_drift_seconds: int = 600
) -> Optional[str]:
    """
    安全解析 IBKR execution.time 為台北時間 (UTC+8) 字串，並防護 ib_insync 即時回調 -8h 時區偏移 Bug：
    - 歷史同步 (reqExecutions, is_live_callback=False)：IBKR 回傳準確 UTC，直接轉 UTC+8。
    - 即時回調 (execDetailsEvent, is_live_callback=True)：IB Gateway 在 UTC+8 Windows 環境下，
      即時回調常誤將時間減去 8 小時；若解析結果與當下真實台北時間偏差超過 10 分鐘，直接校正為當下台北時間，
      確保美盤午後 (00:00~08:00 TST) 損益正確落入當日帳本與單日熔斷窗口。
    """
    ref_now = now_tpe or datetime.now(TAIPEI_TZ)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=TAIPEI_TZ)
    else:
        ref_now = ref_now.astimezone(TAIPEI_TZ)

    parsed_tpe: Optional[datetime] = None
    if isinstance(exec_time, datetime):
        if exec_time.tzinfo is not None:
            parsed_tpe = exec_time.astimezone(TAIPEI_TZ)
        else:
            parsed_tpe = exec_time.replace(tzinfo=timezone.utc).astimezone(TAIPEI_TZ)
    elif isinstance(exec_time, str) and exec_time.strip():
        s = exec_time.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d  %H:%M:%S", "%Y%m%d-%H:%M:%S"):
            try:
                parsed_tpe = datetime.strptime(s[:19], fmt).replace(tzinfo=TAIPEI_TZ)
                break
            except ValueError:
                continue
        if parsed_tpe is None:
            return ref_now.strftime("%Y-%m-%d %H:%M:%S") if is_live_callback else s

    if parsed_tpe is None:
        return ref_now.strftime("%Y-%m-%d %H:%M:%S") if is_live_callback else None

    if is_live_callback and abs((parsed_tpe - ref_now).total_seconds()) > live_max_drift_seconds:
        return ref_now.strftime("%Y-%m-%d %H:%M:%S")

    return parsed_tpe.strftime("%Y-%m-%d %H:%M:%S")

try:
    from modules.database import insert_trade_log, save_tws_news_item, get_recent_tws_news
except ImportError:
    import importlib
    import modules.database
    importlib.reload(modules.database)
    from modules.database import insert_trade_log, save_tws_news_item, get_recent_tws_news

logger = logging.getLogger("IBKREngine")


def is_client_id_conflict_error(err: Exception) -> bool:
    """判斷 IBKR 連線異常是否屬於真正的 clientId 佔用衝突 (Error 326 / already in use)"""
    msg = str(err or "").lower()
    return any(tok in msg for tok in ("326", "client id is already in use", "already in use", "unable to connect as the client id"))


def build_reconnect_client_id_candidates(preferred_client_id: int, include_fallbacks: bool = True) -> List[int]:
    """
    建構重連候選 clientId 清單：
    - 永遠以固定主 _preferred_client_id 為第一順位，防止每次重連飄移成隨機 ID (659 -> 674) 導致失去 GTC 舊單改單/撤單權限。
    - 僅當發生明確 Error 326 衝突時才啟用次級備用 ID。
    """
    if not include_fallbacks:
        return [preferred_client_id]
    return [preferred_client_id, preferred_client_id + 5, preferred_client_id + 15]


class IBKREngine:
    """
    IBKR 本地 Socket 連線與交易控制器
    """
    def __init__(self, host: str = "127.0.0.1", port: int = 7497, client_id: int = 10):
        self.host = host
        self.port = port
        self._preferred_client_id = client_id
        self.client_id = client_id
        self.ib: Optional[Any] = None
        self._connected = False
        self._owner_thread_id: int = threading.get_ident()
        self._news_stream: List[Dict[str, Any]] = []
        self._news_sub_contract: Optional[Any] = None
        self._news_callback = None

    def connect(self, timeout: int = 3) -> bool:
        """
        建立與本地 TWS / IB Gateway 的 Socket 連線：
        1. 永遠優先嘗試固定 _preferred_client_id (如 AutoTrader 401)，避免重連後 clientId 隨機飄移
           造成既有 GTC 停損單無法修改 (Error 103) 或平倉時無法撤銷舊停損單。
        2. 若因 Gateway 重啟中發生一般網路/超時失敗，直接返回 False 待下一輪以同一個主 ID 重連；
           僅在明確遭遇 Error 326 (clientId 佔用衝突) 時才輪詢次級備用 ID。
        """
        if not HAS_IB_INSYNC:
            logger.error("ib_insync 套件未安裝")
            return False

        if self.ib and self.ib.isConnected():
            self._connected = True
            self._setup_event_handlers()
            return True

        preferred_id = getattr(self, "_preferred_client_id", self.client_id)
        candidate_ids = build_reconnect_client_id_candidates(preferred_id, include_fallbacks=True)
        for idx, cid in enumerate(candidate_ids):
            try:
                self.ib = IB()
                # 防呆超時鎖：禁止 ib_insync 預設 0 秒無限期死等（避免 Error 1100 遠端斷線時交易進程卡死數小時）
                self.ib.RequestTimeout = 20.0
                self.ib.connect(self.host, self.port, clientId=cid, timeout=timeout)
                if self.ib.isConnected():
                    self.client_id = cid
                    self._connected = True
                    self._owner_thread_id = threading.get_ident()
                    # 重連後立即宣告延遲/即時免費報價模式 (Type 3)，消除重連首輪 Error 354
                    try:
                        self.ib.reqMarketDataType(3)
                    except Exception:
                        pass
                    self._setup_event_handlers()
                    return True
            except Exception as e:
                logger.warning(f"IBKR 連線重試 (clientId {cid}): {e}")
                try:
                    if self.ib:
                        self.ib.disconnect()
                except Exception:
                    pass
                # 若非 Error 326 clientId 衝突 (例如 Gateway 尚在重啟中 ConnectionRefused/Timeout)，
                # 切勿跳號至備用 ID，直接結束本輪等待下一次以原主 ID (401) 乾淨重連！
                if idx == 0 and not is_client_id_conflict_error(e):
                    break

        self._connected = False
        return False

    def _setup_event_handlers(self):
        """
        掛載實盤/模擬成交與手續費監聽回調，保證成交事件即時回寫至 SQLite trade_logs
        """
        if not self.ib:
            return
        try:
            if hasattr(self.ib, 'execDetailsEvent'):
                if self._on_exec_details not in self.ib.execDetailsEvent:
                    self.ib.execDetailsEvent += self._on_exec_details
            if hasattr(self.ib, 'commissionReportEvent'):
                if self._on_commission_report not in self.ib.commissionReportEvent:
                    self.ib.commissionReportEvent += self._on_commission_report
        except Exception as e:
            logger.warning(f"掛載成交回調事件失敗: {e}")

    def _on_exec_details(self, trade, fill):
        """
        接收 IBKR 實體成交回報 (Execution Details)
        """
        try:
            execution = fill.execution
            contract = fill.contract
            comm_report = fill.commissionReport

            exec_id = str(execution.execId)
            order_id = int(execution.orderId)
            price = float(execution.price)
            shares = float(execution.shares)
            side = str(execution.side)  # 'BOT' or 'SLD'
            symbol = contract.symbol
            if contract.secType in ["CONTFUT", "FUT"]:
                symbol = f"/{symbol}"
            elif contract.secType == "CASH":
                symbol = f"{symbol}{contract.currency}"

            # 提取成交時間戳 (防護 ib_insync 即時回調 -8h 時區偏移 Bug)
            fill_time_str = resolve_execution_timestamp_taipei(
                getattr(execution, "time", None),
                is_live_callback=True
            )

            comm_val = float(comm_report.commission) if (comm_report and comm_report.commission is not None) else 0.0
            pnl_val = float(comm_report.realizedPNL) if (comm_report and comm_report.realizedPNL is not None) else 0.0
            commission = 0.0 if (abs(comm_val) > 1e10) else comm_val
            realized_pnl = 0.0 if (abs(pnl_val) > 1e10) else pnl_val

            from modules.database import record_execution_fill
            record_execution_fill(
                order_id=order_id,
                exec_id=exec_id,
                symbol=symbol,
                side=side,
                price=price,
                shares=shares,
                commission=commission,
                realized_pnl=realized_pnl,
                timestamp=fill_time_str
            )
            logger.info(f"⚡ [IBKR 成交回報] {symbol} {side} {shares} @ ${price:.4f} (OrderID: {order_id}, ExecID: {exec_id})")
        except Exception as e:
            logger.error(f"處理成交回報失敗: {e}", exc_info=True)

    def _on_commission_report(self, trade, fill, report):
        """
        接收手續費與已實現損益回報 (Commission & Realized PnL Report)
        """
        try:
            exec_id = str(report.execId)
            comm_val = float(report.commission or 0.0)
            pnl_val = float(report.realizedPNL or 0.0)
            commission = 0.0 if (abs(comm_val) > 1e10) else comm_val
            realized_pnl = 0.0 if (abs(pnl_val) > 1e10) else pnl_val

            from modules.database import update_fill_commission_pnl
            update_fill_commission_pnl(
                exec_id=exec_id,
                commission=commission,
                realized_pnl=realized_pnl
            )
            logger.info(f"💰 [IBKR 手續費與損益更新] ExecID {exec_id}: 手續費 ${commission:.2f}, 已實現損益 ${realized_pnl:+.2f}")
        except Exception as e:
            logger.error(f"處理手續費回報失敗: {e}", exc_info=True)

    def sync_today_executions(self) -> int:
        """
        向 TWS 主動請求當日所有成交紀錄 (reqExecutions) 並回寫至 SQLite trade_logs
        """
        if not self.connect():
            return 0
        count = 0
        try:
            from ib_insync import ExecutionFilter
            from modules.database import record_execution_fill
            fills = self.ib.fills()
            if not fills:
                self.ib.reqExecutions(ExecutionFilter())
                self.ib.sleep(0.8)
                fills = self.ib.fills()

            for fill in fills:
                execution = fill.execution
                contract = fill.contract
                comm_report = fill.commissionReport

                exec_id = str(execution.execId)
                order_id = int(execution.orderId)
                price = float(execution.price)
                shares = float(execution.shares)
                side = str(execution.side)
                symbol = contract.symbol
                if contract.secType in ["CONTFUT", "FUT"]:
                    symbol = f"/{symbol}"
                elif contract.secType == "CASH":
                    symbol = f"{symbol}{contract.currency}"

                fill_time_str = resolve_execution_timestamp_taipei(
                    getattr(execution, "time", None),
                    is_live_callback=False
                )

                comm_val = float(comm_report.commission) if (comm_report and comm_report.commission is not None) else 0.0
                pnl_val = float(comm_report.realizedPNL) if (comm_report and comm_report.realizedPNL is not None) else 0.0
                commission = 0.0 if (abs(comm_val) > 1e10) else comm_val
                realized_pnl = 0.0 if (abs(pnl_val) > 1e10) else pnl_val

                record_execution_fill(
                    order_id=order_id,
                    exec_id=exec_id,
                    symbol=symbol,
                    side=side,
                    price=price,
                    shares=shares,
                    commission=commission,
                    realized_pnl=realized_pnl,
                    timestamp=fill_time_str
                )
                count += 1
            if count > 0:
                logger.info(f"✅ 成功同步當日 {count} 筆 IBKR 歷史成交回報至 SQLite trade_logs")
            return count
        except Exception as e:
            logger.warning(f"同步當日成交回報異常: {e}")
            return count

    def disconnect(self):
        """中斷連線並徹底釋放底層 TCP Socket，避免殘留 FinWait1 殭屍連線"""
        if self.ib is not None:
            try:
                self.ib.disconnect()
            except Exception:
                pass
        self._connected = False

    def is_connected(self) -> bool:
        """檢查連線狀態"""
        return bool(self.ib and self.ib.isConnected())

    def get_account_summary(self) -> Dict[str, Any]:
        """
        抓取即時帳戶資金與保證金結構
        """
        summary_dict = {
            "is_connected": False,
            "account_id": "未連線",
            "net_liquidation": 0.0,
            "total_cash": 0.0,
            "buying_power": 0.0,
            "excess_liquidity": 0.0,
            "init_margin": 0.0,
            "maint_margin": 0.0,
            "unrealized_pnl": 0.0,
            "realized_pnl": 0.0,
            "currency": "USD"
        }

        if not self.connect():
            return summary_dict

        try:
            accounts = self.ib.managedAccounts()
            account_id = accounts[0] if accounts else "DU_UNKNOWN"
            summary_dict["account_id"] = account_id
            summary_dict["is_connected"] = True

            items = self.ib.accountSummary()
            for it in items:
                if it.tag == "NetLiquidation":
                    summary_dict["net_liquidation"] = float(it.value)
                    summary_dict["currency"] = it.currency
                elif it.tag == "TotalCashValue":
                    summary_dict["total_cash"] = float(it.value)
                elif it.tag == "BuyingPower":
                    summary_dict["buying_power"] = float(it.value)
                elif it.tag == "ExcessLiquidity":
                    summary_dict["excess_liquidity"] = float(it.value)
                elif it.tag in ["InitMarginReq", "FullInitMarginReq"]:
                    summary_dict["init_margin"] = float(it.value)
                elif it.tag in ["MaintMarginReq", "FullMaintMarginReq"]:
                    summary_dict["maint_margin"] = float(it.value)
                elif it.tag == "UnrealizedPnL":
                    summary_dict["unrealized_pnl"] = float(it.value)
                elif it.tag == "RealizedPnL":
                    summary_dict["realized_pnl"] = float(it.value)

            return summary_dict
        except Exception as e:
            logger.error(f"抓取帳戶概況失敗: {e}")
            return summary_dict

    def get_positions(self) -> pd.DataFrame:
        """
        抓取即時持倉明細
        """
        if not self.connect():
            return pd.DataFrame()

        try:
            pos_list = self.ib.positions()
            rows = []
            for p in pos_list:
                sec_type = p.contract.secType
                sym = p.contract.symbol
                if sec_type == "FUT":
                    sym = f"/{p.contract.symbol}"
                elif sec_type == "CASH":
                    sym = f"{p.contract.symbol}/{p.contract.currency}"

                rows.append({
                    "帳號": p.account,
                    "標的代碼": sym,
                    "資產類別": sec_type,
                    "持有股數/口數": p.position,
                    "平均持倉成本 ($)": round(p.avgCost, 2),
                    "合約ID": p.contract.conId
                })
            return pd.DataFrame(rows)
        except Exception as e:
            logger.error(f"抓取持倉失敗: {e}")
            return pd.DataFrame()

    def make_contract(self, symbol: str, sec_type: str = "STK"):
        """
        合約自動適配器 (美股 ETF, CME 微型期貨, COMEX 微型黃金, NYMEX 微型原油, CME 微型外匯期貨, 現鈔外匯)
        """
        sym_clean = symbol.replace("/", "").strip().upper()

        def _try_qualify(c):
            if self.ib and self.ib.isConnected():
                try:
                    self.ib.qualifyContracts(c)
                except Exception:
                    pass
            return c

        if sym_clean in ["MGC", "GC"]:
            # COMEX 微型黃金期貨連續合約 (MGC: 10 oz, GC: 100 oz)
            return _try_qualify(ContFuture(sym_clean, "COMEX"))
        elif sym_clean in ["MCL", "CL"]:
            # NYMEX 微型原油期貨連續合約 (MCL: 100 桶, CL: 1,000 桶)
            return _try_qualify(ContFuture(sym_clean, "NYMEX"))
        elif sym_clean in ["M6E", "6E"]:
            # CME 微型歐元期貨連續合約 (M6E: 12,500 EUR, 以美元保證金計價，杜絕現鈔借貸)
            return _try_qualify(ContFuture("M6E", "CME"))
        elif sym_clean in ["M6J", "MJY", "6J", "J7"]:
            # CME 微型日圓期貨連續合約 (MJY: 1,250,000 JPY, 以美元保證金計價，杜絕現鈔多頭)
            return _try_qualify(ContFuture("MJY", "CME"))
        elif sec_type == "FUT" or sym_clean in ["MES", "MNQ", "M2K", "MBT"]:
            # CME 微型期貨連續合約 (MES: S&P, MNQ: 那指, M2K: 羅素2000, MBT: 比特幣)
            return _try_qualify(ContFuture(sym_clean, "CME"))
        elif sec_type == "CASH" or sym_clean in ["USDJPY", "EURUSD", "GBPUSD", "AUDUSD"] or "EUR" in sym_clean or "JPY" in sym_clean:
            return _try_qualify(Forex(sym_clean))
        elif sec_type == "BOND":
            if symbol.startswith("IBCID") or len(sym_clean) == 9:
                c = Contract(secType="BOND", exchange="SMART", currency="USD")
                c.cusip = symbol
            else:
                c = Contract(secType="BOND", symbol=sym_clean, exchange="SMART", currency="USD")
            return _try_qualify(c)
        else:
            # 美股現貨 / ETF (包含 TLT, SPY, QQQ, AAPL 等)
            return _try_qualify(Stock(sym_clean, "SMART", "USD"))

    def place_bracket_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        entry_price: float,
        stop_loss_price: float,
        take_profit_price: float,
        sec_type: str = "STK"
    ) -> Dict[str, Any]:
        """
        【機構級全自動括號單 (Bracket Order)】：
        同時送出 Parent 進入單 + 伺服器端 Stop Loss 停損單 + Take Profit 停利單。
        即使客戶端本地中斷，IBKR 撮合主機仍保證硬停損觸發！
        """
        if not self.connect():
            return {"success": False, "msg": "無法連線至本地 TWS (Port 7497)"}

        try:
            contract = self.make_contract(symbol, sec_type)
            action_clean = action.upper().strip()

            entry_p = snap_price_to_contract_tick(symbol, entry_price)
            tp_p = snap_price_to_contract_tick(symbol, take_profit_price)
            sl_p = snap_price_to_contract_tick(symbol, stop_loss_price)

            # 建立括號單三聯件 (Parent + TP + SL)
            bracket = self.ib.bracketOrder(
                action=action_clean,
                quantity=quantity,
                limitPrice=entry_p,
                takeProfitPrice=tp_p,
                stopLossPrice=sl_p,
                tif="DAY"
            )

            # 母單 DAY、保護子單 (TP/SL) 設 GTC；期貨全三聯件啟用 outsideRth=True 以覆蓋 23 小時電子盤，
            # 徹底防止日結過期裸倉及歐盤/盤前停損卡死於 PreSubmitted (whyHeld='trigger')
            configure_bracket_order_params(bracket, sec_type)

            # 依序掛單 (由最後一筆 StopLoss transmit=True 觸發原子性全部送出)
            trades = []
            for o in bracket:
                trade = self.ib.placeOrder(contract, o)
                trades.append(trade)
            self.ib.sleep(0.5)

            # 記錄到 SQLite 資料庫
            order_desc = f"{action_clean} {quantity} {symbol} @ 限價 ${entry_p} (停損: ${sl_p}, 停利: ${tp_p})"
            insert_trade_log(
                symbol=symbol,
                action=order_desc,
                pnl=0.0,
                strategy_type="IBKR 模擬帳戶自動交易 (Bracket Order)",
                reason=f"自動發單至帳戶 {self.ib.managedAccounts()}",
                audit_status="已委託 (掛單中)",
                order_id=bracket[0].orderId,
                price=entry_p,
                quantity=quantity
            )

            return {
                "success": True,
                "msg": f"✅ 括號單發送成功！主單與 GTC 停損單已成功掛入 IBKR 伺服器 (Order ID: {bracket[0].orderId})",
                "parent_id": bracket[0].orderId
            }
        except Exception as e:
            logger.error(f"括號單發送失敗: {e}")
            return {"success": False, "msg": f"下單失敗: {e}"}

    def place_protective_stop_order(
        self,
        symbol: str,
        action: str,
        quantity: float,
        stop_price: float,
        sec_type: str = "FUT",
        contract: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        為裸露持倉單獨補掛 GTC 保護性停損單 (Orphan Position Guard)：
        - 若呼叫端提供精確持倉 `contract` (含 conId 與到期月)，強制直接沿用該合約下單，
          絕不以 make_contract() 誤解析為次月合約釀成跨月爆倉。
        - 停損單強制 tif='GTC'，跨日不失效。
        - 期貨合約 (FUT / CONTFUT) 強制啟用 outsideRth=True；美股現股 (STK) 維持 False。
        """
        if not self.connect():
            return {"success": False, "msg": "無法連線至本地 TWS (Port 7497)"}

        try:
            target_contract = contract if contract is not None else self.make_contract(symbol, sec_type)
            if contract is not None and not getattr(target_contract, "exchange", ""):
                c_sec = str(getattr(target_contract, "secType", sec_type) or sec_type).upper()
                if c_sec == "STK":
                    target_contract.exchange = "SMART"
                else:
                    try:
                        qualified = self.ib.qualifyContracts(target_contract)
                        if qualified:
                            target_contract = qualified[0]
                    except Exception:
                        pass
            action_clean = action.upper().strip()
            qty_clean = abs(float(quantity))
            snapped_stop = snap_price_to_contract_tick(symbol, stop_price)
            eff_sec = str(getattr(target_contract, "secType", sec_type) or sec_type).upper()
            is_futures = eff_sec in ("FUT", "CONTFUT")

            order = StopOrder(action_clean, qty_clean, snapped_stop)
            order.tif = "GTC"
            order.outsideRth = is_futures
            trade = self.ib.placeOrder(target_contract, order)
            self.ib.sleep(0.4)

            c_label = getattr(target_contract, "localSymbol", "") or symbol
            logger.info(
                f"🛡️ [裸倉保護停損單] {c_label} {action_clean} {qty_clean} STP @ {snapped_stop} "
                f"(conId={getattr(target_contract, 'conId', 0)}, tif=GTC, outsideRth={is_futures}, OrderID: {trade.order.orderId})"
            )
            return {
                "success": True,
                "order_id": trade.order.orderId,
                "stop_price": snapped_stop,
                "tif": "GTC",
                "outsideRth": is_futures,
                "con_id": getattr(target_contract, "conId", 0),
            }
        except Exception as e:
            logger.error(f"補掛保護性停損單失敗 ({symbol}): {e}")
            return {"success": False, "msg": f"補掛停損單失敗: {e}"}

    def place_market_order(self, symbol: str, action: str, quantity: int, sec_type: str = "STK") -> Dict[str, Any]:
        """
        市價單快速執行
        """
        if not self.connect():
            return {"success": False, "msg": "無法連線至本地 TWS (Port 7497)"}

        try:
            contract = self.make_contract(symbol, sec_type)
            order = MarketOrder(action.upper().strip(), quantity, tif="DAY")
            trade = self.ib.placeOrder(contract, order)

            insert_trade_log(
                symbol=symbol,
                action=f"市價單 {action} {quantity} {symbol}",
                pnl=0.0,
                strategy_type="IBKR 市價下單",
                reason="手動觸發市價執行",
                audit_status="已送出",
                order_id=trade.order.orderId,
                quantity=quantity
            )
            return {"success": True, "msg": f"✅ 市價單已送出 (Order ID: {trade.order.orderId})"}
        except Exception as e:
            return {"success": False, "msg": f"下單失敗: {e}"}

    def _on_tick_news(self, news_tick):
        """內部回調：接收 Generic Tick 292 即時新聞推播"""
        try:
            ts = news_tick.timeStamp / 1000.0 if news_tick.timeStamp > 1e11 else news_tick.timeStamp
            dt_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            dt_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        headline_clean = news_tick.headline
        # 清除前綴標籤如 {A:...}
        if headline_clean.startswith("{") and "}" in headline_clean:
            headline_clean = headline_clean.split("}", 1)[1].strip()

        item = {
            "title": headline_clean,
            "headline": headline_clean,
            "date": dt_str,
            "timestamp": dt_str,
            "provider": news_tick.providerCode,
            "article_id": news_tick.articleId,
            "extra_data": getattr(news_tick, "extraData", ""),
            "source": f"TWS-Tick292 ({news_tick.providerCode})"
        }

        # 去重與長度限制 (保留最新 100 筆)
        if not any(x.get("article_id") == news_tick.articleId for x in self._news_stream):
            self._news_stream.insert(0, item)
            if len(self._news_stream) > 100:
                self._news_stream.pop()
            try:
                save_tws_news_item(
                    article_id=news_tick.articleId,
                    timestamp=dt_str,
                    headline=headline_clean,
                    provider=news_tick.providerCode
                )
            except Exception:
                pass
            logger.info(f"📰 [TWS Live News] ({news_tick.providerCode}) {headline_clean}")

        if self._news_callback and callable(self._news_callback):
            try:
                self._news_callback(item)
            except Exception as cb_err:
                logger.warning(f"新聞回調執行異常: {cb_err}")

    def subscribe_realtime_news(self, symbol: str = "SPY", sec_type: str = "STK", callback=None) -> bool:
        """
        訂閱 TWS 原生 Generic Tick 292 即時新聞串流 (Realtime News Bulletins)
        支援自動掛載新聞提供商，無縫接收 Briefing, Dow Jones 等即時外電。
        """
        if not self.connect():
            return False
        if callback:
            self._news_callback = callback

        try:
            contract = self.make_contract(symbol, sec_type)
            if not getattr(contract, "conId", 0):
                self.ib.qualifyContracts(contract)

            # 掛載事件監聽
            if hasattr(self.ib, 'tickNewsEvent'):
                if self._on_tick_news not in self.ib.tickNewsEvent:
                    self.ib.tickNewsEvent += self._on_tick_news

            # 傳入 Generic Tick 292 啟用即時新聞推送
            self._news_sub_contract = contract
            self.ib.reqMktData(contract, genericTickList="292", snapshot=False)
            logger.info(f"✅ 已成功訂閱 {symbol} 之 TWS Generic Tick 292 即時新聞串流！")
            return True
        except Exception as e:
            logger.error(f"訂閱 Tick 292 新聞失敗: {e}")
            return False

    def get_news_providers(self) -> List[Dict[str, str]]:
        """查詢 TWS 帳戶已開通之新聞提供商清單 (News Providers)"""
        if not self.connect():
            return []
        try:
            providers = self.ib.reqNewsProviders()
            return [{"code": p.code, "name": p.name} for p in providers]
        except Exception as e:
            logger.warning(f"查詢新聞提供商失敗: {e}")
            return []

    def get_recent_news(self, symbol: str = "ALL", limit: int = 10) -> List[Dict[str, Any]]:
        """
        獲取最新機構財經新聞。
        1. 優先讀取 Tick 292 即時串流快取與 SQLite 本地快取。
        2. 若快取不足，調用 reqHistoricalNews 針對 Briefing (BRFG_ALL, BRFG_SMU) 與 Dow Jones (DJNL_ALL) 主題專線進行即時回補。
        """
        # 1. 先檢視本地 SQLite 與記憶體快取
        cached_items = []
        if self._news_stream:
            cached_items.extend(self._news_stream)
        
        try:
            db_news = get_recent_tws_news(limit=limit)
            for dn in db_news:
                if not any(x.get("article_id") == dn.get("article_id") for x in cached_items):
                    cached_items.append(dn)
        except Exception:
            pass

        if len(cached_items) >= limit:
            cached_items.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
            return cached_items[:limit]

        if not self.connect():
            return cached_items[:limit]

        # 2. 調用 reqHistoricalNews 抓取最新機構新聞
        try:
            results = list(cached_items)
            
            # 若為全域宏觀新聞 (symbol 為 ALL, *, 或 SPY)，優先抓取 BRFG 與 DJNL 主題合約 (Broad Topic News)
            if symbol.upper() in ["ALL", "*", "SPY"]:
                # 100283238: BRFG_ALL (Briefing All News), 100145087: BRFG_SMU (Stock Market Update), 219885944: DJNL_ALL (Dow Jones)
                target_con_ids = [(100283238, "BRFG"), (100145087, "BRFG"), (219885944, "DJNL")]
            else:
                contract = self.make_contract(symbol, "STK")
                if not getattr(contract, "conId", 0):
                    self.ib.qualifyContracts(contract)
                target_con_ids = [(contract.conId, "BRFG+BRFUPDN+DJNL")]

            for cid, p_code in target_con_ids:
                if not cid:
                    continue
                try:
                    hist_items = self.ib.reqHistoricalNews(
                        conId=cid,
                        providerCodes=p_code,
                        startDateTime="",
                        endDateTime="",
                        totalResults=min(limit, 8)
                    )
                    for item in hist_items:
                        hl = item.headline
                        if hl.startswith("{") and "}" in hl:
                            hl = hl.split("}", 1)[1].strip()
                        t_str = item.time.strftime("%Y-%m-%d %H:%M:%S") if hasattr(item.time, "strftime") else str(item.time)
                        news_dict = {
                            "title": hl,
                            "headline": hl,
                            "date": t_str,
                            "timestamp": t_str,
                            "provider": item.providerCode,
                            "article_id": item.articleId,
                            "source": f"TWS 原生外電 ({item.providerCode})",
                            "link": "#"
                        }
                        if not any(x.get("article_id") == item.articleId for x in results):
                            results.append(news_dict)
                            try:
                                save_tws_news_item(
                                    article_id=item.articleId,
                                    timestamp=t_str,
                                    headline=hl,
                                    provider=item.providerCode
                                )
                            except Exception:
                                pass
                except Exception as query_err:
                    logger.debug(f"查詢 conId {cid} 歷史外電異常: {query_err}")

            results.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
            return results[:limit]
        except Exception as e:
            logger.warning(f"TWS 歷史新聞回補失敗: {e}")
            return cached_items[:limit]

    def get_news_article(self, provider_code: str, article_id: str) -> str:
        """獲取指定新聞之完整內文 (HTML/Text)"""
        if not self.connect():
            return ""
        try:
            art = self.ib.reqNewsArticle(provider_code, article_id)
            return art.articleText if hasattr(art, "articleText") else str(art)
        except Exception as e:
            logger.warning(f"獲取新聞內文失敗 ({article_id}): {e}")
            return ""

    def place_bond_order(
        self,
        symbol_or_cusip: str,
        action: str,
        quantity_in_thousands: int,
        limit_price: Optional[float] = None,
        order_type: str = "LMT",
        currency: str = "USD"
    ) -> Dict[str, Any]:
        """
        固定收益 (Fixed Income) 債券/國庫券專用委託發送方法。
        
        【重要官方規範】：
        1. 數量單位：固定收益商品的數量以 $1,000 面額 (Units of $1k Face Value) 為單位。
           例如 quantity_in_thousands = 10 代表委託面額 $10,000 美元。
        2. 防彈窗卡死提醒：必須在 TWS 設定勾選
           「Global Configuration -> API -> Precautions -> Bypass bond disclaimer for API orders」，
           否則 API 委託會因免責聲明彈窗而受阻。
        """
        if not self.connect():
            return {"success": False, "msg": "無法連線至本地 TWS"}

        try:
            action_clean = action.upper().strip()
            if symbol_or_cusip.startswith("IBCID") or len(symbol_or_cusip) == 9:
                contract = Contract(secType="BOND", exchange="SMART", currency=currency)
                contract.cusip = symbol_or_cusip
            else:
                contract = Contract(secType="BOND", symbol=symbol_or_cusip, exchange="SMART", currency=currency)

            self.ib.qualifyContracts(contract)

            qty = float(quantity_in_thousands)
            if order_type.upper() == "LMT" and limit_price is not None:
                order = LimitOrder(action_clean, qty, limit_price)
            else:
                order = MarketOrder(action_clean, qty)

            trade = self.ib.placeOrder(contract, order)
            self.ib.sleep(0.5)

            order_desc = f"{action_clean} {quantity_in_thousands}k 面額 {symbol_or_cusip} @ {'市價' if limit_price is None else f'${limit_price}'}"
            insert_trade_log(
                symbol=symbol_or_cusip,
                action=f"債券委託: {order_desc}",
                pnl=0.0,
                strategy_type="IBKR 固定收益 (BOND) 交易",
                reason=f"發單至帳戶 {self.ib.managedAccounts()} (單位: $1k 面額)",
                audit_status="已送出 (請確認已開啟 Bypass bond disclaimer)"
            )

            logger.info(f"✅ 固定收益債券委託已送出: {order_desc} (Order ID: {trade.order.orderId})")
            return {
                "success": True,
                "msg": f"✅ 債券委託已發送 (Order ID: {trade.order.orderId})，面額: ${quantity_in_thousands * 1000:,} USD",
                "order_id": trade.order.orderId
            }
        except Exception as e:
            logger.error(f"固定收益委託發送失敗: {e}")
            return {"success": False, "msg": f"債券委託失敗: {e}"}

    def get_vix_term_structure(self) -> Dict[str, float]:
        """
        透過 TWS API 原生獲取 CBOE 波動率指數期限結構 (VIX 30D, VIX3M 90D, VIX9D 9D)。
        機構低延遲專線，若查詢失敗返回空字典。
        """
        if not self.connect():
            return {}
        try:
            contracts = {
                "vix": Index('VIX', 'CBOE'),
                "vix3m": Index('VIX3M', 'CBOE'),
                "vix9d": Index('VIX9D', 'CBOE')
            }
            self.ib.qualifyContracts(*contracts.values())

            results = {}
            for key, contract in contracts.items():
                if getattr(contract, "conId", 0):
                    bars = self.ib.reqHistoricalData(
                        contract,
                        endDateTime='',
                        durationStr='2 D',
                        barSizeSetting='1 day',
                        whatToShow='TRADES',
                        useRTH=True
                    )
                    if bars:
                        results[key] = round(float(bars[-1].close), 2)
            return results
        except Exception as e:
            logger.debug(f"TWS VIX 期限結構查詢失敗: {e}")
            return {}

    def flatten_fx_cash_balances(self, dry_run: bool = True) -> Dict[str, Any]:
        """
        【外匯現鈔餘額平帳與再平衡工具】
        依據 IBKR Live AccountSummary / $LEDGER 查詢非 USD 現鈔餘額：
        1. EUR 敞口平帳：
           - 若 EUR 現金為負 (如 -60,000 EUR 借貸負債)：以市價買入 EUR.USD，歸還歐元借貸，停止利息磨損。
           - 若 EUR 現金為正 (如 +50,000 EUR 多頭)：以市價賣出 EUR.USD，換回美元現金。
        2. JPY 敞口平帳：
           - 若 JPY 現金為正 (如 +18,949,770 JPY 多頭)：以當前 USD/JPY 匯率買入 USD.JPY (賣出 JPY 換回 USD)，淨敞口歸零。
           - 若 JPY 現金為負 (如 -10,000,000 JPY 借貸負債)：以當前 USD/JPY 匯率賣出 USD.JPY (以 USD 買回 JPY 償還負債)。
        
        Args:
            dry_run: True 時僅試算回報，不實際發送訂單；False 時發送 IDEALPRO CASH 委託執行平帳並記帳。
        """
        if not self.connect():
            return {"success": False, "msg": "無法連線至本地 TWS (Port 7497)"}

        try:
            results = {"dry_run": dry_run, "actions": [], "errors": []}
            account_values = self.ib.accountValues()
            
            eur_cash = 0.0
            eur_accrued = 0.0
            jpy_cash = 0.0
            jpy_fx_rate_ledger = None
            for v in account_values:
                if v.tag in ["CashBalance", "TotalCashBalance", "$LEDGER-TotalCashBalance"]:
                    if v.currency == "EUR":
                        try:
                            eur_cash = float(v.value)
                        except Exception:
                            pass
                    elif v.currency == "JPY":
                        try:
                            jpy_cash = float(v.value)
                        except Exception:
                            pass
                elif v.tag in ["AccruedCash", "$LEDGER-AccruedCash"] and v.currency == "EUR":
                    try:
                        eur_accrued = float(v.value)
                    except Exception:
                        pass
                elif v.tag in ["ExchangeRate", "$LEDGER-ExchangeRate"] and v.currency == "JPY":
                    try:
                        ex = float(v.value)
                        if ex > 0:
                            jpy_fx_rate_ledger = 1.0 / ex
                    except Exception:
                        pass

            logger.info(
                f"💵 [外匯現金敞口掃描] EUR 餘額: {eur_cash:,.2f} EUR (應計利息: {eur_accrued:,.2f}) | "
                f"JPY 餘額: {jpy_cash:,.0f} JPY"
            )

            # 1. 處理 EUR 敞口 (門檻 ±100 EUR；若為負債則連同負應計利息一併清償，杜絕次月殘留負債)
            if eur_cash < -100:
                accrued_cover = abs(eur_accrued) if eur_accrued < 0 else 0.0
                rebalance_eur_qty = int(math.ceil(abs(eur_cash) + accrued_cover))
                action_info = {
                    "currency": "EUR",
                    "current_balance": eur_cash,
                    "target_action": "BUY",
                    "contract": "EURUSD",
                    "quantity": rebalance_eur_qty,
                    "description": f"買入 {rebalance_eur_qty:,} EUR.USD 以清償 {eur_cash:,.2f} EUR 本金與 {eur_accrued:,.2f} EUR 應計負息"
                }
                if not dry_run:
                    contract = Forex("EURUSD")
                    self.ib.qualifyContracts(contract)
                    order = MarketOrder("BUY", rebalance_eur_qty, tif="DAY")
                    trade = self.ib.placeOrder(contract, order)
                    action_info["order_id"] = trade.order.orderId
                    action_info["status"] = "Order Placed"
                    insert_trade_log(
                        symbol="EURUSD",
                        action=f"外匯平帳買進 {rebalance_eur_qty} EURUSD (歸還借貸)",
                        pnl=0.0,
                        strategy_type="外匯現鈔平帳再平衡",
                        reason=f"消除負歐元現金敞口 ({eur_cash:,.2f} EUR)",
                        audit_status="已送出",
                        order_id=trade.order.orderId,
                        quantity=rebalance_eur_qty
                    )
                    logger.info(f"✅ 已送出 EUR 平帳單: BUY {rebalance_eur_qty} EURUSD (OrderID: {trade.order.orderId})")
                else:
                    action_info["status"] = "Dry-run Preview"
                results["actions"].append(action_info)
            elif eur_cash > 100:
                rebalance_eur_qty = int(eur_cash)
                action_info = {
                    "currency": "EUR",
                    "current_balance": eur_cash,
                    "target_action": "SELL",
                    "contract": "EURUSD",
                    "quantity": rebalance_eur_qty,
                    "description": f"賣出 {rebalance_eur_qty:,} EUR.USD 換回美元現鈔"
                }
                if not dry_run:
                    contract = Forex("EURUSD")
                    self.ib.qualifyContracts(contract)
                    order = MarketOrder("SELL", rebalance_eur_qty, tif="DAY")
                    trade = self.ib.placeOrder(contract, order)
                    action_info["order_id"] = trade.order.orderId
                    action_info["status"] = "Order Placed"
                    insert_trade_log(
                        symbol="EURUSD",
                        action=f"外匯平帳賣出 {rebalance_eur_qty} EURUSD (換回美元)",
                        pnl=0.0,
                        strategy_type="外匯現鈔平帳再平衡",
                        reason=f"結清歐元多頭現金敞口 (+{eur_cash:,.2f} EUR)",
                        audit_status="已送出",
                        order_id=trade.order.orderId,
                        quantity=rebalance_eur_qty
                    )
                    logger.info(f"✅ 已送出 EUR 平帳單: SELL {rebalance_eur_qty} EURUSD (OrderID: {trade.order.orderId})")
                else:
                    action_info["status"] = "Dry-run Preview"
                results["actions"].append(action_info)

            # 2. 處理 JPY 敞口 (門檻 ±10,000 JPY)
            if abs(jpy_cash) > 10000:
                c_usdjpy = Forex("USDJPY")
                self.ib.qualifyContracts(c_usdjpy)
                t_jpy = self.ib.reqMktData(c_usdjpy)
                self.ib.sleep(0.5)
                rate = None
                for p in [t_jpy.marketPrice(), t_jpy.close, t_jpy.last, t_jpy.bid, t_jpy.ask]:
                    if p is not None and not math.isnan(p) and p > 0:
                        rate = float(p)
                        break
                if not rate:
                    rate = jpy_fx_rate_ledger if jpy_fx_rate_ledger else 160.50  # 優先使用 $LEDGER 匯率

                if jpy_cash > 10000:
                    # 買入 USD 換回美元 (賣 JPY)
                    usd_to_buy = int(jpy_cash / rate)
                    action_info = {
                        "currency": "JPY",
                        "current_balance": jpy_cash,
                        "est_rate": rate,
                        "target_action": "BUY",
                        "contract": "USDJPY",
                        "quantity": usd_to_buy,
                        "description": f"以匯率 ~{rate:.3f} 買入 {usd_to_buy:,} USD.JPY (賣出約 {usd_to_buy * rate:,.0f} JPY 換回美元)"
                    }
                    if not dry_run:
                        order = MarketOrder("BUY", usd_to_buy, tif="DAY")
                        trade = self.ib.placeOrder(c_usdjpy, order)
                        action_info["order_id"] = trade.order.orderId
                        action_info["status"] = "Order Placed"
                        insert_trade_log(
                            symbol="USDJPY",
                            action=f"外匯平帳買進 {usd_to_buy} USDJPY (賣出日圓換回美元)",
                            pnl=0.0,
                            strategy_type="外匯現鈔平帳再平衡",
                            reason=f"結清日圓多頭敞口 (+{jpy_cash:,.0f} JPY)",
                            audit_status="已送出",
                            order_id=trade.order.orderId,
                            quantity=usd_to_buy
                        )
                        logger.info(f"✅ 已送出 JPY 平帳單: BUY {usd_to_buy} USDJPY (OrderID: {trade.order.orderId})")
                    else:
                        action_info["status"] = "Dry-run Preview"
                    results["actions"].append(action_info)
                elif jpy_cash < -10000:
                    # 賣出 USD 買回 JPY 償還負債
                    usd_to_sell = int(abs(jpy_cash) / rate)
                    action_info = {
                        "currency": "JPY",
                        "current_balance": jpy_cash,
                        "est_rate": rate,
                        "target_action": "SELL",
                        "contract": "USDJPY",
                        "quantity": usd_to_sell,
                        "description": f"以匯率 ~{rate:.3f} 賣出 {usd_to_sell:,} USD.JPY (買入約 {usd_to_sell * rate:,.0f} JPY 償還借貸負債)"
                    }
                    if not dry_run:
                        order = MarketOrder("SELL", usd_to_sell, tif="DAY")
                        trade = self.ib.placeOrder(c_usdjpy, order)
                        action_info["order_id"] = trade.order.orderId
                        action_info["status"] = "Order Placed"
                        insert_trade_log(
                            symbol="USDJPY",
                            action=f"外匯平帳賣出 {usd_to_sell} USDJPY (償還日圓借貸負債)",
                            pnl=0.0,
                            strategy_type="外匯現鈔平帳再平衡",
                            reason=f"消除負日圓現金借貸 ({jpy_cash:,.0f} JPY)",
                            audit_status="已送出",
                            order_id=trade.order.orderId,
                            quantity=usd_to_sell
                        )
                        logger.info(f"✅ 已送出 JPY 平帳單: SELL {usd_to_sell} USDJPY (OrderID: {trade.order.orderId})")
                    else:
                        action_info["status"] = "Dry-run Preview"
                    results["actions"].append(action_info)

            results["success"] = True
            return results
        except Exception as e:
            logger.error(f"外匯現鈔平帳處理失敗: {e}", exc_info=True)
            return {"success": False, "error": str(e)}


# ==========================================
# 進程級單例連線池 (跨 importlib.reload 保留，防 Socket 洩漏)
# ==========================================
if not hasattr(sys, "_pqf_ibkr_engine_registry"):
    sys._pqf_ibkr_engine_registry = {}
_ENGINE_REGISTRY: Dict[int, "IBKREngine"] = sys._pqf_ibkr_engine_registry
_engine_instance: Optional[IBKREngine] = _ENGINE_REGISTRY.get(7497)


def _cleanup_all_ibkr_engines():
    """進程結束時優雅關閉所有殘留 IBKR Socket，釋放 IB Gateway API Client 槽位"""
    for _port, eng in list(_ENGINE_REGISTRY.items()):
        try:
            eng.disconnect()
        except Exception:
            pass
    _ENGINE_REGISTRY.clear()


if not getattr(sys, "_pqf_ibkr_atexit_registered", False):
    atexit.register(_cleanup_all_ibkr_engines)
    sys._pqf_ibkr_atexit_registered = True


def get_ibkr_engine(port: int = 7497, client_id: int = 10, force_new: bool = False) -> IBKREngine:
    """
    取得同進程共享之 IBKREngine 連線單例（按 port 複用）：
    1. 同進程、同執行緒若對該 port 已有活躍連線且未指定 force_new，直接複用現有連線，
       徹底根除子模組 (如 450/460/470) 各自開啟新 Client 或覆蓋舊連線造成之 Socket 洩漏。
    2. 跨 importlib.reload(modules.ibkr_engine) 仍維持同一個連線註冊表，杜絕 Streamlit 重刷洩漏。
    3. 若舊連線已斷線、換執行緒或 force_new=True，必先安全 disconnect() 舊實例再新建。
    """
    global _engine_instance
    cur_tid = threading.get_ident()
    existing = _ENGINE_REGISTRY.get(port)

    if existing is not None and not force_new:
        owner_tid = getattr(existing, "_owner_thread_id", cur_tid)
        if existing.is_connected() and owner_tid == cur_tid:
            _engine_instance = existing
            return existing
        # 舊實例已斷線或屬於不同執行緒 -> 先徹底釋放舊 Socket，避免孤兒 Client 佔用槽位
        try:
            existing.disconnect()
        except Exception:
            pass

    if existing is not None and force_new:
        try:
            existing.disconnect()
        except Exception:
            pass

    # 若沿用既有連線池但因斷線/跨執行緒重建，保留原本固定主 _preferred_client_id (非 force_new 時)，防止 ID 飄移
    target_cid = (
        getattr(existing, "_preferred_client_id", existing.client_id)
        if (existing is not None and not force_new)
        else client_id
    )
    new_engine = IBKREngine(port=port, client_id=target_cid)
    _ENGINE_REGISTRY[port] = new_engine
    _engine_instance = new_engine
    return new_engine
