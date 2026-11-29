<#
작업 스케줄러에 "ShhoneInvoiceAgent" 등록 — 로그온하면 scripts\run_agent.bat 자동 실행.

  powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1            # 지금 로그인한 사용자 (whoami)
  powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -User "SHHONE-AGENT\ss243"

계정: -User 없으면 `whoami` 결과(실제 로그온 계정, 예: SHHONE-AGENT\ss243, MicrosoftAccount\...)를 쓴다.
      %USERDOMAIN% 은 WORKGROUP 으로 잡힐 수 있어 쓰지 않는다. 등록 전에 NTAccount.Translate 로
      계정이 SID 로 매핑되는지 확인하고, 안 되면 UserId 없이(= 등록하는 현재 사용자) 등록한다.

설정: 트리거 = 그 사용자 로그온, 30초 지연 / 동작 = run_agent.bat (작업 디렉터리 = 저장소)
      실패 시 1분 후 재시작 최대 999회 / 배터리여도 시작·계속 / 이미 실행 중이면 새 인스턴스 안 띄움
      실행 시간 제한 없음 / 사용자가 로그온했을 때만 실행 (대화형, 창 보임) / 일반 권한
schtasks 명령줄 옵션으로는 재시작·배터리·시간 제한을 못 정해서 XML(/XML)로 등록한다. 이미 있으면 덮어씀(/F).
#>
param(
    [string]$User = "",
    [string]$TaskName = "ShhoneInvoiceAgent"
)
$ErrorActionPreference = "Stop"

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$bat = Join-Path $repo "scripts\run_agent.bat"
if (-not (Test-Path $bat)) { throw "run_agent.bat 없음: $bat" }

function Esc([string]$s) { [System.Security.SecurityElement]::Escape($s) }

# 실행 계정 결정: 지정값 또는 whoami → SID 매핑 확인 → 실패하면 계정 없이(현재 사용자)
if (-not $User) { $User = (& whoami.exe).Trim() }
$resolved = $null
try {
    $sid = ([System.Security.Principal.NTAccount]$User).Translate([System.Security.Principal.SecurityIdentifier])
    $resolved = $sid.Translate([System.Security.Principal.NTAccount]).Value   # 정식 표기 (대소문자 등)
    Write-Host "실행 계정: $resolved ($($sid.Value))"
} catch {
    Write-Warning "계정 '$User' 을(를) SID 로 매핑할 수 없음 → 계정 지정 없이 현재 사용자로 등록"
}
if ($resolved) {
    $userIdXml = "<UserId>$(Esc $resolved)</UserId>"
} else {
    $userIdXml = ""
}

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>shhone-invoice-agent: agent.py run 자동 시작 (scripts\run_agent.bat)</Description>
    <URI>\$(Esc $TaskName)</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      $userIdXml
      <Delay>PT30S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      $userIdXml
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>"$(Esc $bat)"</Command>
      <WorkingDirectory>$(Esc $repo)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

$tmp = Join-Path $env:TEMP "$TaskName.xml"
[System.IO.File]::WriteAllText($tmp, $xml, [System.Text.Encoding]::Unicode)
try {
    & schtasks.exe /Create /TN $TaskName /XML $tmp /F
    if ($LASTEXITCODE -ne 0) {
        throw "schtasks /Create 실패 (종료 코드 $LASTEXITCODE). '액세스가 거부되었습니다'면 관리자 PowerShell에서 다시 실행"
    }
} finally {
    Remove-Item $tmp -ErrorAction SilentlyContinue
}
$who = if ($resolved) { $resolved } else { "현재 사용자(계정 미지정)" }
Write-Host ""
Write-Host "등록됨: $TaskName (사용자 $who, 로그온 30초 뒤 $bat)"
Write-Host ""
$info = & schtasks.exe /Query /TN $TaskName /V /FO LIST
$picked = $info | Where-Object { $_ -match '^(작업 이름|TaskName|다음 사용자로 실행|Run As User|상태|Status|로그온 모드|Logon Mode):' }
if (-not $picked) { $picked = $info }   # 알 수 없는 언어 출력이면 전체
$picked | ForEach-Object { Write-Host "  $_" }
Write-Host ""
Write-Host "지금 바로 시작: scripts\agent_ctl.bat start   /   상태: scripts\agent_ctl.bat status"
