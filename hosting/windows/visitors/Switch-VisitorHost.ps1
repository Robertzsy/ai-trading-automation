#Requires -RunAsAdministrator
[CmdletBinding()]
param([Parameter(Mandatory)][ValidateSet('Activate','Rollback')][string]$Action)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:ProgramFiles 'ATA-VisitorHost'
$state = Join-Path $root 'state'
$siteFile = Join-Path $state 'site.json'
$site = Get-Content -Raw -LiteralPath $siteFile | ConvertFrom-Json
$legacy = $site.legacyRoot
$journal = Join-Path $state 'cutover.json'
$publicTask = 'ATA Visitor Gateway'
$legacyTask = 'ATA Host'
$resetTask = 'ATA Demo Reset'
$py = Join-Path $legacy 'app\python\python.exe'
$newNode = Join-Path $root 'AiTradingAutomation-Windows-v2.4.0\node\node.exe'

function ListenerOwner([int]$Port) {
    $rows = @(Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $Port -ErrorAction SilentlyContinue)
    if ($rows.Count -ne 1) { return $null }
    Get-CimInstance Win32_Process -Filter ("ProcessId=" + $rows[0].OwningProcess)
}
function IsScript($Process,[string]$Name) {
    $scriptPath = [regex]::Escape((Join-Path $legacy $Name))
    $Process -and $Process.ExecutablePath -ieq $py -and $Process.CommandLine -match ('(?i)(?:^|[\s"])' + $scriptPath + '(?=$|[\s"])')
}
function HostParent($Process) {
    for ($level=0; $Process -and $level -lt 8; $level++) {
        if (IsScript $Process 'host.py') { return $Process }
        $Process = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $Process.ParentProcessId)
    }
    throw 'Listener is not owned by the verified legacy host'
}
function StopVerified($Process,[string]$Name) {
    $current = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $Process.ProcessId)
    if ($current -and $current.CreationDate -eq $Process.CreationDate -and (IsScript $current $Name)) {
        Stop-Process -Id $current.ProcessId -Force
    }
}
function RestoreLegacy {
    $saved = Get-Content -Raw -LiteralPath $journal | ConvertFrom-Json
    Disable-ScheduledTask -TaskName $publicTask | Out-Null
    Stop-ScheduledTask -TaskName $publicTask
    $gatewayStillUp = $true
    for ($n=0; $n -lt 30 -and $gatewayStillUp; $n++) {
        $gatewayStillUp = @((ListenerOwner 4566),(ListenerOwner 4567)) | Where-Object { $_ -and $_.ExecutablePath -ieq $newNode }
        if ($gatewayStillUp) { Start-Sleep -Seconds 1 }
    }
    if ($gatewayStillUp) { throw 'Visitor gateway ports are still in use' }
    & $newNode (Join-Path $root 'visitors\serve.mjs') drain
    $cleanupFailed = $LASTEXITCODE -ne 0
    Enable-ScheduledTask -TaskName $legacyTask | Out-Null
    if (-not (ListenerOwner 4566) -or -not (ListenerOwner 4567) -or -not (ListenerOwner 8790)) {
        Start-ScheduledTask -TaskName $legacyTask
    }
    for ($n=0; $n -lt 135; $n++) {
        if ((IsScript (ListenerOwner 4566) 'enter.py') -and (ListenerOwner 4567) -and (ListenerOwner 8790)) {
            $web = HostParent (ListenerOwner 4567)
            $engine = HostParent (ListenerOwner 8790)
            if ($web.ProcessId -eq $engine.ProcessId) {
                if ($saved.resetEnabled) { Enable-ScheduledTask -TaskName $resetTask | Out-Null }
                if (-not $saved.hostEnabled) { Disable-ScheduledTask -TaskName $legacyTask | Out-Null }
                if ($cleanupFailed) { Write-Warning 'The legacy host is restored. Check the retained visitor cleanup records.' }
                return
            }
        }
        Start-Sleep -Seconds 1
    }
    throw 'Legacy listener recovery requires operator attention'
}
if ($Action -eq 'Rollback') {
    RestoreLegacy
    Write-Output 'Legacy host and entry listeners restored.'
    return
}
$proof = Get-Content -Raw -LiteralPath (Join-Path $state 'canary-ok.json') | ConvertFrom-Json
if ($proof.configHash -ne (Get-FileHash -LiteralPath $siteFile).Hash -or
    [DateTime]::Parse($proof.at).ToUniversalTime() -lt [DateTime]::UtcNow.AddDays(-1)) { throw 'Run the current canary before activation' }
