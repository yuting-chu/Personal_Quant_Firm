@echo off
chcp 65001 >nul
title IB Gateway Outer Watchdog (守護進程)
echo ========================================================
echo 🛡️ 正在啟動 IB Gateway 外層獨立守護進程 (Watchdog)...
echo    - 監控目標: Port 7497 ^& Java 進程
echo    - 自動消除: Issue #382 宣傳/卡滯彈窗 (SunAwtDialog)
echo    - 熔斷保護: 連續 3 次失敗進入 15 分鐘安全冷卻 (防鎖號)
echo    - 排程豁免: 每日 06:28 ~ 06:33 禮讓 IBC 原生重啟
echo ========================================================
cd /d "%~dp0"
python scripts\watchdog_ibgateway.py --port 7497 --interval 10 --tolerance 45
pause
