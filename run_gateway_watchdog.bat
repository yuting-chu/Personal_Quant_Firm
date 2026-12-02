@echo off
chcp 65001 >nul
title IB Gateway Outer Watchdog v2 (外層守護進程)
echo ========================================================
echo 🛡️ 正在啟動 IB Gateway 外層獨立守護進程 (Watchdog v2)...
echo    - 監控目標: Port 7497 ^& IB Gateway Java 進程
echo    - 平日定時: 每日 13:15 預防性冷重啟刷新 Session
echo    - 假死自癒: 認證死鎖彈窗 (30s) 與 AutoTrader 心跳凍結 (180s) 自動冷重啟
echo    - 廣告消除: Issue #382 宣傳/卡滯彈窗平滑關閉
echo    - 熔斷保護: 連續 3 次失敗進入 15 分鐘安全冷卻 (防鎖號)
echo    - 排程豁免: 每日 06:28 ~ 06:33 禮讓 IBC 原生重啟
echo ========================================================
cd /d "%~dp0"
python scripts\watchdog_ibgateway.py --port 7497 --interval 10 --tolerance 45 --daily-restart 13:15
pause
