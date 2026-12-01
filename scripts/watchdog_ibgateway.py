#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
Personal Quant Firm | IB Gateway Windows 外層守護進程 (Outer Watchdog Daemon)
=============================================================================
職責定位：
1. 監控本地 IB Gateway 存活狀態與 API 通訊埠 (Port 7497)。
2. 自動探測並清除阻塞性宣傳與未識別對話框 (GitHub IBC Issue #382: Unhandled Gateway Dialog)。
3. 防暴力破解與帳號鎖死熔斷閥：連續重啟達 3 次未果時，強制進入 15 分鐘冷卻保護期。
4. 每日清晨 06:28 ~ 06:33 禮讓 IBC 原生 Auto-Restart 排程，避免競爭衝突。
5. 輸出 watchdog_status.json 供前端監控與量化交易守護進程讀取。
=============================================================================
"""

import os
import sys
import time
import json
import socket
import logging
import argparse
import subprocess
from datetime import datetime, timedelta
import ctypes
from ctypes import wintypes

# ==========================================
# 核心常數與路徑配置
# ==========================================
DEFAULT_PORT = 7497
DEFAULT_HOST = "127.0.0.1"
POLL_INTERVAL_SEC = 10
DISCONNECT_TOLERANCE_SEC = 45
MAX_CONSECUTIVE_RETRY = 3
LOCKOUT_COOLDOWN_SEC = 900  # 15 分鐘冷卻

# 每日 IBC 原生排程重啟靜默窗口 (06:28 ~ 06:33)
SCHEDULED_RESTART_START = (6, 28)
SCHEDULED_RESTART_END = (6, 33)

IBC_START_BAT_PATH = r"C:\IBC\StartGateway.bat"
WORKSPACE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STATUS_JSON_PATH = os.path.join(WORKSPACE_DIR, "watchdog_status.json")
LOG_FILE_PATH = os.path.join(WORKSPACE_DIR, "watchdog.log")

# Win32 API 常數
WM_CLOSE = 0x0010
BM_CLICK = 0x00F5
GW_CHILD = 5
GW_HWNDNEXT = 2

# 阻礙性彈窗特徵清單 (Issue #382)
BLOCKING_POPUP_TITLES = {"Gateway", "IBKR Gateway", "Bulletin", "Notice", "Promotion", "Trade Prediction Markets"}
BLOCKING_POPUP_CLASSES = {"SunAwtDialog", "#32770"}

# ==========================================
# 記錄器初始化 (Logger Setup)
# ==========================================
logger = logging.getLogger("IBG_Watchdog")
logger.setLevel(logging.INFO)

if not logger.handlers:
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    # 終端輸出
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)
    logger.addHandler(ch)
    # 檔案輸出
    try:
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(LOG_FILE_PATH, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    except Exception as e:
        logger.warning(f"無法建立 Watchdog 滾動日誌檔案: {e}")

# ==========================================
# Win32 API 跨 Session 視窗掛載 (Desktop Attachment)
# ==========================================
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def attach_to_interactive_desktop() -> bool:
    """掛載至互動式桌面 winsta0\\default，使背景進程可枚舉並操作桌面視窗"""
    try:
        h_winsta = user32.OpenWindowStationW("winsta0", False, 0x037F)
        if h_winsta:
            user32.SetProcessWindowStation(h_winsta)
            h_desk = user32.OpenDesktopW("default", 0, False, 0x01FF)
            if h_desk:
                user32.SetThreadDesktop(h_desk)
                return True
    except Exception as e:
        logger.debug(f"掛載互動式桌面例外: {e}")
    return False


# ==========================================
# 基礎健康探針與時段判定 (Probes & Regimes)
# ==========================================
def is_port_open(port: int = DEFAULT_PORT, host: str = DEFAULT_HOST, timeout: float = 2.0) -> bool:
    """探測目標 Port 是否處於監聽與可握手狀態"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        res = s.connect_ex((host, port))
        s.close()
        return res == 0
    except Exception:
        return False


def is_in_scheduled_grace_period(now: datetime = None) -> bool:
    """檢查當前是否處於每日 06:28 ~ 06:33 IBC 原生例行維護重啟窗口"""
    if now is None:
        now = datetime.now()
    cur_time = (now.hour, now.minute)
    return SCHEDULED_RESTART_START <= cur_time <= SCHEDULED_RESTART_END


def get_ib_java_pids() -> list[int]:
    """獲取正在運行的 IB Gateway / IBC 專屬 Java 進程 ID 列表（嚴格過濾命令列，避免誤殺其他 Java 應用）"""
    pids = []
    try:
        ps_cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" -ErrorAction SilentlyContinue | "
            "Where-Object { $_.CommandLine -match 'ibgateway|ibcalpha|\\\\Jts\\\\' } | "
            "Select-Object -ExpandProperty ProcessId"
        )
        output = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            timeout=6.0
        )
        for line in output.strip().splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
    except Exception as e:
        logger.debug(f"查詢 IB Gateway Java PID 失敗: {e}")
    return pids


