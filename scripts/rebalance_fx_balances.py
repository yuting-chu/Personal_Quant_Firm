#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Personal Quant Firm | 外匯現鈔餘額平帳與多幣種再平衡工具 (FX Cash Balance Rebalancer)
========================================================================
用途：
1. 查詢 IBKR 帳戶 ($LEDGER) 當前外幣現鈔餘額 (EUR 負債與 JPY 多頭)。
2. 消除因歷史 CASH 交易產生的現鈔負債 (-60,000 EUR) 與多幣種匯兌曝險 (+18,949,770 JPY)。
3. 當市場開市時 (週一開盤)，一鍵執行換匯平帳，將外匯敞口全數平準歸零至 USD 計價基準。
"""

import sys
import os
import argparse
import logging

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from modules.ibkr_engine import get_ibkr_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("FXRebalancer")


def main():
    parser = argparse.ArgumentParser(description="IBKR 外匯現鈔餘額平帳工具")
    parser.add_argument("--port", type=int, default=7497, help="TWS / Gateway 端口 (預設 7497)")
    parser.add_argument("--client-id", type=int, default=888, help="連線 Client ID (預設 888)")
    parser.add_argument("--execute", action="store_true", help="實際向 IBKR 送出平帳訂單 (預設為試算模式)")
    parser.add_argument("--dry-run", action="store_true", help="強制以試算預覽模式執行 (不送出訂單)")
    args = parser.parse_args()

    dry_run = not args.execute or args.dry_run

    print("=" * 65)
    print("🌍 Personal Quant Firm | 外匯現鈔餘額平帳與再平衡工具")
    print(f"模式: {'🔍 試算預覽模式 (DRY-RUN, 不送出訂單)' if dry_run else '🚀 實盤執行模式 (LIVE EXECUTION, 即將送單)'}")
    print("=" * 65)

    engine = get_ibkr_engine(port=args.port, client_id=args.client_id)
    if not engine.connect():
        logger.error("無法連線至本地 TWS (Port %d)。請確認 TWS / IB Gateway 已啟動並允許 API 連線。", args.port)
        sys.exit(1)

    res = engine.flatten_fx_cash_balances(dry_run=dry_run)
    if not res.get("success"):
        logger.error("平帳處理失敗: %s", res.get("error", "未知錯誤"))
        sys.exit(1)

    actions = res.get("actions", [])
    if not actions:
        print("\n✅ 目前無顯著非 USD 外匯現鈔負債或多頭敞口，無需進行平帳操作。")
    else:
        print(f"\n📋 偵測到 {len(actions)} 筆待平帳外匯敞口：")
        for i, act in enumerate(actions, 1):
            print(f"  [{i}] 幣別: {act['currency']} | 餘額: {act['current_balance']:,.2f}")
            print(f"      動作: {act['description']}")
            print(f"      狀態: {act['status']}" + (f" (Order ID: {act.get('order_id')})" if act.get('order_id') else ""))

    if dry_run and actions:
        print("\n💡 提示：若確認執行平帳，請加上參數 `--execute` 重新執行：")
        print("    python scripts/rebalance_fx_balances.py --execute")

    print("=" * 65)


if __name__ == "__main__":
    main()
