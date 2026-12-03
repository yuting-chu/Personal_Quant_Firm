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
ZOMBIE_DIALOG_TOLERANCE_SEC = 30
HEARTBEAT_STALE_SEC = 180   # AutoTrader 活著但心跳凍結逾 3 分鐘，判定 Gateway 遠端通道假死
MAX_CONSECUTIVE_RETRY = 3
LOCKOUT_COOLDOWN_SEC = 900  # 15 分鐘冷卻

# 每日 IBC 原生排程重啟靜默窗口 (06:28 ~ 06:33)
SCHEDULED_RESTART_START = (6, 28)
SCHEDULED_RESTART_END = (6, 33)

# 平日定時預防性冷重啟設定 (預設每日 13:15 台北時間，可由 --daily-restart HH:MM 調整)
DEFAULT_DAILY_COLD_RESTART_TIME = "13:15"
DAILY_RESTART_WINDOW_MINUTES = 5
DAILY_RESTART_RECENT_SKIP_SEC = 1200  # 若 20 分鐘內剛執行過冷重啟則自動跳過，避免重複震盪

IBC_START_BAT_PATH = r"C:\IBC\StartGateway.bat"
WORKSPACE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STATUS_JSON_PATH = os.path.join(WORKSPACE_DIR, "watchdog_status.json")
DAEMON_STATUS_JSON_PATH = os.path.join(WORKSPACE_DIR, "daemon_status.json")
LOG_FILE_PATH = os.path.join(WORKSPACE_DIR, "watchdog.log")

# Win32 API 常數
WM_CLOSE = 0x0010
BM_CLICK = 0x00F5
GW_CHILD = 5
GW_HWNDNEXT = 2

# 阻礙性廣告/公告彈窗特徵清單 (Issue #382 -> 平滑 WM_CLOSE)
BLOCKING_POPUP_TITLES = {"Gateway", "IBKR Gateway", "Bulletin", "Notice", "Promotion", "Trade Prediction Markets"}
BLOCKING_POPUP_CLASSES = {"SunAwtDialog", "#32770"}

# 致命認證死鎖對話框特徵清單 (Port 7497 仍開但遠端已失聯之「假活著 Zombie」狀態 -> 觸發冷重啟)
FATAL_AUTH_DIALOG_KEYWORDS = (
    "unrecognized username or password",
    "login failed",
    "re-login is required",
    "session disconnected",
)
FATAL_AUTH_EXACT_TITLES = {"Log In"}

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


def terminate_stale_ib_java_processes(
    pids: list[int],
    dry_run: bool = False,
    reason: str = "Port 未開啟或進程假死"
) -> list[int]:
    """清理無回應、假死或排程刷新中的 IB Gateway Java 進程，避免重啟雙開衝突"""
    terminated = []
    for pid in pids:
        if dry_run:
            logger.info(f"🔍 [Dry-Run] 模擬終止 IB Gateway Java 進程 PID={pid} ({reason})")
            terminated.append(pid)
            continue
        try:
            logger.warning(f"🧹 [清理進程] {reason}，正在終止 IB Gateway 進程 PID={pid}...")
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                text=True,
                timeout=5.0
            )
            terminated.append(pid)
        except Exception as e:
            logger.warning(f"⚠️ 終止進程 PID={pid} 失敗: {e}")
    return terminated


def parse_hhmm(time_str: str) -> tuple[int, int] | None:
    """解析 HH:MM 時間字串（例如 '13:15'），空字串或格式無效則回傳 None"""
    if not time_str or not isinstance(time_str, str):
        return None
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return (h, m)
    except ValueError:
        pass
    return None


