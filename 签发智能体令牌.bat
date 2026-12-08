@echo off
chcp 936 >nul
cd /d "%~dp0"
title 签发智能体令牌
echo ============================================
echo   合同催收系统 - 签发智能体令牌
echo   一人一枚，配到自己的 WorkBuddy / MCP 配置里
echo ============================================
echo.

rem ---- 不生成 __pycache__（与主启动脚本一致）----
set PYTHONDONTWRITEBYTECODE=1
rem 控制台是 936(GBK)，而 Python 3.14 默认按 UTF-8 输出 —— 不指定就会中文乱码。
set PYTHONIOENCODING=gbk

rem 数据库连接参数**不在这里重复写**：core\db.py 会自动去读
rem 「启动合同管理系统.bat」里的 HTCS_DB_*，口令只有那一个源。
rem 在这里再抄一份，改密码时必然漏一处。

rem ---- 自动探测 Python 3.10+（与主启动脚本同一套顺序）----
set PY=
py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1 && set PY=py -3
if not defined PY (
  python -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1 && set PY=python
)
if not defined PY (
  python3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1 && set PY=python3
)
if not defined PY (
  echo [错误] 没找到 Python 3.10 及以上版本。
  echo        请先按《安装说明.txt》装好，再双击本脚本。
  pause
  exit /b 1
)

rem ---- 必须是有 pymysql 的那个 Python（否则连不上库）----
%PY% -c "import pymysql" >nul 2>&1
if errorlevel 1 (
  echo [错误] 当前 Python 没装 pymysql，连不上数据库。
  echo.
  echo   请执行：%PY% -m pip install pymysql
  echo   或者直接双击「启动合同管理系统.bat」——那个脚本能跑起来，就说明解释器是对的。
  echo.
  pause
  exit /b 1
)

set ACCT=
set /p ACCT=请输入账号（直接回车 = superadmin1）：
if "%ACCT%"=="" set ACCT=superadmin1

echo.
%PY% tools\agent_selfcheck.py issue --user %ACCT% --label 我的WorkBuddy
echo.
echo ------------------------------------------------------------
echo 把这串 htcs_ag_ 开头的令牌，粘到：
echo   %%USERPROFILE%%\.workbuddy\mcp.json 的 env.HTCS_AGENT_TOKEN
echo 然后在 WorkBuddy 的连接器管理里点「信任」，重启一次客户端。
echo 令牌只显示这一次；丢了就重新签发（老的记得撤销）。
echo ------------------------------------------------------------
pause
