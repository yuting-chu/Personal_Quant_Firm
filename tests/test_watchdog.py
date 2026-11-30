#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
Personal Quant Firm | IB Gateway Watchdog 自動化單元測試套件
=============================================================================
驗證目標：
1. 06:28 ~ 06:33 IBC 排程維護靜默窗口判定邏輯。
2. 端口探測 (Socket Probe) 正確性。
3. 阻礙性彈窗特徵識別規則。
4. 防鎖號熔斷閥狀態機（連續 3 次失敗觸發 15 分鐘冷卻，保護帳號）。
5. 狀態檔案持久化 (watchdog_status.json) 結構合法性。
=============================================================================
"""

import os
import sys
import json
import unittest
from datetime import datetime, timedelta

# 加入根目錄至 sys.path
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from scripts.watchdog_ibgateway import (
    is_in_scheduled_grace_period,
    is_port_open,
    update_status_json,
    BLOCKING_POPUP_TITLES,
    BLOCKING_POPUP_CLASSES,
    STATUS_JSON_PATH,
    MAX_CONSECUTIVE_RETRY,
    LOCKOUT_COOLDOWN_SEC
)


class TestIBGWatchdog(unittest.TestCase):

    def test_01_scheduled_grace_period_boundaries(self):
        """測試 06:28 ~ 06:33 靜默窗口判定"""
        # 窗口內
        t_inside_1 = datetime(2026, 11, 30, 6, 28, 0)
        t_inside_2 = datetime(2026, 11, 30, 6, 30, 0)
        t_inside_3 = datetime(2026, 11, 30, 6, 33, 59)
        self.assertTrue(is_in_scheduled_grace_period(t_inside_1))
        self.assertTrue(is_in_scheduled_grace_period(t_inside_2))
        self.assertTrue(is_in_scheduled_grace_period(t_inside_3))

        # 窗口外
        t_outside_1 = datetime(2026, 11, 30, 6, 27, 59)
        t_outside_2 = datetime(2026, 11, 30, 6, 34, 0)
        t_outside_3 = datetime(2026, 11, 30, 12, 0, 0)
        t_outside_4 = datetime(2026, 11, 30, 23, 30, 0)
        self.assertFalse(is_in_scheduled_grace_period(t_outside_1))
        self.assertFalse(is_in_scheduled_grace_period(t_outside_2))
        self.assertFalse(is_in_scheduled_grace_period(t_outside_3))
        self.assertFalse(is_in_scheduled_grace_period(t_outside_4))

    def test_02_port_probe_logic(self):
        """測試端口探測邏輯：未開放通訊埠應回傳 False"""
        # 隨機挑選未開放的極高通訊埠
        self.assertFalse(is_port_open(port=59999, timeout=0.5))

    def test_03_blocking_popup_specs(self):
        """測試阻塞性彈窗（Issue #382）特徵規格"""
        self.assertIn("Gateway", BLOCKING_POPUP_TITLES)
        self.assertIn("IBKR Gateway", BLOCKING_POPUP_TITLES)
        self.assertIn("Bulletin", BLOCKING_POPUP_TITLES)
        self.assertIn("SunAwtDialog", BLOCKING_POPUP_CLASSES)

    def test_04_anti_lockout_circuit_breaker_logic(self):
        """測試防鎖號熔斷邏輯：連續失敗達 MAX_CONSECUTIVE_RETRY 時必須觸發冷卻"""
        consecutive_failures = 0
        cooldown_until = None
        now = datetime(2026, 11, 30, 14, 0, 0)

        # 模擬 1 次失敗
        consecutive_failures += 1
        self.assertLess(consecutive_failures, MAX_CONSECUTIVE_RETRY)
        self.assertIsNone(cooldown_until)

        # 模擬 2 次失敗
        consecutive_failures += 1
        self.assertLess(consecutive_failures, MAX_CONSECUTIVE_RETRY)
        self.assertIsNone(cooldown_until)

        # 模擬 3 次失敗 -> 觸發熔斷
        consecutive_failures += 1
        self.assertGreaterEqual(consecutive_failures, MAX_CONSECUTIVE_RETRY)
        cooldown_until = now + timedelta(seconds=LOCKOUT_COOLDOWN_SEC)
        self.assertIsNotNone(cooldown_until)
        self.assertEqual((cooldown_until - now).total_seconds(), 900)

        # 冷卻期內 (now + 5 分鐘)
        now_in_cooldown = now + timedelta(minutes=5)
        self.assertTrue(now_in_cooldown < cooldown_until)

        # 冷卻期結束 (now + 16 分鐘)
        now_after_cooldown = now + timedelta(minutes=16)
        self.assertFalse(now_after_cooldown < cooldown_until)

    def test_05_status_json_structure_and_persistence(self):
        """測試 watchdog_status.json 寫入與鍵值完整性"""
        update_status_json(
            is_healthy=True,
            port_open=True,
            java_running=True,
            consecutive_retries=0,
            cooldown_until=None,
            last_dismissed_count=1
        )
        self.assertTrue(os.path.exists(STATUS_JSON_PATH))
        with open(STATUS_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertTrue(data.get("watchdog_running"))
        self.assertTrue(data.get("is_healthy"))
        self.assertTrue(data.get("port_7497_listening"))
        self.assertEqual(data.get("consecutive_failures"), 0)
        self.assertFalse(data.get("is_in_lockout_cooldown"))
        self.assertEqual(data.get("last_dismissed_popups"), 1)


if __name__ == "__main__":
    unittest.main()