def should_trigger_daily_cold_restart(
    now: datetime,
    target_hhmm: str,
    last_daily_restart_date: str,
    last_cold_restart_at: datetime | None = None,
    window_minutes: int = DAILY_RESTART_WINDOW_MINUTES,
    recent_skip_sec: int = DAILY_RESTART_RECENT_SKIP_SEC
) -> tuple[bool, str]:
    """
    判斷是否應執行平日每日預防性冷重啟（例如每日 13:15 刷新 Session）：
    - 僅於週一至週五 (weekday < 5) 執行。
    - 每日最多觸發一次 (以 YYYY-MM-DD 鎖定)。
    - 若距離上次冷重啟未滿 20 分鐘，則回傳 (False, 'recently_restarted') 避免重複震盪。
    """
    parsed = parse_hhmm(target_hhmm)
    if parsed is None:
        return False, "disabled"
    if now.weekday() >= 5:
        return False, "weekend"

    today_str = now.strftime("%Y-%m-%d")
    if last_daily_restart_date == today_str:
        return False, "already_done_today"

    cur_min = now.hour * 60 + now.minute
    target_min = parsed[0] * 60 + parsed[1]
    if not (target_min <= cur_min < target_min + window_minutes):
        return False, "outside_window"

    if last_cold_restart_at is not None:
        elapsed = (now - last_cold_restart_at).total_seconds()
        if 0 <= elapsed < recent_skip_sec:
            return False, "recently_restarted"

    return True, "scheduled_due"


def is_pid_alive(pid: int) -> bool:
    """檢測 Windows 進程是否處於真實存活狀態 (STILL_ACTIVE == 259)"""
    if not pid:
        return False
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if handle:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == STILL_ACTIVE)
        return False
    except Exception:
        return False


