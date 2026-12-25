# Register or run a daily Intel Radar briefing task on Windows Task Scheduler.
# Secrets (FEISHU_WEBHOOK_URL, DINGTALK_WEBHOOK_URL, SLACK_WEBHOOK_URL, SMTP_*)
# must be configured via user/machine environment variables — never hardcoded here.
#
# Examples:
#   Register daily task at 08:30:
#     .\windows-task-scheduler.ps1 -Register -DailyTime "08:30" -Preset "ai-radar" -ExportFormat "html" -PushTarget "feishu"
#   Run once immediately:
#     .\windows-task-scheduler.ps1 -RunNow -Preset "ai-radar" -ExportFormat "md"

[CmdletBinding()]
param(
    [switch]$Register,
    [switch]$RunNow,
    [string]$TaskName = "IntelRadarDailyBriefing",
    [string]$DailyTime = "08:30",
    [string]$Preset = "ai-radar",
    [string]$SeenScope = "daily",
    [int]$Hours = 48,
    [ValidateSet("md", "html", "json")]
    [string]$ExportFormat = "md",
    [ValidateSet("", "feishu", "dingtalk", "slack", "email")]
    [string]$PushTarget = "",
    [string]$OutputDir = "$HOME\.intel-radar\digests",
    [string]$PythonExe = "python",
    [string]$RepoRoot = ""
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
} catch {
}

if ($Register) {
    $scriptPath = $MyInvocation.MyCommand.Path
    $argList = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$scriptPath`"",
        "-RunNow",
        "-Preset", "`"$Preset`"",
        "-SeenScope", "`"$SeenScope`"",
        "-Hours", "$Hours",
        "-ExportFormat", "`"$ExportFormat`"",
        "-OutputDir", "`"$OutputDir`"",
        "-PythonExe", "`"$PythonExe`""
    )
    if ($PushTarget) {
        $argList += @("-PushTarget", "`"$PushTarget`"")
    }
    if ($RepoRoot) {
        $argList += @("-RepoRoot", "`"$RepoRoot`"")
    }

    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($argList -join " ")
    $trigger = New-ScheduledTaskTrigger -Daily -At $DailyTime
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "Registered scheduled task '$TaskName' daily at $DailyTime."
    if (-not $RunNow) {
        exit 0
    }
}

if ($RunNow -or -not $Register) {
    if ($RepoRoot) {
        $srcPath = Join-Path $RepoRoot "src"
        $env:PYTHONPATH = $srcPath
    }
    if (-not (Test-Path -Path $OutputDir)) {
        New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
    }

    $dateStr = (Get-Date).ToString("yyyy-MM-dd")
    $jsonOut = Join-Path $OutputDir "radar-$dateStr.json"
    $mdOut = Join-Path $OutputDir "briefing-$dateStr.md"
    $exportOut = Join-Path $OutputDir "briefing-$dateStr.$ExportFormat"

    & intel-radar-cli radar --preset $Preset --hours $Hours --exclude-seen --seen-scope $SeenScope --mark-seen | Set-Content -Path $jsonOut -Encoding UTF8
    if ($LASTEXITCODE -ne 0) {
        throw "intel-radar-cli radar failed with exit code $LASTEXITCODE"
    }

    $renderPy = @"
import json, pathlib, sys
from intel_radar_mcp.delivery import render_radar_markdown, export_briefing
raw = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
items = raw.get('data') or []
md = render_radar_markdown(items, title='Intel Radar Daily Briefing', date_str=sys.argv[4])
pathlib.Path(sys.argv[2]).write_text(md, encoding='utf-8')
exported = export_briefing(md, fmt=sys.argv[5], title='Intel Radar Daily Briefing', meta=raw.get('meta') or {})
pathlib.Path(sys.argv[3]).write_text(exported, encoding='utf-8')
"@
    & $PythonExe -c $renderPy $jsonOut $mdOut $exportOut $dateStr $ExportFormat
    if ($LASTEXITCODE -ne 0) {
        throw "Rendering/exporting briefing failed with exit code $LASTEXITCODE"
    }

    Write-Host "Saved briefing to $exportOut"

    if ($PushTarget) {
        & intel-radar-cli push --target $PushTarget --file $mdOut --title "Intel Radar Daily Briefing ($dateStr)"
        if ($LASTEXITCODE -ne 0) {
            throw "intel-radar-cli push ($PushTarget) failed with exit code $LASTEXITCODE"
        }
        Write-Host "Pushed briefing to target '$PushTarget'."
    }
}
