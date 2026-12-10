param(
    [switch]$Build,
    [switch]$NoKillOld
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root

# 1. 自动加载本地未入库的 .env.local（可选，用于配置 SVN_USERNAME / SVN_PASSWORD / RUNNER_TOKEN 等）
$envLocal = Join-Path $Root '.env.local'
if (Test-Path -LiteralPath $envLocal) {
    foreach ($raw in Get-Content -LiteralPath $envLocal -Encoding UTF8) {
        $line = $raw.Trim()
        if (-not $line -or $line.StartsWith('#') -or -not $line.Contains('=')) { continue }
        $idx = $line.IndexOf('=')
        $k = $line.Substring(0, $idx).Trim()
        $v = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
        if ($k -and -not [Environment]::GetEnvironmentVariable($k)) {
            [Environment]::SetEnvironmentVariable($k, $v, 'Process')
        }
    }
}

# 2. 清理可能干扰内网 SVN 与大模型的代理环境变量，并确保 Windows APPDATA 指向真实用户目录
foreach ($name in @('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')) {
    Remove-Item "Env:$name" -ErrorAction SilentlyContinue
}
$realProfile = [Environment]::GetFolderPath('UserProfile')
$realAppData = [Environment]::GetFolderPath('ApplicationData')
if ($realProfile -and (-not $env:USERPROFILE -or -not (Test-Path -LiteralPath (Join-Path $env:USERPROFILE 'AppData\Roaming\Subversion\auth')))) {
    $env:USERPROFILE = $realProfile
}
if ($realAppData -and (-not $env:APPDATA -or -not (Test-Path -LiteralPath (Join-Path $env:APPDATA 'Subversion\auth')))) {
    $env:APPDATA = $realAppData
}

# 3. 检查前端构建产物（缺失或指定 -Build 时自动构建）
$distIndex = Join-Path $Root 'frontend\dist\index.html'
if ($Build -or -not (Test-Path -LiteralPath $distIndex)) {
    Write-Host '正在构建前端界面 (frontend/dist)...'
    & npm.cmd --prefix (Join-Path $Root 'frontend') run build
    if ($LASTEXITCODE -ne 0) {
        throw "前端构建失败（退出码 $LASTEXITCODE）。"
    }
}

# 4. 查找可用 Python 解释器（优先用户目录 venv，并跳过带 Low Mandatory Level 沙箱标签的 .venv，防止 Windows 拦截 SVN 凭据解密）
$candidates = @(
    (Join-Path $env:USERPROFILE '.venvs\uet-server\Scripts\python.exe'),
    (Join-Path $env:USERPROFILE '.venvs\uet-runner\Scripts\python.exe'),
    (Join-Path $Root '.venv\Scripts\python.exe')
)
$Python = $null
foreach ($cand in $candidates) {
    if (-not (Test-Path -LiteralPath $cand)) { continue }
    $acl = (& icacls $cand 2>$null | Out-String)
    if ($acl -match 'Low Mandatory Level') {
        Write-Warning "跳过带低完整性沙箱标签的 Python（会导致 SVN 无法读取凭据）：$cand"
        continue
    }
    $Python = $cand
    break
}

if (-not $Python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $Python = $cmd.Source }
}
if (-not $Python) {
    throw '未找到可用的 Python 解释器，请先创建虚拟环境并安装依赖。'
}

# 5. 清理旧的 8000 / 8081 端口占用，避免重复启动冲突
if (-not $NoKillOld) {
    foreach ($port in @(8000, 8081)) {
        $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) {
                Write-Host "正在停止占用端口 $port 的旧进程 (PID $($c.OwningProcess))..."
                Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

Write-Host "正在启动 UET 工作流平台（Python: $Python）..."
& $Python (Join-Path $Root 'start_local.py')