$hostTask = Get-ScheduledTask -TaskName $legacyTask -TaskPath '\'
$reset = Get-ScheduledTask -TaskName $resetTask -TaskPath '\'
if ($reset.State -eq 'Running') { throw 'Wait for the current legacy cleanup to finish' }
$entry = ListenerOwner 4566
if (-not (IsScript $entry 'enter.py')) { throw 'Unexpected entry listener' }
$old = HostParent (ListenerOwner 4567)
if ((HostParent (ListenerOwner 8790)).ProcessId -ne $old.ProcessId) { throw 'Unexpected engine owner' }
$originalSid = (Invoke-CimMethod -InputObject $old -MethodName GetOwnerSid).Sid
$taskUser = $hostTask.Principal.UserId
if ($taskUser -match '^S-1-') { $taskSid = $taskUser } else {
    $taskSid = ([Security.Principal.NTAccount]::new($taskUser).Translate([Security.Principal.SecurityIdentifier])).Value
}
if ($taskSid -ne $originalSid) { throw 'Scheduled legacy rollback identity differs from the running data owner' }
if ($hostTask.Actions.Count -ne 1 -or ($hostTask.Actions[0].Execute + ' ' + $hostTask.Actions[0].Arguments) -notlike ('*' + (Join-Path $legacy 'run-host.cmd') + '*')) {
    throw 'Verify the legacy rollback task action before activation'
}
$snapshot = Join-Path $state ('legacy-' + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $snapshot | Out-Null
foreach ($name in @($legacyTask,$resetTask)) {
    [IO.File]::WriteAllText((Join-Path $snapshot ($name + '.xml')), (Export-ScheduledTask -TaskName $name))
}
foreach ($file in @('host.py','public-origin.yml','run-host.cmd','enter.py','demo-reset.ps1')) {
    Copy-Item -LiteralPath (Join-Path $legacy $file) -Destination $snapshot
}
$saved = @{resetEnabled=($reset.State -ne 'Disabled'); hostEnabled=($hostTask.State -ne 'Disabled'); backup=$snapshot}
[IO.File]::WriteAllText($journal, ($saved | ConvertTo-Json -Compress))
try {
    Disable-ScheduledTask -TaskName $resetTask | Out-Null
    Disable-ScheduledTask -TaskName $legacyTask | Out-Null
    StopVerified $old 'host.py'
    StopVerified $entry 'enter.py'
    for ($n=0; $n -lt 30; $n++) {
        if (-not (ListenerOwner 4566) -and -not (ListenerOwner 4567) -and -not (ListenerOwner 8790)) { break }
        Start-Sleep -Seconds 1
    }
    if ((ListenerOwner 4566) -or (ListenerOwner 4567) -or (ListenerOwner 8790)) { throw 'Legacy listeners still active' }
    & (Join-Path $env:SystemRoot 'System32\robocopy.exe') (Join-Path $legacy 'data') (Join-Path $snapshot 'data') /E /XJ /R:0 /W:0 /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw 'Legacy data backup failed' }
    Enable-ScheduledTask -TaskName $publicTask | Out-Null
    Start-ScheduledTask -TaskName $publicTask
    for ($n=0; $n -lt 45; $n++) {
        if ((ListenerOwner 4566).ExecutablePath -ieq $newNode -and (ListenerOwner 4567).ExecutablePath -ieq $newNode) { break }
        Start-Sleep -Seconds 1
    }
    foreach ($port in @(4566,4567)) {
        if ((ListenerOwner $port).ExecutablePath -ine $newNode) { throw 'Visitor listener did not start' }
        $req = [Net.HttpWebRequest]::Create("http://127.0.0.1:$port/")
        $req.Host = $site.publicHost
        $req.Timeout = 5000
        $req.Proxy = $null
        $res = $req.GetResponse()
        try {
            if ([int]$res.StatusCode -ne 200 -or $res.Headers['Cache-Control'] -notlike '*no-store*') { throw 'Unexpected visitor landing page' }
        } finally { $res.Dispose() }
    }
} catch {
    $problem = $_
    RestoreLegacy
    throw $problem
}
Write-Output 'Both tunnel origins serve the visitor gateway. Original data and rollback copy are available.'
