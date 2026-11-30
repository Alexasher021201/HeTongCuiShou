# =====================================================================
#  确保 MySQL 就绪（供「启动合同管理系统.bat」调用）
# ---------------------------------------------------------------------
#  2026-11-09 起因：用户双击启动脚本经常「打不开」——
#    Docker Desktop 关机/重启后不会自启，htcs-db 容器跟着不在，
#    server.py 连不上库就直接退出，窗口一闪就没了。
#
#  本脚本按顺序做四件事，任何一步能提前成功就立刻返回：
#    ① 3317 端口已通            → 直接 exit 0
#    ② Docker 引擎没起来         → 启动 Docker Desktop 并等待
#    ③ htcs-db 容器没运行        → docker start 并等待 healthy
#    ④ 等 3317 真正能连上
#
#  退出码：0 = 可用；1 = 失败（调用方负责提示用户）
# =====================================================================

$ErrorActionPreference = "SilentlyContinue"
$DbHost = "127.0.0.1"
$DbPort = 3317
$Container = "htcs-db"

function Test-Port {
    param([string]$HostName, [int]$Port, [int]$TimeoutMs = 1000)
    try {
        $c = New-Object Net.Sockets.TcpClient
        $r = $c.BeginConnect($HostName, $Port, $null, $null)
        $ok = $r.AsyncWaitHandle.WaitOne($TimeoutMs)
        if ($ok) { $c.EndConnect($r); $c.Close(); return $true }
        $c.Close()
    } catch { }
    return $false
}

# ---------- ① 已经通了 ----------
if (Test-Port $DbHost $DbPort) {
    Write-Host "  数据库已在运行（$DbHost`:$DbPort）" -ForegroundColor Green
    exit 0
}

Write-Host "  数据库未启动，正在拉起…" -ForegroundColor Yellow

# ---------- ② 确保 Docker 引擎在跑 ----------
$engineUp = $false
docker info *> $null
if ($LASTEXITCODE -eq 0) { $engineUp = $true }

if (-not $engineUp) {
    # Docker Desktop 的实际安装位置（不同版本两条路径都试）
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\DockerDesktop\Docker Desktop.exe",
        "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe",
        "${env:ProgramFiles(x86)}\Docker\Docker\Docker Desktop.exe"
    )
    $exe = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $exe) {
        Write-Host "  [失败] 没找到 Docker Desktop，请先安装或手动打开它。" -ForegroundColor Red
        exit 1
    }
    Write-Host "  启动 Docker Desktop…（首次可能要 30~60 秒）"
    Start-Process -FilePath $exe | Out-Null

    # 最多等 150 秒，每 3 秒探一次
    for ($i = 0; $i -lt 50; $i++) {
        Start-Sleep -Seconds 3
        docker info *> $null
        if ($LASTEXITCODE -eq 0) { $engineUp = $true; break }
        if ($i % 5 -eq 4) { Write-Host "    仍在等待 Docker 引擎…（$([int](($i+1)*3)) 秒）" }
    }
    if (-not $engineUp) {
        Write-Host "  [失败] Docker 引擎 150 秒内没起来。" -ForegroundColor Red
        exit 1
    }
    Write-Host "  Docker 引擎已就绪" -ForegroundColor Green
}

# ---------- ③ 确保容器在运行 ----------
$running = (docker ps --filter "name=^$Container$" --format "{{.Names}}") 2>$null
if (-not $running) {
    $exists = (docker ps -a --filter "name=^$Container$" --format "{{.Names}}") 2>$null
    if (-not $exists) {
        # 2026-11-30 交接包：新机器第一次启动不会有容器。原来只报错退出，
        # 拷完整个项目过去点启动照样「打不开」。这里直接用包内的 compose 文件创建。
        $Root = Split-Path -Parent $PSScriptRoot
        $Compose = Join-Path $Root "deploy\docker-compose.local.yml"
        if (-not (Test-Path $Compose)) {
            Write-Host "  [失败] 找不到容器 $Container，且缺少 $Compose。" -ForegroundColor Red
            exit 1
        }
        Write-Host "  首次运行：用包内 compose 创建 $Container（数据目录取项目内 数据/mysql）…"
        Push-Location $Root
        docker compose -f "deploy/docker-compose.local.yml" up -d htcs-db *> $null
        Pop-Location
        if ($LASTEXITCODE -ne 0) {
            Write-Host "  [失败] 容器创建失败，请检查 Docker Desktop 是否正常运行。" -ForegroundColor Red
            exit 1
        }
        Write-Host "  容器已创建" -ForegroundColor Green
    }
    Write-Host "  启动数据库容器 $Container…"
    docker start $Container *> $null
}

# ---------- ④ 等「端口通 + 真能查询」都满足 ----------
# 只测端口不够：容器刚起来时端口已监听，但 MySQL 还在初始化，
# 这时连上去会报 Lost connection during query（2026-11-09 实测踩到）。
# 2026-11-30：启动 bat 写的是 HTCS_ 前缀，这里原来只读 HTCC_，
# 对面改了口令也读不到、一直用默认值 —— 两个前缀都认，HTCS_ 优先。
$dbUser = if ($env:HTCS_DB_USER) { $env:HTCS_DB_USER } elseif ($env:HTCC_DB_USER) { $env:HTCC_DB_USER } else { "htcs" }
$dbPwd  = if ($env:HTCS_DB_PASSWORD) { $env:HTCS_DB_PASSWORD } elseif ($env:HTCC_DB_PASSWORD) { $env:HTCC_DB_PASSWORD } else { "htcs_app_2026" }
$dbName = if ($env:HTCS_DB_NAME) { $env:HTCS_DB_NAME } elseif ($env:HTCC_DB_NAME) { $env:HTCC_DB_NAME } else { "htcs" }

for ($i = 0; $i -lt 90; $i++) {
    if (Test-Port $DbHost $DbPort 1500) {
        # 必须给 -u/-p 加引号：PS 5.1 在未加引号时会把 "-u$dbUser" 当成字面参数名，
        # 变量不展开 → 传过去是空用户/空密码 → Access denied（2026-11-09 实测）。
        docker exec $Container mysql "-u$dbUser" "-p$dbPwd" -N -e "SELECT 1" $dbName *> $null
        if ($LASTEXITCODE -eq 0) {
            Write-Host "  数据库已就绪（$DbHost`:$DbPort，查询正常）" -ForegroundColor Green
            exit 0
        }
    }
    if ($i % 5 -eq 4) { Write-Host "    等待数据库完成初始化…（$([int](($i+1)*2)) 秒）" }
    Start-Sleep -Seconds 2
}

Write-Host "  [失败] 端口通了但查询失败。" -ForegroundColor Red
Write-Host "         可执行 docker logs $Container --tail 30 查看原因。" -ForegroundColor Yellow
exit 1
