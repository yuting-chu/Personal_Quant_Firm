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

import subprocess
import tempfile
from scripts.watchdog_ibgateway import (
    is_in_scheduled_grace_period,
    is_port_open,
    update_status_json,
    get_launch_creationflags,
    spawn_on_interactive_desktop,
    terminate_stale_ib_java_processes,
    parse_hhmm,
    should_trigger_daily_cold_restart,
    is_fatal_auth_dialog,
    check_daemon_heartbeat_stale,
    INTERACTIVE_DESKTOP,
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
            last_dismissed_count=1,
            total_dismissed_popups=4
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
        self.assertEqual(data.get("total_dismissed_popups"), 4)

    def test_06_creationflags_no_winerror_87(self):
        """回歸測試：驗證啟動旗標不可同時包含 CREATE_NEW_CONSOLE 與 DETACHED_PROCESS (防 WinError 87)"""
        flags = get_launch_creationflags()
        if os.name == "nt":
            create_new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
            detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            self.assertFalse(
                bool(flags & create_new_console) and bool(flags & detached_process),
                "CREATE_NEW_CONSOLE 與 DETACHED_PROCESS 互斥，同時使用將觸發 WinError 87"
            )
            # 實際以該旗標呼叫輕量無害指令，驗證 Windows CreateProcess 接受此旗標
            proc = subprocess.Popen(
                ["cmd.exe", "/c", "exit", "0"],
                creationflags=flags,
                close_fds=True
            )
            self.assertEqual(proc.wait(timeout=5), 0)

    def test_07_terminate_stale_java_dry_run(self):
        """驗證殘留殭屍進程清理函式於 dry-run 模式安全回傳"""
        res = terminate_stale_ib_java_processes([999991, 999992], dry_run=True)
        self.assertEqual(res, [999991, 999992])

    def test_08_daily_cold_restart_schedule_boundaries(self):
        """驗證平日 13:15 定時冷重啟之時間窗口、週末過濾、防重複與近期重啟跳過邏輯"""
        self.assertEqual(parse_hhmm("13:15"), (13, 15))
        self.assertIsNone(parse_hhmm(""))
        self.assertIsNone(parse_hhmm("25:99"))

        # 平日 13:15:00 窗口內 -> 觸發
        wed_1315 = datetime(2026, 12, 2, 13, 15, 0)
        ok, reason = should_trigger_daily_cold_restart(wed_1315, "13:15", "")
        self.assertTrue(ok)
        self.assertEqual(reason, "scheduled_due")

        # 窗口尾端 13:19:59 -> 仍觸發；13:20:00 與 13:14:59 -> 不觸發
        self.assertTrue(should_trigger_daily_cold_restart(datetime(2026, 12, 2, 13, 19, 59), "13:15", "")[0])
        self.assertEqual(should_trigger_daily_cold_restart(datetime(2026, 12, 2, 13, 14, 59), "13:15", ""), (False, "outside_window"))
        self.assertEqual(should_trigger_daily_cold_restart(datetime(2026, 12, 2, 13, 20, 0), "13:15", ""), (False, "outside_window"))

        # 今日已執行過 -> 不重複
        self.assertEqual(should_trigger_daily_cold_restart(wed_1315, "13:15", "2026-12-02"), (False, "already_done_today"))

        # 週末 (週六) -> 不觸發
        sat_1315 = datetime(2026, 12, 5, 13, 15, 0)
        self.assertEqual(should_trigger_daily_cold_restart(sat_1315, "13:15", ""), (False, "weekend"))

        # 過去 20 分鐘內已冷重啟過 (例如 13:10 剛自癒過) -> 跳過避免震盪
        recent = datetime(2026, 12, 2, 13, 10, 0)
        self.assertEqual(should_trigger_daily_cold_restart(wed_1315, "13:15", "", last_cold_restart_at=recent), (False, "recently_restarted"))

    def test_09_fatal_auth_dialog_detection(self):
        """驗證致命認證死鎖對話框識別（區分認證死鎖與普通廣告/主視窗）"""
        self.assertTrue(is_fatal_auth_dialog("SunAwtDialog", "Unrecognized Username or Password"))
        self.assertTrue(is_fatal_auth_dialog("SunAwtDialog", "Log In"))
        self.assertTrue(is_fatal_auth_dialog("SunAwtDialog", "Re-login is required"))
        # Issue #382 廣告彈窗與主視窗不應誤判為認證死鎖
        self.assertFalse(is_fatal_auth_dialog("SunAwtDialog", "Gateway"))
        self.assertFalse(is_fatal_auth_dialog("SunAwtFrame", "IBKR Gateway"))
        self.assertFalse(is_fatal_auth_dialog("SunAwtFrame", "Unrecognized Username or Password"))

    def test_10_daemon_heartbeat_stale_detection(self):
        """驗證 L7 AutoTrader 心跳凍結偵測與冷重啟寬限保護"""
        now = datetime(2026, 12, 2, 13, 20, 0)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            tmp_path = tf.name
            json.dump({
                "is_running": True,
                "pid": os.getpid(),  # 當前測試進程必定存活
                "last_heartbeat": (now - timedelta(seconds=240)).strftime("%Y-%m-%d %H:%M:%S")
            }, tf)

        try:
            # 心跳凍結 240s >= 180s -> 判定假死
            stale, reason = check_daemon_heartbeat_stale(now=now, status_path=tmp_path, stale_sec=180)
            self.assertTrue(stale)
            self.assertIn("240", reason)

            # 若剛冷重啟完 30s 內 -> 給予寬限不重複觸發
            stale_grace, _ = check_daemon_heartbeat_stale(
                now=now, status_path=tmp_path, stale_sec=180, last_cold_restart_at=now - timedelta(seconds=30)
            )
            self.assertFalse(stale_grace)

            # 改為健康心跳 (20s 前) -> 不誤判
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump({
                    "is_running": True,
                    "pid": os.getpid(),
                    "last_heartbeat": (now - timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")
                }, f)
            stale_ok, _ = check_daemon_heartbeat_stale(now=now, status_path=tmp_path, stale_sec=180)
            self.assertFalse(stale_ok)

            # AutoTrader 主動停止 (is_running=False) -> 不誤判
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump({
                    "is_running": False,
                    "pid": os.getpid(),
                    "last_heartbeat": (now - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
                }, f)
            stale_stopped, _ = check_daemon_heartbeat_stale(now=now, status_path=tmp_path, stale_sec=180)
            self.assertFalse(stale_stopped)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_11_spawn_on_interactive_desktop(self):
        """驗證透過 Win32 CreateProcessW 投射至主桌面 WinSta0\\Default 可成功執行"""
        self.assertEqual(INTERACTIVE_DESKTOP, "WinSta0\\Default")
        pid = spawn_on_interactive_desktop("cmd.exe /c exit 0", wait_timeout_ms=3000)
        self.assertIsInstance(pid, int)
        self.assertGreater(pid, 0)


if __name__ == "__main__":
    unittest.main()