def check_daemon_heartbeat_stale(
    now: datetime = None,
    status_path: str = DAEMON_STATUS_JSON_PATH,
    stale_sec: int = HEARTBEAT_STALE_SEC,
    last_cold_restart_at: datetime | None = None
) -> tuple[bool, str]:
    """
    應用層 (L7) 交叉健康檢驗：
    若 AutoTrader 進程本身存活，但 daemon_status.json 心跳停滯超過 stale_sec (預設 180 秒)，
    代表遠端 IBKR 通訊已失聯導致同步請求掛起（Port 7497 假活著）。
    """
    if now is None:
        now = datetime.now()

    # 若剛執行過冷重啟，給予 AutoTrader 完整寬限期重連與刷新心跳
    if last_cold_restart_at is not None:
        if 0 <= (now - last_cold_restart_at).total_seconds() < stale_sec:
            return False, ""

    if not os.path.exists(status_path):
        return False, ""

    try:
        with open(status_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False, ""

    if not data.get("is_running"):
        return False, ""

    daemon_pid = data.get("pid")
    if not daemon_pid or not is_pid_alive(daemon_pid):
        return False, ""

    hb_str = data.get("last_heartbeat", "")
    if not hb_str:
        return False, ""

    try:
        last_hb = datetime.strptime(hb_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False, ""

    age_sec = (now - last_hb).total_seconds()
    if age_sec >= stale_sec:
        return True, f"AutoTrader (PID {daemon_pid}) 心跳凍結達 {int(age_sec)} 秒（門檻 {stale_sec}s）"
    return False, ""


def is_fatal_auth_dialog(cls_name: str, title: str) -> bool:
    """判斷視窗是否為 IB Gateway 認證失效死鎖對話框（如 Unrecognized Username or Password / Log In）"""
    if cls_name not in BLOCKING_POPUP_CLASSES:
        return False
    t_clean = (title or "").strip()
    if not t_clean:
        return False
    if t_clean in FATAL_AUTH_EXACT_TITLES:
        return True
    t_lower = t_clean.lower()
    return any(k in t_lower for k in FATAL_AUTH_DIALOG_KEYWORDS)


# ==========================================
# 阻礙性彈窗掃描與死鎖偵測引擎 (Dialog Engine)
# ==========================================
def scan_desktop_dialogs(dry_run: bool = False) -> tuple[list[dict], list[dict]]:
    """
    單次掃描桌面視窗，同時回傳：
    1. dismissed: 符合 Issue #382 並已發送 WM_CLOSE 之廣告/公告彈窗。
    2. fatal_auth_dialogs: 導致 Gateway 假活著死鎖之認證錯誤對話框（不單純關窗，交由外層觸發冷重啟）。
    """
    dismissed = []
    fatal_auth_dialogs = []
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
        return dismissed, fatal_auth_dialogs

    for hwnd, pid, cls_name, title in detected_windows:
        if is_fatal_auth_dialog(cls_name, title):
            fatal_auth_dialogs.append({
                "hwnd": hwnd, "pid": pid, "class": cls_name, "title": title,
                "detected_at": datetime.now().isoformat()
            })
            continue

        # 特徵 1: Class 為 SunAwtDialog 且標題為 Gateway, IBKR Gateway, Bulletin, Notice
        # 特徵 2: 標題屬於 BLOCKING_POPUP_TITLES，且不是主操作主視窗 (SunAwtFrame)
        is_dialog = cls_name in BLOCKING_POPUP_CLASSES
        title_matches = title in BLOCKING_POPUP_TITLES or any(k.lower() in title.lower() for k in ["promotion", "bulletin", "trade prediction"])

        if is_dialog and (title_matches or title == "Gateway"):
            logger.warning(f"⚠️ [彈窗攔截] 發現阻塞性彈窗: HWND={hwnd}, PID={pid}, Class={cls_name}, Title='{title}'")
            if not dry_run:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                logger.info(f"✅ [彈窗關閉] 已向 HWND={hwnd} 發送 WM_CLOSE 信號予以平滑關閉！")
            else:
                logger.info(f"🔍 [Dry-Run] 模擬關閉彈窗 HWND={hwnd} (Title: '{title}')")

            dismissed.append({"hwnd": hwnd, "pid": pid, "class": cls_name, "title": title, "dismissed_at": datetime.now().isoformat()})

    return dismissed, fatal_auth_dialogs


def find_and_dismiss_blocking_dialogs(dry_run: bool = False) -> list[dict]:
    """向下相容介面：僅回傳已攔截並關閉的 Issue #382 阻塞性彈窗清單"""
    dismissed, _ = scan_desktop_dialogs(dry_run=dry_run)
    return dismissed


# ==========================================
# IB Gateway 啟動器 (Launcher)
# ==========================================
INTERACTIVE_DESKTOP = "WinSta0\\Default"


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def get_launch_creationflags() -> int:
    """
    回傳 Windows 合法的 CreateProcess 旗標。
    注意：Win32 API 規定 CREATE_NEW_CONSOLE 與 DETACHED_PROCESS 互斥，
    同時傳入必定引發 [WinError 87] 參數錯誤，故僅使用 CREATE_NEW_CONSOLE。
    """
    return getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0


def spawn_on_interactive_desktop(
    cmd_line: str,
    cwd: str | None = None,
    desktop: str = INTERACTIVE_DESKTOP,
    wait_timeout_ms: int = 0
) -> int:
    """
    透過 Win32 CreateProcessW 並顯式指定 lpDesktop='WinSta0\\Default' 啟動子進程，
    確保即使 Watchdog 執行於背景虛擬桌面 (如 CLI exebox 桌面)，
    所啟動之 IB Gateway 視窗仍直接顯示於使用者主桌面工作列，不會隱形。
    成功回傳新建進程 PID，失敗拋出 OSError。
    """
    if os.name != "nt":
        proc = subprocess.Popen(cmd_line, shell=True, cwd=cwd, close_fds=True)
        return proc.pid

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = desktop
    pi = _PROCESS_INFORMATION()

    cmd_buf = ctypes.create_unicode_buffer(cmd_line)
    flags = get_launch_creationflags()
    ok = k32.CreateProcessW(
        None,
        cmd_buf,
        None,
        None,
        False,
        flags,
        None,
        cwd,
        ctypes.byref(si),
        ctypes.byref(pi)
    )
    if not ok:
        err_code = ctypes.get_last_error()
        raise ctypes.WinError(err_code)

    pid = int(pi.dwProcessId)
    try:
        if wait_timeout_ms > 0:
            k32.WaitForSingleObject(pi.hProcess, int(wait_timeout_ms))
    finally:
        k32.CloseHandle(pi.hProcess)
        k32.CloseHandle(pi.hThread)
    return pid


def launch_ibgateway(dry_run: bool = False) -> bool:
    """呼叫 C:\\IBC\\StartGateway.bat 於使用者主桌面 (WinSta0\\Default) 啟動 IB Gateway 全自動登入"""
    if not os.path.exists(IBC_START_BAT_PATH):
        logger.error(f"❌ 找不到 IBC 啟動批次檔: {IBC_START_BAT_PATH}")
        return False

    if dry_run:
        logger.info(f"🔍 [Dry-Run] 模擬於 {INTERACTIVE_DESKTOP} 呼叫 {IBC_START_BAT_PATH}")
        return True

    bat_dir = os.path.dirname(IBC_START_BAT_PATH)
    try:
        logger.info(f"🚀 [啟動進程] 正在使用者主桌面 ({INTERACTIVE_DESKTOP}) 執行 {IBC_START_BAT_PATH}...")
        pid = spawn_on_interactive_desktop(f'cmd.exe /c "{IBC_START_BAT_PATH}"', cwd=bat_dir)
        logger.info(f"✅ [啟動成功] IBC 啟動器已於主桌面建立 (PID: {pid})。")
        return True
    except Exception as e:
        logger.warning(f"⚠️ 主桌面 CreateProcessW 啟動失敗 ({e})，改用標準 Popen 降級啟動...")
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", IBC_START_BAT_PATH],
                cwd=bat_dir,
                creationflags=get_launch_creationflags(),
                close_fds=True
            )
            return True
        except Exception as e2:
            logger.error(f"❌ 啟動 IB Gateway 失敗: {e2}")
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
    total_dismissed_popups: int = 0,
    daily_cold_restart_time: str = DEFAULT_DAILY_COLD_RESTART_TIME,
    last_daily_restart_date: str = "",
    total_cold_restarts: int = 0,
    zombie_reason: str = ""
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
        "total_dismissed_popups": total_dismissed_popups,
        "daily_cold_restart_time": daily_cold_restart_time,
        "last_daily_restart_date": last_daily_restart_date,
        "total_cold_restarts": total_cold_restarts,
        "zombie_reason": zombie_reason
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
    daily_restart_time: str = DEFAULT_DAILY_COLD_RESTART_TIME,
    run_once: bool = False,
    dry_run: bool = False
):
    """Watchdog 主循環核心邏輯（三層防禦：定時冷重啟 + 假死視窗/心跳偵測 + 斷線自癒）"""
    logger.info("=========================================================")
    logger.info("🛡️ IB Gateway 外層獨立守護進程 (Watchdog v2) 正式啟動")
    logger.info(f"   監控通訊埠: Port {port} | 輪詢頻率: {interval_sec}s | 斷線容忍: {tolerance_sec}s")
    logger.info(f"   平日定時冷重啟: {daily_restart_time or '已停用'} | 假死彈窗門檻: {ZOMBIE_DIALOG_TOLERANCE_SEC}s | 心跳停滯門檻: {HEARTBEAT_STALE_SEC}s")
    logger.info(f"   重試安全上限: {MAX_CONSECUTIVE_RETRY} 次 | 防鎖號冷卻: {LOCKOUT_COOLDOWN_SEC}s (15m)")
    logger.info("=========================================================")

    disconnect_first_detected_at: datetime | None = None
    zombie_dialog_first_detected_at: datetime | None = None
    consecutive_failures = 0
    cooldown_until: datetime | None = None
    total_dismissed_popups = 0
    total_cold_restarts = 0
    last_daily_restart_date = ""
    last_cold_restart_at: datetime | None = None
    last_log_heartbeat = datetime.now() - timedelta(minutes=5)

    # 讀取既有狀態檔中今日是否已做過定時冷重啟（避免 Watchdog 自身重啟時在同窗口內重複執行）
    if os.path.exists(STATUS_JSON_PATH):
        try:
            with open(STATUS_JSON_PATH, "r", encoding="utf-8") as f:
                _old = json.load(f)
                last_daily_restart_date = _old.get("last_daily_restart_date", "")
        except Exception:
            pass

    while True:
        now = datetime.now()

        # 1. 每日 06:28 ~ 06:33 禮讓 IBC 排程維護重啟
        if is_in_scheduled_grace_period(now):
            logger.info("⏸️ [排程維護窗口] 當前為每日 06:28 ~ 06:33，禮讓 IBC 原生 Auto-Restart 流程，暫停主動干預。")
            disconnect_first_detected_at = None
            zombie_dialog_first_detected_at = None
            consecutive_failures = 0
            update_status_json(
                True, False, True, 0, None, 0, total_dismissed_popups,
                daily_restart_time, last_daily_restart_date, total_cold_restarts, ""
            )
            if run_once:
                break
            time.sleep(interval_sec)
            continue

        # 2. 平日每日預防性冷重啟排程 (防線 1：預設每日 13:15 刷新 Session，不受彈窗卡死限制)
        do_daily_restart, daily_reason = should_trigger_daily_cold_restart(
            now, daily_restart_time, last_daily_restart_date, last_cold_restart_at
        )
        if daily_reason == "recently_restarted":
            today_str = now.strftime("%Y-%m-%d")
            logger.info(f"⏭️ [定時冷重啟跳過] 過去 {DAILY_RESTART_RECENT_SKIP_SEC // 60} 分鐘內已執行過冷重啟，跳過今日 {daily_restart_time} 排程刷新。")
            last_daily_restart_date = today_str
        elif do_daily_restart:
            in_cooldown_now = cooldown_until is not None and now < cooldown_until
            if not in_cooldown_now:
                today_str = now.strftime("%Y-%m-%d")
                java_pids_now = get_ib_java_pids()
                logger.info(f"⏰ [每日定時冷重啟] 抵達平日 {daily_restart_time} 預防性維護時點！正在清理舊進程 {java_pids_now} 並重新透過 IBC 登入...")
                if java_pids_now:
                    terminate_stale_ib_java_processes(
                        java_pids_now, dry_run=dry_run, reason=f"抵達平日 {daily_restart_time} 定時冷重啟維護時點"
                    )
                    if not dry_run:
                        time.sleep(3.0)
                launch_ibgateway(dry_run=dry_run)
                last_daily_restart_date = today_str
                last_cold_restart_at = now
                disconnect_first_detected_at = now
                zombie_dialog_first_detected_at = None
                total_cold_restarts += 1
                update_status_json(
                    False, False, False, consecutive_failures, None, 0, total_dismissed_popups,
                    daily_restart_time, last_daily_restart_date, total_cold_restarts, f"每日 {daily_restart_time} 定時冷重啟執行中"
                )
                if run_once:
                    break
                time.sleep(interval_sec)
                continue

        # 3. 掃描桌面視窗：平滑關閉 Issue #382 廣告彈窗 + 偵測致命認證死鎖對話框
        dismissed, fatal_dialogs = scan_desktop_dialogs(dry_run=dry_run)
        dismissed_count = len(dismissed)
        total_dismissed_popups += dismissed_count

        # 4. 健康探針檢查 (L4 Port 7497 + Java 進程 + L7 AutoTrader 心跳交叉驗證)
        port_open = is_port_open(port=port)
        java_pids = get_ib_java_pids()
        java_running = len(java_pids) > 0
        hb_stale, hb_reason = check_daemon_heartbeat_stale(
            now=now, last_cold_restart_at=last_cold_restart_at
        )

        # 5. 評估「假活著（Zombie）」狀態（即使 Port 7497 仍開，但已死鎖或遠端失聯）
        zombie_detected = False
        zombie_reason = ""
        if fatal_dialogs:
            titles_str = ", ".join(sorted({d["title"] for d in fatal_dialogs}))
            if zombie_dialog_first_detected_at is None:
                zombie_dialog_first_detected_at = now
                logger.warning(
                    f"⚠️ [假死預警] 偵測到致命認證死鎖對話框 ({titles_str})，"
                    f"若持續超過 {ZOMBIE_DIALOG_TOLERANCE_SEC} 秒將強制冷重啟 IB Gateway！"
                )
            dialog_age = (now - zombie_dialog_first_detected_at).total_seconds()
            if dialog_age >= ZOMBIE_DIALOG_TOLERANCE_SEC:
                zombie_detected = True
                zombie_reason = f"認證死鎖彈窗 ({titles_str}) 持續 {int(dialog_age)} 秒"
        else:
            zombie_dialog_first_detected_at = None

        if not zombie_detected and hb_stale:
            zombie_detected = True
            zombie_reason = hb_reason

        # 定期輸出心跳日誌 (每 2 分鐘一次，保持日誌整潔)
        if (now - last_log_heartbeat).total_seconds() >= 120 or run_once:
            if port_open and not zombie_detected:
                status_tag = "🟢 正常運作 (HEALTHY)"
            elif zombie_detected:
                status_tag = f"🟠 假活著死鎖 (ZOMBIE: {zombie_reason})"
            elif java_running:
                status_tag = "🟡 啟動等待中"
            else:
                status_tag = "🔴 服務停止 (DOWN)"
            logger.info(f"💓 [心跳] Port {port}: {'開啟' if port_open else '關閉'} | Java 進程: {len(java_pids)} 個 {java_pids} | 狀態: {status_tag}")
            last_log_heartbeat = now

        # 6. 判定與狀態機推進
        if port_open and not zombie_detected:
            # 服務完全健康
            if disconnect_first_detected_at is not None:
                logger.info(f"🎉 [連線恢復] Port {port} 已恢復正常通訊！重置重試計數器與斷線時間戳。")
            disconnect_first_detected_at = None
            consecutive_failures = 0
            cooldown_until = None
            update_status_json(
                True, True, java_running, 0, None, dismissed_count, total_dismissed_popups,
                daily_restart_time, last_daily_restart_date, total_cold_restarts, ""
            )
        else:
            # 服務中斷、未開放、或進入「假活著死鎖 (Zombie)」
            if disconnect_first_detected_at is None:
                disconnect_first_detected_at = now
                if zombie_detected:
                    logger.warning(f"🧟 [假死確診] Port {port} 雖未關閉但已失效：{zombie_reason}")
                else:
                    logger.warning(f"⚠️ [連線警報] 偵測到 Port {port} 斷線或未開放 (Java 狀態: {'運行中' if java_running else '無進程'})，開始累計斷線時間...")

            elapsed_disconnect = (now - disconnect_first_detected_at).total_seconds()

            # 冷卻期滿後自動解除並重置計數器，允許新一輪安全恢復
            if cooldown_until is not None and now >= cooldown_until:
                logger.info("🔓 [冷卻期結束] 15 分鐘防鎖號冷卻已屆滿，重置重試計數器並恢復監控。")
                cooldown_until = None
                consecutive_failures = 0
                disconnect_first_detected_at = now
                zombie_dialog_first_detected_at = None
                elapsed_disconnect = 0.0

            # 檢查是否處於防鎖號冷卻保護期
            in_cooldown = cooldown_until is not None and now < cooldown_until

            # 假死確診（彈窗已等滿 30s 或心跳已凍結 180s）立刻觸發冷重啟；一般斷線需滿 tolerance_sec (45s)
            ready_to_recover = zombie_detected or (elapsed_disconnect >= tolerance_sec)

            if in_cooldown:
                remain = int((cooldown_until - now).total_seconds())
                logger.warning(f"🛑 [防鎖號冷卻中] 為保護 IBKR 帳號免遭永久封鎖，目前處於安全冷卻期 (剩餘 {remain} 秒)，暫不發起重啟。")
                update_status_json(
                    False, port_open, java_running, consecutive_failures, cooldown_until, dismissed_count, total_dismissed_popups,
                    daily_restart_time, last_daily_restart_date, total_cold_restarts, zombie_reason
                )
            elif ready_to_recover:
                if consecutive_failures >= MAX_CONSECUTIVE_RETRY:
                    cooldown_until = now + timedelta(seconds=LOCKOUT_COOLDOWN_SEC)
                    logger.error(f"❌ [觸發防鎖號熔斷] 連續 {consecutive_failures} 次自癒重啟仍未恢復！強制啟動 {LOCKOUT_COOLDOWN_SEC//60} 分鐘安全冷卻，防止官方鎖號！")
                    disconnect_first_detected_at = now
                    zombie_dialog_first_detected_at = None
                    update_status_json(
                        False, port_open, java_running, consecutive_failures, cooldown_until, dismissed_count, total_dismissed_popups,
                        daily_restart_time, last_daily_restart_date, total_cold_restarts, zombie_reason
                    )
                else:
                    consecutive_failures += 1
                    total_cold_restarts += 1
                    trigger_desc = f"假死確診 ({zombie_reason})" if zombie_detected else f"連續斷線達 {int(elapsed_disconnect)} 秒 (門檻 {tolerance_sec}s)"
                    logger.warning(f"🚨 [啟動自癒冷重啟] 觸發原因: {trigger_desc}！發起第 {consecutive_failures}/{MAX_CONSECUTIVE_RETRY} 次完整冷重啟...")
                    if java_pids:
                        terminate_stale_ib_java_processes(java_pids, dry_run=dry_run)
                        if not dry_run:
                            time.sleep(2.5)
                    launch_success = launch_ibgateway(dry_run=dry_run)
                    if launch_success:
                        logger.info(f"⏳ 已送出啟動命令，給予 {tolerance_sec} 秒寬限等待 Java 與 API Socket 建立...")
                    else:
                        logger.warning(f"⚠️ 本次啟動命令失敗，等待 {tolerance_sec} 秒後再評估下一次重試...")
                    disconnect_first_detected_at = now
                    zombie_dialog_first_detected_at = None
                    last_cold_restart_at = now
                    update_status_json(
                        False, False, False, consecutive_failures, None, dismissed_count, total_dismissed_popups,
                        daily_restart_time, last_daily_restart_date, total_cold_restarts, zombie_reason
                    )
            else:
                update_status_json(
                    False, port_open, java_running, consecutive_failures, None, dismissed_count, total_dismissed_popups,
                    daily_restart_time, last_daily_restart_date, total_cold_restarts, zombie_reason
                )

        if run_once:
            break

        time.sleep(interval_sec)


# ==========================================
# CLI 命令列入口
# ==========================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="IB Gateway 外層獨立守護進程 (Watchdog v2)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="監控的 IB Gateway API 通訊埠 (預設: 7497)")
    parser.add_argument("--interval", type=int, default=POLL_INTERVAL_SEC, help="輪詢探測間隔秒數 (預設: 10)")
    parser.add_argument("--tolerance", type=int, default=DISCONNECT_TOLERANCE_SEC, help="斷線重啟容忍秒數 (預設: 45)")
    parser.add_argument("--daily-restart", type=str, default=DEFAULT_DAILY_COLD_RESTART_TIME, help="平日每日預防性冷重啟時間 HH:MM (預設: 13:15，空字串代表停用)")
    parser.add_argument("--once", action="store_true", help="執行單次探測與彈窗清理後退出 (用於健康檢查)")
    parser.add_argument("--dry-run", action="store_true", help="僅模擬檢測，不發送真實關閉彈窗或重啟命令")
    args = parser.parse_args()

    run_watchdog(
        port=args.port,
        interval_sec=args.interval,
        tolerance_sec=args.tolerance,
        daily_restart_time=args.daily_restart,
        run_once=args.once,
        dry_run=args.dry_run
    )
