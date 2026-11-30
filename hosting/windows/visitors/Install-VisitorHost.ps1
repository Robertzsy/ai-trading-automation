#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PortableZip,
    [Parameter(Mandatory)][string]$LegacyRoot,
    [ValidateRange(2,3)][int]$Capacity = 2,
    [ValidatePattern('^(?:[a-z0-9-]+\.)+[a-z]{2,63}$')][string]$PublicHost = 'aitradinglab.online',
    # Re-pin the deployed product shell deliberately after an intentional UI change.
    [switch]$AcceptLegacyUi,
    # Minimum free space on the install volume: portable tree plus the extracted copy.
    [ValidateRange(4096,65536)][int]$RequiredFreeMb = 8192
)
$ErrorActionPreference = 'Stop'
$install = Join-Path $env:ProgramFiles 'ATA-VisitorHost'
$appName = 'AiTradingAutomation-Windows-v2.4.0'
$appRoot = Join-Path $install $appName
$state = Join-Path $install 'state'
$legacy = (Resolve-Path -LiteralPath $LegacyRoot).ProviderPath
$archive = (Resolve-Path -LiteralPath $PortableZip).ProviderPath
$packageDigest = '08b1b5b1d874c365a307eb72b0c3797634ac36f5028fafc62787f9549deb496a'
$baselineBrand = 'ADF2CDC09C33879553DC806FF00E47C6C9BE24508FBE70CD5E6112BC5E4348FF'
if ((Get-FileHash -LiteralPath $archive).Hash -ine $packageDigest) { throw 'Unexpected portable release SHA-256' }
if ((Get-Item -LiteralPath $archive).Length -lt 300MB) { throw 'The portable release archive is incomplete' }
$volume = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($install))
if ($volume.AvailableFreeSpace -lt ($RequiredFreeMb * 1MB)) {
    throw ("The install volume needs at least {0} MB free; {1} MB is available" -f $RequiredFreeMb, [math]::Round($volume.AvailableFreeSpace / 1MB))
}
$brand = 'app\plugins\dsh-product-shell\lib\client.js'
$cloudBrand = Join-Path (Join-Path $legacy 'app') $brand
$cloudBrandHash = (Get-FileHash -LiteralPath $cloudBrand).Hash
if ($cloudBrandHash -ine $baselineBrand -and -not $AcceptLegacyUi) {
    throw ("The existing hosted UI differs from the verified baseline ($cloudBrandHash). Re-run with -AcceptLegacyUi after reviewing that change.")
}
foreach ($rel in @('run-host.cmd','data\config\config.yaml','data\.env','data\runtime\reports\index.json')) {
    if (-not (Test-Path -LiteralPath (Join-Path $legacy $rel) -PathType Leaf)) { throw "Missing existing hosted file: $rel" }
}
if ($legacy -ieq [IO.Path]::GetPathRoot($legacy) -or
    $install.StartsWith($legacy + '\',[StringComparison]::OrdinalIgnoreCase) -or
    (Get-Item -LiteralPath $legacy).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Expected the existing dedicated application directory'
}
if (-not [Environment]::Is64BitProcess) { throw 'Use 64-bit Windows PowerShell' }
if (@(Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object Enabled -ne True).Count) {
    throw 'The visitor egress policy requires enabled Windows Firewall profiles'
}
if (Test-Path -LiteralPath $install) { throw 'Visitor host already exists; use its existing tasks or inspect the previous staging attempt' }
$groupName = 'ATA-Demo-Visitors'
if (Get-LocalGroup -Name $groupName -ErrorAction SilentlyContinue) { throw 'Visitor group already exists' }
$ruleName = 'ATA-VisitorHost-BlockMetadata'
if (Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue) { throw 'Visitor firewall rule already exists' }
$taskNames = @('ATA Visitor Canary','ATA Visitor Gateway')
foreach ($name in $taskNames) {
    if (Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue) { throw 'Visitor task name already in use' }
}
New-Item -ItemType Directory -Path $install | Out-Null
New-Item -ItemType Directory -Path $state | Out-Null
$acl = Get-Acl -LiteralPath $state
$acl.SetAccessRuleProtection($true,$false)
foreach ($sid in @('S-1-5-18','S-1-5-32-544')) {
    $who = [Security.Principal.SecurityIdentifier]::new($sid)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($who,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
}
Set-Acl -LiteralPath $state -AclObject $acl
$src = Split-Path -Parent $PSScriptRoot
Copy-Item -LiteralPath (Join-Path $src 'host.py'),(Join-Path $src 'public-origin.yml') -Destination $install
$visitors = New-Item -ItemType Directory -Path (Join-Path $install 'visitors')
foreach ($file in @('serve.mjs','gateway.mjs','runner.mjs','guest.py','examples.py','lease.ps1','certificate.ps1','smoke.mjs','Test-VisitorHost.ps1','Switch-VisitorHost.ps1','README.zh.md')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $visitors.FullName
}
$tar = Join-Path $env:SystemRoot 'System32\tar.exe'
& $tar -xf $archive -C $install
if ($LASTEXITCODE -ne 0) { throw 'Portable release extraction failed' }
$python = Join-Path $appRoot 'python\python.exe'
$node = Join-Path $appRoot 'node\node.exe'
foreach ($file in @($python,$node,(Join-Path $appRoot $brand))) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw 'Incomplete portable release' }
}
Copy-Item -LiteralPath $cloudBrand -Destination (Join-Path $appRoot $brand) -Force
& $python -I -B (Join-Path $visitors.FullName 'examples.py') (Join-Path $legacy 'data\runtime\reports') (Join-Path $visitors.FullName 'examples')
if ($LASTEXITCODE -ne 0) { throw 'Unable to prepare published examples' }
$config = @{
    publicHost   = $PublicHost
    capacity     = $Capacity
    legacyRoot   = $legacy
    legacyUiSha256 = $cloudBrandHash
    # Relay policy. Lower requestsPerHour to cut the worst-case model spend.
    models       = @('deepseek-flash', 'deepseek-v4-flash', 'deepseek-v4-pro')
    budgets      = @{ maxOutputTokens = 16384; requestsPerVisit = 32; requestsPerHour = 64; inFlightPerVisit = 4 }
} | ConvertTo-Json -Compress -Depth 4
[IO.File]::WriteAllText((Join-Path $state 'site.json'), $config)
$group = New-LocalGroup -Name $groupName -Description 'Isolated AI Trading Automation guest identities'
$rule = New-NetFirewallRule -Name $ruleName -DisplayName 'ATA visitor cloud metadata isolation' -Profile Any -Direction Outbound -Action Block -RemoteAddress '100.100.100.200','169.254.169.254' -LocalUser ("D:(A;;CC;;;" + $group.SID.Value + ")")
if (-not (Get-NetFirewallRule -Name $rule.Name -PolicyStore ActiveStore -ErrorAction Stop)) { throw 'Visitor egress rule is inactive' }
$legacyAcl = Get-Acl -LiteralPath $legacy
[IO.File]::WriteAllText((Join-Path $state 'legacy-access-before.sddl'),$legacyAcl.GetSecurityDescriptorSddlForm('Access'))
$legacyAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($group.SID,'FullControl','ContainerInherit,ObjectInherit','None','Deny'))
Set-Acl -LiteralPath $legacy -AclObject $legacyAcl
$service = Join-Path $visitors.FullName 'serve.mjs'
$limits = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
foreach ($mode in @('canary','public')) {
    $action = New-ScheduledTaskAction -Execute $node -Argument ('"' + $service + '" ' + $mode) -WorkingDirectory $install
    $params = @{TaskName=$taskNames[[int]($mode -eq 'public')]; TaskPath='\'; Principal=$principal; Action=$action
                Settings=$limits; Description="ATA isolated visitor host ($mode)"}
    if ($mode -eq 'public') { $params.Trigger = New-ScheduledTaskTrigger -AtStartup }
    Register-ScheduledTask @params | Out-Null
    if ($mode -eq 'public') { Disable-ScheduledTask -TaskName $params.TaskName -TaskPath '\' | Out-Null }
}
Write-Output 'Provisioned. The canary uses loopback 4580. The public task is disabled.'
