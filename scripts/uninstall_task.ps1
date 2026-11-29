<#
작업 스케줄러 "ShhoneInvoiceAgent-DailyRestart"·"ShhoneInvoiceAgent" 삭제 (에이전트가 실행 중이면 먼저 정상 종료).
일일 재시작 작업을 먼저 지움 (지우는 사이에 06:00 재시작이 에이전트를 다시 띄우지 않게).
등록돼 있지 않은 작업(일일 재시작이 없는 옛 설치 등)은 경고만 하고 넘어감.

  powershell -ExecutionPolicy Bypass -File scripts\uninstall_task.ps1
#>
param(
    [string]$TaskName = "ShhoneInvoiceAgent",
    [string]$RestartTaskName = "ShhoneInvoiceAgent-DailyRestart"
)
$ErrorActionPreference = "Stop"

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$failed = @()
foreach ($name in @($RestartTaskName, $TaskName)) {
    if ($name -eq $TaskName) { & (Join-Path $repo "scripts\agent_ctl.bat") stop }
    # cmd 안에서 버림 — PowerShell 5.1 은 ErrorActionPreference=Stop 이면 네이티브 stderr 를 예외로 만듦
    & cmd.exe /c "schtasks /Query /TN `"$name`" >nul 2>&1"
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "등록돼 있지 않음: $name"
        continue
    }
    & schtasks.exe /Delete /TN $name /F
    if ($LASTEXITCODE -ne 0) {
        $failed += $name
        Write-Warning "schtasks /Delete $name 실패 (종료 코드 $LASTEXITCODE) — 권한 부족?"
    } else {
        Write-Host "삭제됨: $name"
    }
}
if ($failed) { throw "삭제 실패: $($failed -join ', ')" }
