@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title 合同管理与催收系统 v1.2.0 安装程序
echo ====================================================
echo        合同管理与催收系统 v1.2.0  安装程序
echo ====================================================
echo.
echo 本安装程序将把系统复制到本机并创建桌面快捷方式。
echo.
echo [重要] v1.2.0 起业务数据存在 MySQL 容器（htcs-db）里，
echo        不在安装目录内：删掉安装文件夹不会删掉数据，
echo        但也意味着「删文件夹」不等于卸载干净（容器与数据卷要另外处理，
echo        见 安装说明.txt 第五节）。
echo.

rem ---- 安装目录（直接回车 = C:\合同管理与催收系统）----
set "TARGET=C:\合同管理与催收系统"
set /p USERDIR=安装目录（回车默认 %TARGET%）: 
if not "%USERDIR%"=="" set "TARGET=%USERDIR%"
echo.

if exist "%TARGET%\server.py" (
  echo [提示] 目标目录已存在系统文件，将保留数据仅更新程序文件。
)

echo 正在复制文件到 %TARGET% ...
robocopy "%~dp0." "%TARGET%" /E /NFL /NDL /NJH /NJS /NP ^
  /XD "__pycache__" /XF "*.pyc" >nul
if errorlevel 8 (
  echo [错误] 复制失败，请检查磁盘空间或权限后重试。
  pause
  exit /b 1
)
echo 复制完成。

rem ---- 桌面快捷方式 ----
powershell -NoProfile -Command ^
  "$ws=New-Object -ComObject WScript.Shell; $d=[Environment]::GetFolderPath('Desktop'); " ^
  "$s=$ws.CreateShortcut(\"$d\合同管理与催收系统.lnk\"); " ^
  "$s.TargetPath='%TARGET%\启动合同管理系统.bat'; $s.WorkingDirectory='%TARGET%'; " ^
  "$s.Description='合同管理与催收系统 v1.2.0'; $s.Save()" >nul 2>&1
echo 已创建桌面快捷方式：合同管理与催收系统

rem ---- Docker 环境检查（v1.2.0 起数据在 MySQL 容器里）----
docker version >nul 2>&1
if errorlevel 1 (
  echo.
  echo [注意] 未检测到 Docker Desktop，或它当前没在运行。
  echo        本系统自 v1.2.0 起使用 MySQL 容器（htcs-db:3317）存数据，
  echo        没有 Docker 将无法启动。请安装 Docker Desktop（WSL2 后端）
  echo        并先手动打开一次，完成后重新运行本安装程序。
) else (
  echo [环境] 已检测到 Docker。
)

rem ---- Python 环境检查 ----
set PY=
py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,8) else 1)" >nul 2>&1 && set PY=py -3
if not defined PY ( python -c "import sys; sys.exit(0 if sys.version_info>=(3,8) else 1)" >nul 2>&1 && set PY=python )
if defined PY (
  echo [环境] 已检测到 Python：%PY%
) else (
  echo.
  echo [注意] 未检测到 Python 3.8+。本系统整站（含巡检/时效/驾驶舱）
  echo        都由 Python 运行，请先安装：https://www.python.org/downloads/
  echo        安装时务必勾选 "Add Python to PATH"，完成后重新运行本安装程序。
)

echo.
echo ====================================================
echo   安装完成！双击桌面「合同管理与催收系统」即可启动。
echo   首次使用请阅读 安装目录\安装说明.txt
echo ====================================================
choice /c YN /m "是否立即启动系统 [Y/N]"
if errorlevel 2 exit /b 0
start "" "%TARGET%\启动合同管理系统.bat"
exit /b 0
