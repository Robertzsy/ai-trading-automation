#Requires -RunAsAdministrator
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:ProgramFiles 'ATA-VisitorHost'
$state = Join-Path $root 'state'
$config = Get-Content -Raw -LiteralPath (Join-Path $state 'site.json') | ConvertFrom-Json
# One workspace needs about 384 MB above the gateway's own headroom; the canary
# starts as many as the configured capacity allows.
$free = [int](Get-CimInstance Win32_OperatingSystem | ForEach-Object { $_.FreePhysicalMemory / 1KB })
$minimum = 768
$recommended = 384 + $config.capacity * 384
if ($free -lt $minimum) {
    throw ("The canary cannot start a workspace: {0} MB free, about {1} MB required." -f $free, $minimum)
}
if ($free -lt $recommended) {
    Write-Warning ("{0} MB free; {1} workspaces need about {2} MB. Expect fewer simultaneous spaces than capacity={3}." -f $free, $config.capacity, $recommended, $config.capacity)
}
$proof = Join-Path $state 'canary-ok.json'
if (Test-Path -LiteralPath $proof) { Remove-Item -LiteralPath $proof }
if ((Get-ScheduledTask -TaskName 'ATA Visitor Gateway').State -ne 'Disabled') { throw 'Canary requires the public visitor task to be disabled' }
$node = Join-Path $root 'AiTradingAutomation-Windows-v2.4.0\node\node.exe'
Start-ScheduledTask -TaskName 'ATA Visitor Canary'
try {
    $listener = $null
    for ($n=0; $n -lt 45 -and -not $listener; $n++) {
        Start-Sleep -Seconds 1
        $listener = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort 4580 -State Listen -ErrorAction SilentlyContinue
    }
    if (-not $listener -or (Get-Process -Id $listener.OwningProcess).Path -ine $node) { throw 'Isolated canary failed to listen' }
    & $node (Join-Path $root 'visitors\smoke.mjs') --canary $config.publicHost $config.capacity
    if ($LASTEXITCODE -ne 0) { throw 'Native visitor acceptance failed' }
    for ($n=0; $n -lt 90; $n++) {
        $left = @(Get-ChildItem -LiteralPath $state -File | Where-Object Name -match '^[0-9a-f]{32}\.json$')
        if ($left.Count -eq 0) { break }
        Start-Sleep -Seconds 1
    }
    if ($left.Count) { throw 'A test workspace is still being retired' }
    $proofData = @{at=[DateTime]::UtcNow.ToString('o'); capacity=$config.capacity; host=$config.publicHost;
                   configHash=(Get-FileHash -LiteralPath (Join-Path $state 'site.json')).Hash}
    [IO.File]::WriteAllText($proof, ($proofData | ConvertTo-Json -Compress))
} finally {
    Stop-ScheduledTask -TaskName 'ATA Visitor Canary'
    for ($n=0; $n -lt 15 -and (Get-ScheduledTask -TaskName 'ATA Visitor Canary').State -eq 'Running'; $n++) {
        Start-Sleep -Seconds 1
    }
    & $node (Join-Path $root 'visitors\serve.mjs') drain
    if ($LASTEXITCODE -ne 0) {
        if (Test-Path -LiteralPath $proof) { Remove-Item -LiteralPath $proof }
        throw 'Inspect retained canary cleanup records before activation'
    }
}
Write-Output 'Canary passed and disposed of its visitor workspaces. Public traffic still uses the existing host.'