def terminate_stale_ib_java_processes(pids: list[int], dry_run: bool = False) -> list[int]:
    """清理無回應或停滯於登出畫面的殘留 IB Gateway Java 進程，避免重啟雙開衝突"""
    terminated = []
    for pid in pids:
        if dry_run:
            logger.info(f"🔍 [Dry-Run] 模擬終止殘留 IB Gateway Java 進程 PID={pid}")
            terminated.append(pid)
            continue
        try:
            logger.warning(f"🧹 [清理殘留] Port 未開啟且進程停滯，正在終止殘留 IB Gateway 進程 PID={pid}...")
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                text=True,
                timeout=5.0
            )
            terminated.append(pid)
        except Exception as e:
            logger.warning(f"⚠️ 終止殘留進程 PID={pid} 失敗: {e}")
    return terminated


# ==========================================
# 阻礙性彈窗掃描與消除引擎 (Dialog Dismissal Engine)
# ==========================================
def find_and_dismiss_blocking_dialogs(dry_run: bool = False) -> list[dict]:
    """
    掃描桌面上的彈窗視窗：
    當偵測到符合 Issue #382 的宣傳或卡滯彈窗 (SunAwtDialog titled 'Gateway' 等)，
    自動發送 WM_CLOSE 消除該視窗，釋放 IBC 自動登入程序。
    """
    dismissed = []
    attach_to_interactive_desktop()

    detected_windows = []

    def enum_cb(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buff = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buff, length + 1)
                title = buff.value.strip()

            cls_buff = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls_buff, 256)
            cls_name = cls_buff.value.strip()

            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

            detected_windows.append((hwnd, pid.value, cls_name, title))
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
    except Exception as e:
        logger.error(f"EnumWindows 視窗枚舉失敗: {e}")
        return dismissed

    for hwnd, pid, cls_name, title in detected_windows:
        # 特徵 1: Class 為 SunAwtDialog 且標題為 Gateway, IBKR Gateway, Bulletin, Notice
        # 特徵 2: 標題屬於 BLOCKING_POPUP_TITLES，且不是主操作主視窗 (SunAwtFrame)
        is_dialog = cls_name in BLOCKING_POPUP_CLASSES
        title_matches = title in BLOCKING_POPUP_TITLES or any(k.lower() in title.lower() for k in ["promotion", "bulletin", "trade prediction"])

        if is_dialog and (title_matches or title == "Gateway"):
            logger.warning(f"⚠️ [彈窗攔截] 發現阻塞性彈窗: HWND={hwnd}, PID={pid}, Class={cls_name}, Title='{title}'")
            if not dry_run:
                # 嘗試發送 WM_CLOSE (0x0010)
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                logger.info(f"✅ [彈窗關閉] 已向 HWND={hwnd} 發送 WM_CLOSE 信號予以平滑關閉！")
            else:
                logger.info(f"🔍 [Dry-Run] 模擬關閉彈窗 HWND={hwnd} (Title: '{title}')")

            dismissed.append({"hwnd": hwnd, "pid": pid, "class": cls_name, "title": title, "dismissed_at": datetime.now().isoformat()})

    return dismissed


# ==========================================
# IB Gateway 啟動器 (Launcher)
# ==========================================
def get_launch_creationflags() -> int:
    """
    回傳 Windows 合法的 CreateProcess 旗標。
    注意：Win32 API 規定 CREATE_NEW_CONSOLE 與 DETACHED_PROCESS 互斥，
    同時傳入必定引發 [WinError 87] 參數錯誤，故僅使用 CREATE_NEW_CONSOLE。
    """
    return getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0


def launch_ibgateway(dry_run: bool = False) -> bool:
    """呼叫 C:\\IBC\\StartGateway.bat 啟動 IB Gateway 全自動登入"""
    if not os.path.exists(IBC_START_BAT_PATH):
        logger.error(f"❌ 找不到 IBC 啟動批次檔: {IBC_START_BAT_PATH}")
        return False

    if dry_run:
        logger.info(f"🔍 [Dry-Run] 模擬呼叫 {IBC_START_BAT_PATH}")
        return True

    try:
        logger.info(f"🚀 [啟動進程] 正在執行 {IBC_START_BAT_PATH}...")
        subprocess.Popen(
            ["cmd.exe", "/c", IBC_START_BAT_PATH],
            cwd=os.path.dirname(IBC_START_BAT_PATH),
            creationflags=get_launch_creationflags(),
            close_fds=True
        )
        return True
    except Exception as e:
        logger.error(f"❌ 啟動 IB Gateway 失敗: {e}")
        return False


