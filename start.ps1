#requires -Version 3.0
<#
    Mobile Laptop Access - PowerShell launcher (preferred over start.bat)

    Installs the Python dependencies (server/requirements.txt), detects this
    machine's LAN IPv4 address, prints the exact URL to open on your phone,
    and starts server/server.py forwarding whichever flags you passed.

    IMPORTANT: this must run under native Windows PowerShell using native
    Windows Python (python.exe / py.exe). Do NOT run this from a WSL bash
    shell - mss/pynput need to talk to the real Windows desktop, which is
    not possible from inside WSL.

    USAGE EXAMPLES
    --------------
        .\start.ps1 -Pin 1234
        .\start.ps1 -Pin 1234 -Quality 60 -Fps 20 -Width 1024
        .\start.ps1 -Pin 1234 -Monitor 2 -Chrome chrome -Terminal wt -Claude claude
        .\start.ps1 -Help

    Every parameter below maps 1:1 to a server/server.py flag; only the ones
    you pass are forwarded, so server.py's own defaults apply otherwise.
#>

[CmdletBinding()]
param(
    # Forwarded as: --pin <value>   (strongly recommended - see README Security)
    [string]$Pin,

    # Forwarded as: --host <value>   (named BindHost here to avoid colliding
    # with PowerShell's automatic $Host variable)
    [string]$BindHost,

    # Forwarded as: --port <value>
    [int]$Port,

    # Forwarded as: --quality <value>   (1-95)
    [int]$Quality,

    # Forwarded as: --fps <value>   (1-30)
    [int]$Fps,

    # Forwarded as: --width <value>   (stream width in px)
    [int]$Width,

    # Forwarded as: --monitor <value>   (1 = primary, per mss numbering)
    [int]$Monitor,

    # Forwarded as: --chrome <value>   (app name the Chrome preset types)
    [string]$Chrome,

    # Forwarded as: --terminal <value>   (app name the Terminal preset types)
    [string]$Terminal,

    # Forwarded as: --claude <value>   (command the Claude preset types)
    [string]$Claude,
    
    # Forwarded as: --clipboard-read (switch, B7 feature requiring PIN)
    [switch]$ClipboardRead,

    # Print usage and exit
    [switch]$Help
)

$ErrorActionPreference = 'Stop'

if ($Help) {
    Get-Help $PSCommandPath -Full
    exit 0
}

# ---------------------------------------------------------------------------
# 0. Always operate relative to this script's own directory, regardless of
#    where the user's shell happened to be cd'd to.
# ---------------------------------------------------------------------------
Set-Location -Path $PSScriptRoot

# ---------------------------------------------------------------------------
# 1. Locate native Windows Python. Prefer the "py" launcher with -3, which is
#    exactly what the python.org installer registers, and unambiguously picks
#    a real Windows Python 3 (never a WSL python).
# ---------------------------------------------------------------------------
function Find-Python {
    if (Get-Command 'py' -ErrorAction SilentlyContinue) {
        try {
            & py -3 --version *> $null
            if ($LASTEXITCODE -eq 0) {
                return [pscustomobject]@{ Exe = 'py'; Prefix = @('-3') }
            }
        } catch { }
    }

    if (Get-Command 'python' -ErrorAction SilentlyContinue) {
        try {
            $verOutput = & python --version 2>&1
            if ($LASTEXITCODE -eq 0 -and "$verOutput" -match 'Python 3') {
                return [pscustomobject]@{ Exe = 'python'; Prefix = @() }
            }
        } catch { }
    }

    return $null
}

$pythonInfo = Find-Python
if (-not $pythonInfo) {
    Write-Host ''
    Write-Host 'ERROR: Could not find a native Windows Python 3 install.' -ForegroundColor Red
    Write-Host 'Install it from https://www.python.org/downloads/ and check' -ForegroundColor Red
    Write-Host '"Add python.exe to PATH" during setup, then open a NEW' -ForegroundColor Red
    Write-Host 'PowerShell window and re-run this script.' -ForegroundColor Red
    Write-Host ''
    Write-Host '(If you are inside a WSL/Linux shell, this will never work -' -ForegroundColor Red
    Write-Host ' open plain Windows PowerShell instead.)' -ForegroundColor Red
    Write-Host ''
    exit 1
}

Write-Host "Using Python: $($pythonInfo.Exe) $($pythonInfo.Prefix -join ' ')" -ForegroundColor Cyan

# ---------------------------------------------------------------------------
# 2. Install / update dependencies.
# ---------------------------------------------------------------------------
$requirementsPath = Join-Path $PSScriptRoot 'server\requirements.txt'
if (-not (Test-Path $requirementsPath)) {
    Write-Host "ERROR: $requirementsPath not found." -ForegroundColor Red
    exit 1
}

Write-Host ''
Write-Host "Installing dependencies from server\requirements.txt ..." -ForegroundColor Cyan
& $pythonInfo.Exe @($pythonInfo.Prefix) -m pip install --user -r $requirementsPath
if ($LASTEXITCODE -ne 0) {
    Write-Host ''
    Write-Host 'ERROR: pip install failed - see output above.' -ForegroundColor Red
    exit 1
}

