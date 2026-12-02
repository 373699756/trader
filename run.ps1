Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSCommandPath
$Mode = ""
$ForwardArgs = @()

function Show-Usage {
    @"
本地 A 股研究看板

日常使用（不做离线研究）:
  .\run.ps1                         同时启动全部档位 V1、V2、V3、V5
  .\run.ps1 v2                      只启动 V2
  .\run.ps1 v1,v2,v3                同时启动所列档位，Web按钮互斥切换
  .\run.ps1 -h                      查看本帮助

下载与训练:
  .\run.ps1 sync                    依次更新参考、历史和公司资料
  .\run.ps1 sync history            更新历史，自动续传
  .\run.ps1 sync company            更新每股最新公司字段，自动续传
  .\run.ps1 sync company fill       手动补采年度公告
  公司同步可追加 --retained-company-source 文件路径，核验并复用留存公告原文。
  .\run.ps1 train                   使用本地历史训练全部档位
  .\run.ps1 train v1,v5             使用本地历史训练指定档位
  .\run.ps1 train tomorrow          训练 Tomorrow 全部档位
  .\run.ps1 train d25               训练 D25 全部档位
  .\run.ps1 train v3 tomorrow       只训练 V3 的 Tomorrow 策略
  .\run.ps1 train v5 d25            只训练 V5 的 D25 策略

档位以逗号分隔，可自由组合；省略时选择全部。
未完成可重跑原命令续传，仍需处理具体失败原因。
"@ | Write-Host
}

$PublicModes = @("help", "-h", "--help", "sync", "train")

if ($args.Count -gt 0 -and [string]$args[0] -cin $PublicModes) {
    $Mode = [string]$args[0]
    $ForwardArgs = @($args | Select-Object -Skip 1)
} else {
    $ForwardArgs = @($args)
}

if ($Mode -in @("help", "-h", "--help")) {
    Show-Usage
    exit 0
}
$IsServerMode = [string]::IsNullOrEmpty($Mode)
$TrainingScope = @()
if ($Mode -eq "train" -and $ForwardArgs.Count -gt 0 -and $ForwardArgs[-1] -cin @("tomorrow", "d25")) {
    $TrainingScope = @($ForwardArgs[-1])
    $ForwardArgs = @($ForwardArgs | Select-Object -First ($ForwardArgs.Count - 1))
}
if ($Mode -eq "sync") {
    $SyncArgs = $ForwardArgs
    if ($ForwardArgs.Count -ge 3 -and $ForwardArgs[0] -ceq "company" -and
        $ForwardArgs[-2] -ceq "--retained-company-source" -and $ForwardArgs[-1]) {
        $SyncArgs = @($ForwardArgs | Select-Object -First ($ForwardArgs.Count - 2))
    }
    if ($SyncArgs.Count -gt 2 -or
        ($SyncArgs.Count -eq 2 -and ($SyncArgs[0] -cne "company" -or $SyncArgs[1] -cne "fill")) -or
        ($SyncArgs.Count -eq 1 -and $SyncArgs[0] -cnotin @("history", "company"))) {
        [Console]::Error.WriteLine("用法：.\run.ps1 sync [history|company|company fill]。")
        exit 2
    }
} elseif ($ForwardArgs.Count -gt 0) {
    # PowerShell may pass an unquoted comma list as an array; normalize it once.
    $Selection = ($ForwardArgs | ForEach-Object { $_ -join "," }) -join ","
    if ($Selection -cnotmatch '^v(1|2|3|5)(,v(1|2|3|5))*$') {
        [Console]::Error.WriteLine("档位列表只能包含 v1、v2、v3、v5，以逗号分隔且不得重复。")
        exit 2
    }
    $Profiles = $Selection.Split(",")
    if (@($Profiles | Select-Object -Unique).Count -ne $Profiles.Count) {
        [Console]::Error.WriteLine("档位不能重复。")
        exit 2
    }
    $ForwardArgs = @($Selection)
}

$VenvDir = if ($env:VENV_DIR) { $env:VENV_DIR } else { Join-Path $RootDir ".venv" }
$IsWindowsHost = -not $PSVersionTable.ContainsKey("Platform") -or $PSVersionTable.Platform -eq "Win32NT"
$VenvPython = if ($IsWindowsHost) { Join-Path $VenvDir "Scripts\python.exe" } else { Join-Path $VenvDir "bin/python3" }
$Server = if ($IsWindowsHost) { Join-Path $VenvDir "Scripts\trader-server.exe" } else { Join-Path $VenvDir "bin/trader-server" }
$Cli = if ($IsWindowsHost) { Join-Path $VenvDir "Scripts\trader-cli.exe" } else { Join-Path $VenvDir "bin/trader-cli" }
$SelectedEntryPoint = if ($IsServerMode) { $Server } else { $Cli }
$ConfigPath = if ($env:TRADER_CONFIG) { $env:TRADER_CONFIG } else { Join-Path $RootDir "config\runtime.json" }

if (-not (Test-Path $VenvPython)) {
    $Launcher = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $Launcher) {
        $Launcher = Get-Command python3 -ErrorAction SilentlyContinue
    }
    if ($null -eq $Launcher) {
        $Launcher = Get-Command py -ErrorAction SilentlyContinue
    }
    if ($null -eq $Launcher) {
        throw "需要 Python 3.10-3.14。"
    }
    $LauncherPrefix = if ($Launcher.Name -eq "py.exe" -or $Launcher.Name -eq "py") { @("-3") } else { @() }
    & $Launcher.Source @LauncherPrefix -c "import sys; raise SystemExit(not ((3, 10) <= sys.version_info[:2] < (3, 15)))"
    if ($LASTEXITCODE -ne 0) {
        throw "需要 Python 3.10-3.14。"
    }
    & $Launcher.Source @LauncherPrefix -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

$NeedsInstall = -not (Test-Path $SelectedEntryPoint)
if (-not $NeedsInstall) {
    $NeedsInstall = (Get-Item (Join-Path $RootDir "pyproject.toml")).LastWriteTimeUtc -gt (Get-Item $SelectedEntryPoint).LastWriteTimeUtc
}
if (-not $NeedsInstall) {
    try {
        & $SelectedEntryPoint --help *> $null
        $NeedsInstall = $LASTEXITCODE -ne 0
    }
    catch {
        $NeedsInstall = $true
    }
}
if ($NeedsInstall -or $env:FORCE_INSTALL_DEPS -eq "1") {
    # pip 25.1.1 can raise InvalidVersion: '' while resolving extras on Python 3.14.
    & $VenvPython -c 'import pip, sys; raise SystemExit(not (sys.version_info[:2] == (3, 14) and int(pip.__version__.split(".", 1)[0]) < 26))'
    if ($LASTEXITCODE -eq 0) {
        & $VenvPython -m pip install --disable-pip-version-check --upgrade 'pip>=26,<27'
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    }
    & $VenvPython -m pip install --disable-pip-version-check -e $RootDir | ForEach-Object { [Console]::Error.WriteLine($_) }
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

if (-not $env:TRADER_HOST) {
    $env:TRADER_HOST = "127.0.0.1"
}
if (-not $env:TRADER_PORT) {
    $env:TRADER_PORT = "5000"
}
if ($IsServerMode) {
    & $SelectedEntryPoint --config $ConfigPath @ForwardArgs
    exit $LASTEXITCODE
}
& $SelectedEntryPoint --config $ConfigPath $Mode @ForwardArgs @TrainingScope
exit $LASTEXITCODE