# ==========================================
# 狀態檔案持久化 (Status Writer)
# ==========================================
def update_status_json(
    is_healthy: bool,
    port_open: bool,
    java_running: bool,
    consecutive_retries: int,
    cooldown_until: datetime = None,
    last_dismissed_count: int = 0,
    total_dismissed_popups: int = 0
):
    """寫入 watchdog_status.json 提供全局可觀測性"""
    now = datetime.now()
    in_cooldown = cooldown_until is not None and now < cooldown_until
    cooldown_remaining_sec = max(0, int((cooldown_until - now).total_seconds())) if in_cooldown else 0

    status = {
        "watchdog_running": True,
        "watchdog_pid": os.getpid(),
        "last_heartbeat": now.strftime("%Y-%m-%d %H:%M:%S"),
        "is_healthy": is_healthy,
        "port_7497_listening": port_open,
        "java_process_active": java_running,
        "consecutive_failures": consecutive_retries,
        "is_in_lockout_cooldown": in_cooldown,
        "cooldown_remaining_sec": cooldown_remaining_sec,
        "cooldown_until": cooldown_until.strftime("%Y-%m-%d %H:%M:%S") if cooldown_until else None,
        "in_scheduled_grace_period": is_in_scheduled_grace_period(now),
        "last_dismissed_popups": last_dismissed_count,
        "total_dismissed_popups": total_dismissed_popups
    }

    tmp_path = STATUS_JSON_PATH + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, STATUS_JSON_PATH)
    except Exception as e:
        logger.debug(f"更新 watchdog_status.json 失敗: {e}")