# ---------------------------------------------------------------------------
# 3. Detect the LAN IPv4 address(es) and print the exact phone URL.
#
#    A VPN client (Pritunl, OpenVPN, etc.) commonly grabs the default route,
#    which makes the old "connect a UDP socket and see which local address it
#    picks" trick report the VPN's IP instead of the real LAN IP the phone can
#    actually reach. To avoid that, we first ask only PHYSICAL, Up adapters
#    (which excludes VPN/TAP/Hyper-V/vEthernet/WSL/virtual adapters) for their
#    IPv4 addresses. Since a VPN makes "the one true IP" genuinely ambiguous,
#    we print every good candidate instead of guessing a single one.
# ---------------------------------------------------------------------------
function Get-LanIPv4Candidates {
    try {
        $ups = Get-NetAdapter -Physical -ErrorAction Stop | Where-Object { $_.Status -eq 'Up' }
        $cands = @()
        foreach ($a in $ups) {
            $ips = Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $a.ifIndex -ErrorAction SilentlyContinue |
                   Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1' }
            foreach ($ip in $ips) {
                $cands += [pscustomobject]@{
                    IP     = $ip.IPAddress
                    Alias  = $a.Name
                    IsWifi = ($a.ifType -eq 71 -or $a.Name -match 'Wi-?Fi|Wireless')
                }
            }
        }
        # Wi-Fi first, then the rest
        return @($cands | Sort-Object -Property @{Expression={ if ($_.IsWifi) {0} else {1} }})
    } catch { return @() }
}

# Old UDP-socket default-route trick, kept as a fallback for the rare case
# where Get-NetAdapter/Get-NetIPAddress can't enumerate physical adapters
# (e.g. locked-down or very old systems). On a machine with an active VPN
# this can return the VPN's IP, which is exactly the bug being fixed above,
# so it is only used when the physical-adapter method finds nothing.
function Get-PrimaryIPv4Fallback {
    try {
        $u = New-Object System.Net.Sockets.UdpClient
        $u.Connect('8.8.8.8', 80)
        $ip = $u.Client.LocalEndPoint.Address.IPAddressToString
        $u.Close()
        if ($ip -and $ip -ne '0.0.0.0') { return $ip }
    } catch { }
    # Further fallback: Get-NetIPAddress, excluding virtual/loopback adapters
    try {
        $c = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Where-Object {
            $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and
            $_.InterfaceAlias -notmatch 'vEthernet|Virtual|Hyper-V|VMware|VirtualBox|Loopback|Bluetooth|WSL|VPN'
        }
        $pref = $c | Sort-Object -Property @{Expression={ switch -Wildcard ($_.InterfaceAlias) { '*Wi-Fi*'{0} '*Wireless*'{0} '*Ethernet*'{1} default{2} } }}
        $f = $pref | Select-Object -First 1
        if ($f) { return $f.IPAddress }
    } catch { }
    return $null
}

$lanCandidates = Get-LanIPv4Candidates
$displayPort = if ($PSBoundParameters.ContainsKey('Port')) { $Port } else { 8765 }

# ---------------------------------------------------------------------------
# 3b. Stable name (Windows hostname) and Tailscale (remote-access) address.
#     These supplement the LAN-IP block below: the hostname survives a DHCP
#     lease change on reboot, and a Tailscale address works even when the
#     phone is off the home Wi-Fi entirely. Both are best-effort - if the
#     data isn't there (no Tailscale installed, no $env:COMPUTERNAME), the
#     script prints a graceful fallback line instead of failing.
# ---------------------------------------------------------------------------
function Get-TailscaleIPv4 {
    try {
        $all = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop
        # Prefer an adapter explicitly named "Tailscale" ...
        $ts = $all | Where-Object { $_.InterfaceAlias -match 'Tailscale' } | Select-Object -First 1
        if ($ts) { return $ts.IPAddress }
        # ... otherwise fall back to Tailscale's CGNAT range, 100.64.0.0/10
        # (100.64.x.x - 100.127.x.x), in case the adapter isn't named as expected.
        $cgnat = $all | Where-Object {
            $_.IPAddress -match '^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.'
        } | Select-Object -First 1
        if ($cgnat) { return $cgnat.IPAddress }
    } catch { }
    return $null
}

