# scripts\chrome_policy.ps1 — (optional, run once in an *elevated* PowerShell)
# Chrome policy: allow https://ai.serp.co.kr and https://[*.]serp.co.kr to reach the local network / loopback
# (Gyeongri-square service on 127.0.0.1) without the "allow local network access?" bubble, for every profile.
# The agent already writes the same allow into its own Chrome profile (no admin needed); this is belt and braces.
# Check afterwards at chrome://policy (unknown names for this Chrome version are shown as unknown and ignored).
$ErrorActionPreference = "Stop"
$base = "HKLM:\SOFTWARE\Policies\Google\Chrome"
$urls = @("https://ai.serp.co.kr", "https://[*.]serp.co.kr")
foreach ($name in "LoopbackNetworkAllowedForUrls", "LocalNetworkAllowedForUrls", "LocalNetworkAccessAllowedForUrls") {
    $key = Join-Path $base $name
    if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }
    $have = (Get-Item $key).Property | ForEach-Object { (Get-ItemProperty $key).$_ }
    $n = ((Get-Item $key).Property | Where-Object { $_ -match '^\d+$' } | ForEach-Object { [int]$_ } | Measure-Object -Maximum).Maximum
    if (-not $n) { $n = 0 }
    foreach ($u in $urls) {
        if ($have -notcontains $u) { $n++; New-ItemProperty -Path $key -Name "$n" -Value $u -PropertyType String | Out-Null; "added $name $n = $u" }
    }
}
"done - restart Chrome or open chrome://policy and press 'Reload policies'"