# ==========================================
# 守護進程主循環 (Main Watchdog Loop)
# ==========================================
def run_watchdog(
    port: int = DEFAULT_PORT,
    interval_sec: int = POLL_INTERVAL_SEC,
    tolerance_sec: int = DISCONNECT_TOLERANCE_SEC,
    run_once: bool = False,
    dry_run: bool = False
):
    """Watchdog 主循環核心邏輯"""
    logger.info("=========================================================")
    logger.info("🛡️ IB Gateway 外層獨立守護進程 (Watchdog) 正式啟動")
    logger.info(f"   監控通訊埠: Port {port} | 輪詢頻率: {interval_sec}s | 容忍超時: {tolerance_sec}s")
    logger.info(f"   重試安全上限: {MAX_CONSECUTIVE_RETRY} 次 | 防鎖號冷卻: {LOCKOUT_COOLDOWN_SEC}s (15m)")
    logger.info("=========================================================")

    disconnect_first_detected_at: datetime | None = None
    consecutive_failures = 0
    cooldown_until: datetime | None = None
    total_dismissed_popups = 0
    last_log_heartbeat = datetime.now() - timedelta(minutes=5)

    while True:
        now = datetime.now()

        # 1. 每日 06:28 ~ 06:33 禮讓 IBC 排程維護重啟
        if is_in_scheduled_grace_period(now):
            logger.info("⏸️ [排程維護窗口] 當前為每日 06:28 ~ 06:33，禮讓 IBC 原生 Auto-Restart 流程，暫停主動干預。")
            disconnect_first_detected_at = None
            consecutive_failures = 0
            update_status_json(True, False, True, 0, None, 0, total_dismissed_popups)
            if run_once:
                break
            time.sleep(interval_sec)
            continue

        # 2. 自動探測並清除阻塞性彈窗 (Issue #382)
        dismissed = find_and_dismiss_blocking_dialogs(dry_run=dry_run)
        dismissed_count = len(dismissed)
        total_dismissed_popups += dismissed_count

        # 3. 健康探針檢查 (Port 7497 與 Java 進程)
        port_open = is_port_open(port=port)
        java_pids = get_ib_java_pids()
        java_running = len(java_pids) > 0

        # 定期輸出心跳日誌 (每 2 分鐘一次，保持日誌整潔)
        if (now - last_log_heartbeat).total_seconds() >= 120 or run_once:
            status_tag = "🟢 正常運作 (HEALTHY)" if port_open else ("🟡 啟動等待中" if java_running else "🔴 服務停止 (DOWN)")
            logger.info(f"💓 [心跳] Port {port}: {'開啟' if port_open else '關閉'} | Java 進程: {len(java_pids)} 個 {java_pids} | 狀態: {status_tag}")
            last_log_heartbeat = now

        # 4. 判定與狀態機推進
        if port_open:
            # 服務完全健康
            if disconnect_first_detected_at is not None:
                logger.info(f"🎉 [連線恢復] Port {port} 已恢復正常通訊！重置重試計數器與斷線時間戳。")
            disconnect_first_detected_at = None
            consecutive_failures = 0
            cooldown_until = None
            update_status_json(True, True, java_running, 0, None, dismissed_count, total_dismissed_popups)
        else:
            # 服務中斷或尚未開啟
            if disconnect_first_detected_at is None:
                disconnect_first_detected_at = now
                logger.warning(f"⚠️ [連線警報] 偵測到 Port {port} 斷線或未開放 (Java 狀態: {'運行中' if java_running else '無進程'})，開始累計斷線時間...")

            elapsed_disconnect = (now - disconnect_first_detected_at).total_seconds()

            # 冷卻期滿後自動解除並重置計數器，允許新一輪安全恢復
            if cooldown_until is not None and now >= cooldown_until:
                logger.info("🔓 [冷卻期結束] 15 分鐘防鎖號冷卻已屆滿，重置重試計數器並恢復監控。")
                cooldown_until = None
                consecutive_failures = 0
                disconnect_first_detected_at = now
                elapsed_disconnect = 0.0

            # 檢查是否處於防鎖號冷卻保護期
            in_cooldown = cooldown_until is not None and now < cooldown_until

            if in_cooldown:
                remain = int((cooldown_until - now).total_seconds())
                logger.warning(f"🛑 [防鎖號冷卻中] 為保護 IBKR 帳號免遭永久封鎖，目前處於安全冷卻期 (剩餘 {remain} 秒)，暫不發起重啟。")
                update_status_json(False, False, java_running, consecutive_failures, cooldown_until, dismissed_count, total_dismissed_popups)
            elif elapsed_disconnect >= tolerance_sec:
                # 斷線超過容忍門檻，啟動重啟判定
                if consecutive_failures >= MAX_CONSECUTIVE_RETRY:
                    cooldown_until = now + timedelta(seconds=LOCKOUT_COOLDOWN_SEC)
                    logger.error(f"❌ [觸發防鎖號熔斷] 連續 {consecutive_failures} 次自癒重啟後 Port {port} 仍未恢復！強制啟動 {LOCKOUT_COOLDOWN_SEC//60} 分鐘安全冷卻，防止官方鎖號！")
                    disconnect_first_detected_at = now
                    update_status_json(False, False, java_running, consecutive_failures, cooldown_until, dismissed_count, total_dismissed_popups)
                else:
                    consecutive_failures += 1
                    logger.warning(f"🚨 [斷線超時] Port {port} 連續斷線達 {int(elapsed_disconnect)} 秒 (門檻 {tolerance_sec}s)！發起第 {consecutive_failures}/{MAX_CONSECUTIVE_RETRY} 次自癒重啟...")
                    # 若殘留殭屍 IB Gateway Java 進程，先安全清理再重新拉起
                    if java_pids:
                        terminate_stale_ib_java_processes(java_pids, dry_run=dry_run)
                        if not dry_run:
                            time.sleep(2.0)
                    launch_success = launch_ibgateway(dry_run=dry_run)
                    if launch_success:
                        logger.info(f"⏳ 已送出啟動命令，給予 {tolerance_sec} 秒寬限等待 Java 與 API Socket 建立...")
                    else:
                        logger.warning(f"⚠️ 本次啟動命令失敗，等待 {tolerance_sec} 秒後再評估下一次重試...")
                    disconnect_first_detected_at = now  # 無論成功或失敗均重置計時，避免每 10 秒連環轟炸
                    update_status_json(False, False, java_running, consecutive_failures, None, dismissed_count, total_dismissed_popups)
            else:
                update_status_json(False, False, java_running, consecutive_failures, None, dismissed_count, total_dismissed_popups)

        if run_once:
            break

        time.sleep(interval_sec)


# ==========================================
# CLI 命令列入口
# ==========================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="IB Gateway 外層獨立守護進程 (Watchdog)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="監控的 IB Gateway API 通訊埠 (預設: 7497)")
    parser.add_argument("--interval", type=int, default=POLL_INTERVAL_SEC, help="輪詢探測間隔秒數 (預設: 10)")
    parser.add_argument("--tolerance", type=int, default=DISCONNECT_TOLERANCE_SEC, help="斷線重啟容忍秒數 (預設: 45)")
    parser.add_argument("--once", action="store_true", help="執行單次探測與彈窗清理後退出 (用於健康檢查)")
    parser.add_argument("--dry-run", action="store_true", help="僅模擬檢測，不發送真實關閉彈窗或重啟命令")
    args = parser.parse_args()

    run_watchdog(
        port=args.port,
        interval_sec=args.interval,
        tolerance_sec=args.tolerance,
        run_once=args.once,
        dry_run=args.dry_run
    )