Write-Host ''
Write-Host '============================================================' -ForegroundColor Green
if ($lanCandidates.Count -gt 0) {
    $primary = $lanCandidates[0]
    Write-Host "  Open this on your phone (same Wi-Fi):" -ForegroundColor Green
    Write-Host "    http://$($primary.IP):${displayPort}" -ForegroundColor Green

    if ($lanCandidates.Count -gt 1) {
        Write-Host ''
        Write-Host '  Other addresses to try (if the first does not load):' -ForegroundColor Green
        foreach ($c in $lanCandidates | Select-Object -Skip 1) {
            Write-Host "    http://$($c.IP):${displayPort}  ($($c.Alias))" -ForegroundColor Green
        }
        Write-Host ''
        Write-Host '  If none connect, a VPN (e.g. Pritunl/OpenVPN) may be capturing your' -ForegroundColor Yellow
        Write-Host '  network - disconnect it and restart, or use your Wi-Fi address above.' -ForegroundColor Yellow
    }
} else {
    $ip = Get-PrimaryIPv4Fallback
    if ($ip) {
        Write-Host "  Open this on your phone (same Wi-Fi):" -ForegroundColor Green
        Write-Host "    http://${ip}:${displayPort}" -ForegroundColor Green
        Write-Host ''
        Write-Host '  If that does not connect, a VPN (e.g. Pritunl/OpenVPN) may be' -ForegroundColor Yellow
        Write-Host '  capturing your network - disconnect it and restart.' -ForegroundColor Yellow
    } else {
        Write-Host '  Could not auto-detect your IPv4 address. Run "ipconfig"' -ForegroundColor Yellow
        Write-Host "  and look for IPv4 Address under Wi-Fi/Ethernet, then open:" -ForegroundColor Yellow
        Write-Host "    http://<that-ip>:${displayPort}" -ForegroundColor Yellow
    }
}

if ($env:COMPUTERNAME) {
    Write-Host ''
    Write-Host "  Stable name (try if the IP changes):  http://$($env:COMPUTERNAME):${displayPort}" -ForegroundColor Green
}

$tailscaleIp = Get-TailscaleIPv4
if ($tailscaleIp) {
    Write-Host "  Remote access (works anywhere, via Tailscale):  http://${tailscaleIp}:${displayPort}" -ForegroundColor Green
} else {
    Write-Host ''
    Write-Host '  Remote access: install Tailscale on this PC + your phone to get a' -ForegroundColor Yellow
    Write-Host '  permanent address that works outside your Wi-Fi (see README).' -ForegroundColor Yellow
}

Write-Host '  Then "Add to Home Screen" for a full-screen app icon.' -ForegroundColor Green
Write-Host '============================================================' -ForegroundColor Green
Write-Host ''

# ---------------------------------------------------------------------------
# 4. Build the argument list for server.py from whichever params were passed.
# ---------------------------------------------------------------------------
$serverArgs = New-Object System.Collections.Generic.List[string]

if ($PSBoundParameters.ContainsKey('BindHost')) { $serverArgs.Add('--host');     $serverArgs.Add($BindHost) }
if ($PSBoundParameters.ContainsKey('Port'))     { $serverArgs.Add('--port');     $serverArgs.Add("$Port") }
if ($PSBoundParameters.ContainsKey('Pin'))      { $serverArgs.Add('--pin');      $serverArgs.Add($Pin) }
if ($PSBoundParameters.ContainsKey('Quality'))  { $serverArgs.Add('--quality');  $serverArgs.Add("$Quality") }
if ($PSBoundParameters.ContainsKey('Fps'))      { $serverArgs.Add('--fps');      $serverArgs.Add("$Fps") }
if ($PSBoundParameters.ContainsKey('Width'))    { $serverArgs.Add('--width');    $serverArgs.Add("$Width") }
if ($PSBoundParameters.ContainsKey('Monitor'))  { $serverArgs.Add('--monitor'); $serverArgs.Add("$Monitor") }
if ($PSBoundParameters.ContainsKey('Chrome'))    { $serverArgs.Add('--chrome');   $serverArgs.Add($Chrome) }
if ($PSBoundParameters.ContainsKey('Terminal'))  { $serverArgs.Add('--terminal'); $serverArgs.Add($Terminal) }
if ($PSBoundParameters.ContainsKey('Claude'))    { $serverArgs.Add('--claude');   $serverArgs.Add($Claude) }
if ($ClipboardRead)                              { $serverArgs.Add('--clipboard-read') }

# ---------------------------------------------------------------------------
# 5. Loudly warn if no PIN was given - this is the single biggest security
#    footgun for this tool (see README "Security").
# ---------------------------------------------------------------------------
if (-not $PSBoundParameters.ContainsKey('Pin') -or [string]::IsNullOrWhiteSpace($Pin)) {
    Write-Host ''
    Write-Host '############################################################' -ForegroundColor Red
    Write-Host '#  WARNING: starting WITHOUT a PIN.                          ' -ForegroundColor Red
    Write-Host '#  Anyone who can reach this port on your network gets FULL  ' -ForegroundColor Red
    Write-Host '#  mouse/keyboard control of this laptop. No auth at all.    ' -ForegroundColor Red
    Write-Host '#                                                            ' -ForegroundColor Red
    Write-Host '#  Stop this (Ctrl+C) and restart with a PIN instead:        ' -ForegroundColor Red
    Write-Host '#      .\start.ps1 -Pin 1234                                 ' -ForegroundColor Red
    Write-Host '############################################################' -ForegroundColor Red
    Write-Host ''
}

# ---------------------------------------------------------------------------
# 6. Start the server.
# ---------------------------------------------------------------------------
$serverScript = Join-Path $PSScriptRoot 'server\server.py'
Write-Host 'Starting server... (Ctrl+C to stop)'
Write-Host ''

& $pythonInfo.Exe @($pythonInfo.Prefix) $serverScript @serverArgs
exit $LASTEXITCODE
