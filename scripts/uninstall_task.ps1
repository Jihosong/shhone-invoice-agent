<#
작업 스케줄러 "ShhoneInvoiceAgent" 삭제 (실행 중이면 먼저 정상 종료).

  powershell -ExecutionPolicy Bypass -File scripts\uninstall_task.ps1
#>
param([string]$TaskName = "ShhoneInvoiceAgent")
$ErrorActionPreference = "Stop"

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
& (Join-Path $repo "scripts\agent_ctl.bat") stop
& schtasks.exe /Delete /TN $TaskName /F
if ($LASTEXITCODE -ne 0) { throw "schtasks /Delete 실패 (종료 코드 $LASTEXITCODE) — 등록돼 있지 않거나 권한 부족" }
Write-Host "삭제됨: $TaskName"
