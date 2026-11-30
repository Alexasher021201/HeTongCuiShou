@echo off
chcp 936 >nul
cd /d "%~dp0"
title 合同管理与催收系统 v1.2.0
echo ============================================
echo   合同管理与催收系统 v1.2.0  正在启动...
echo   浏览器将自动打开 http://127.0.0.1:8771
echo   关闭本窗口即停止系统
echo ============================================
echo.

rem ---- 不生成 __pycache__ 字节码缓存（用户 2026-10-15 口径：目录保持干净）----
rem      对独立脚本同样生效（巡检是 server.py 起的子进程，会继承这个变量）。
set PYTHONDONTWRITEBYTECODE=1

rem ============================================================
rem  数据层：MySQL（2026-10-30 起强制走库，连不上会直接退出）
rem 交付版：数据库口令见下方（compose 自带的开发默认值），正式环境请改
rem ============================================================
set HTCS_DB_HOST=127.0.0.1
set HTCS_DB_PORT=3317
set HTCS_DB_USER=htcs
rem 交付版：这里是 compose 自带的本机开发默认口令，不是私密凭证。
rem 正式环境必须改掉，并同步改 deploy/docker-compose.local.yml 与 数据/mysql。
set HTCS_DB_PASSWORD=htcs_app_2026
set HTCS_DB_NAME=htcs
rem 接口访问范围强制（2026-11-23）：本地与线上一致，不开强制；未标接口只记日志不拦

rem ============================================================
rem  附件存储：腾讯云 COS（留空则回落本地 附件/ 目录）
rem 交付版已清除 COS 密钥（留空则附件存本地）；DB 口令是 compose 自带的开发默认值，正式环境请改
rem ============================================================
set HTCS_COS_BUCKET=
set HTCS_COS_REGION=ap-guangzhou
rem 交付版：COS 密钥留空，用自己的密钥填写；留空则附件存本地 附件/ 目录
set HTCS_COS_SECRET_ID=
set HTCS_COS_SECRET_KEY=
set HTCS_COS_PREFIX=htcs/附件

rem ============================================================
rem  确保数据库可用（2026-11-09）
rem  Docker Desktop 关机后不会自启，容器跟着不在。原来这里只探测不拉起，
rem  双击后要卡几十秒，然后 python 连不上库直接退出 —— 用户看到的就是「打不开」。
rem  现在交给 scripts\ensure_db.ps1：按需启动 Docker Desktop → 起容器 → 等端口。
rem ============================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\ensure_db.ps1"
if errorlevel 1 (
  echo.
  echo [错误] 数据库没有起来，系统无法启动。
  echo        可以先手动打开 Docker Desktop，等右下角鲸鱼图标不再转圈再双击本脚本。
  echo.
  pause
  exit /b 1
)
echo.

rem ---- 自动探测 Python 3.10+（server.py 用了 3.10 的联合类型语法）（顺序：py 启动器 → python → python3）----
set PY=
py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1 && set PY=py -3
if not defined PY (
  python -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1 && set PY=python
)
if not defined PY (
  python3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1 && set PY=python3
)
if not defined PY (
  echo [错误] 未找到 Python 3.10 及以上版本。
  echo        请从 https://www.python.org/downloads/ 安装并勾选 "Add to PATH"，
  echo        或参照《安装说明.txt》使用离线安装方式。
  pause
  exit /b 1
)

rem ---- 已在运行则直接打开页面，否则启动 ----
powershell -NoProfile -Command "try{(Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 'http://127.0.0.1:8771/healthz')|Out-Null;exit 0}catch{exit 1}" >nul 2>&1
if %errorlevel%==0 (
  echo 系统已在运行，直接打开页面...
  start "" "http://127.0.0.1:8771/"
  ping -n 3 127.0.0.1 >nul
  exit /b 0
)

rem ---- 后台等端口真正通了再开浏览器（避免打开时页面还在初始化）----
start "" /b powershell -NoProfile -Command "for($i=0;$i -lt 90;$i++){try{$c=New-Object Net.Sockets.TcpClient;$c.Connect('127.0.0.1',8771);$c.Close();Start-Process 'http://127.0.0.1:8771/';break}catch{Start-Sleep -Seconds 1}}"

echo 正在启动服务，稍后浏览器会自动打开...
echo.
%PY% server.py
if errorlevel 1 (echo. & echo [异常退出] 请截图上方错误信息反馈。& pause)
