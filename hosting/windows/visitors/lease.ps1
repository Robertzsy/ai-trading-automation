# Windows PowerShell 5.1 (64-bit), under the trusted host operator.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Start', 'Retire')][string]$Action,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{32}$')][string]$Visit,
    [Parameter(Mandatory)][string]$StateRoot
)
$ErrorActionPreference = 'Stop'
$VerbosePreference = 'SilentlyContinue'
$state = (Resolve-Path -LiteralPath $StateRoot).ProviderPath
$descriptor = Join-Path $state ($Visit + '.json')
$settings = Get-Content -Raw -LiteralPath $descriptor -Encoding UTF8 | ConvertFrom-Json
if ($settings.id -cne $Visit) { throw 'Visit record mismatch' }
$name = 'atv' + $Visit.Substring(0,16)
$task = "ATA-Visit-$Visit"
$label = "ATA disposable workspace $Visit"
$user = Get-LocalUser -Name $name -ErrorAction SilentlyContinue
if ($user -and $user.Description -cne $label) { throw 'Refusing to use an unrelated local account' }
$registered = Get-ScheduledTask -TaskName $task -TaskPath '\' -ErrorAction SilentlyContinue
if ($registered -and $registered.Description -cne $label) { throw 'Refusing to use an unrelated scheduled task' }

if ($Action -eq 'Start') {
    if ($user -or $registered) { throw 'Visit identity is already in use' }
    $group = Get-LocalGroup -Name 'ATA-Demo-Visitors'
    if ($group.Description -cne 'Isolated AI Trading Automation guest identities') { throw 'Visitor group is not provisioned' }
    $python = Join-Path $settings.appRoot 'python\python.exe'
    $script = Join-Path $PSScriptRoot 'guest.py'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Installed runtime is missing' }
    $bytes = New-Object byte[] 36
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $pw = [Convert]::ToBase64String($bytes) + 'aA1!'
    $user = New-LocalUser -Name $name -Password (ConvertTo-SecureString $pw -AsPlainText -Force) -Description $label -AccountExpires (Get-Date).AddHours(3) -UserMayNotChangePassword
    Add-LocalGroupMember -Group $group -Member $user
    $standard = Get-LocalGroup -SID 'S-1-5-32-545'
    if (-not (Get-LocalGroupMember -Group $standard | Where-Object { $_.SID -eq $user.SID })) {
        Add-LocalGroupMember -Group $standard -Member $user
    }
    # All code and task arguments are operator-owned. The guest can read only
    # its own launch descriptor; it cannot write files under the host state root.
    . (Join-Path $PSScriptRoot 'certificate.ps1')
    $prefix = Join-Path $state $Visit
    New-VisitCertificate $settings.publicHost $prefix
    foreach ($file in @($descriptor, "$prefix.pem", "$prefix.key")) {
        $acl = Get-Acl -LiteralPath $file
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($user.SID,'Read','Allow'))
        Set-Acl -LiteralPath $file -AclObject $acl
    }
    # Non-interactive: the public gateway runs as SYSTEM with no user session.
    # The guest host binds loopback only and never opens a window.
    $argsText = '-B -u "' + $script + '" "' + $descriptor + '"'
    $launch = New-ScheduledTaskAction -Execute $python -Argument $argsText -WorkingDirectory $settings.appRoot
    $limits = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 55) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $task -TaskPath '\' -User "$env:COMPUTERNAME\$name" -Password $pw -RunLevel Limited -Action $launch -Settings $limits -Description $label | Out-Null
    $pw = $null
    Start-ScheduledTask -TaskName $task -TaskPath '\'
    exit 0
}

if ($user) { Disable-LocalUser -SID $user.SID }
if ($registered) {
    Stop-ScheduledTask -TaskName $task -TaskPath '\'
    Unregister-ScheduledTask -TaskName $task -TaskPath '\' -Confirm:$false
}
if (-not $user) { exit 0 }

# The SID is unique to this lease. Never stop processes by basename or remove
# a home using a client-supplied path. A loaded profile keeps the slot busy.
$owner = "$env:COMPUTERNAME\$name"
for ($i=0; $i -lt 20; $i++) {
    $owned = @(Get-Process -IncludeUserName -ErrorAction SilentlyContinue | Where-Object UserName -eq $owner)
    foreach ($proc in $owned) { $proc | Stop-Process -Force -ErrorAction SilentlyContinue }
    $profile = Get-CimInstance Win32_UserProfile -Filter ("SID='" + $user.SID.Value + "'")
    if (-not $owned.Count -and (-not $profile -or -not $profile.Loaded)) { break }
    Start-Sleep -Milliseconds 500
}
if ($owned.Count -or ($profile -and $profile.Loaded)) { throw 'Visitor profile still in use' }
if ($profile) {
    $base = [Environment]::ExpandEnvironmentVariables((Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList').ProfilesDirectory)
    $expected = [IO.Path]::GetFullPath((Join-Path $base $name))
    $actual = [IO.Path]::GetFullPath($profile.LocalPath)
    if ($profile.Special -or $actual -ine $expected -or $profile.SID -ne $user.SID.Value) { throw 'Unexpected disposable profile path' }
    if (Test-Path -LiteralPath $actual) {
        if ((Get-Item -LiteralPath $actual -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unexpected profile reparse point' }
    }
    Remove-CimInstance -InputObject $profile
}
Remove-LocalUser -SID $user.SID
