# Agent Pepa desktop launcher (made 2026-12-02)
# Open: starts Agent Pepa inside the separate Ubuntu-24.04 Linux space and opens her chat window.
# Close the window: Agent Pepa stops and the Linux space shuts down.

$ErrorActionPreference = 'Stop'
$Distro  = 'Ubuntu-24.04'
$Home2   = Split-Path -Parent $MyInvocation.MyCommand.Path
$WinProfile = Join-Path $Home2 'window-profile'
$Log     = Join-Path $Home2 'launcher.log'
$PageUrl = 'http://localhost:8790/'
$env:WSL_UTF8 = '1'

Add-Type -AssemblyName System.Windows.Forms, System.Drawing

function Write-Log($m) { Add-Content -Path $Log -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m) }

# Only one copy at a time
$created = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\AgentPepaDesktopLauncher', [ref]$created)
if (-not $created) {
    [System.Windows.Forms.MessageBox]::Show('Agent Pepa is already open.', 'Agent Pepa') | Out-Null
    exit
}

# Small "starting" window
$form = New-Object System.Windows.Forms.Form
$form.Text = 'Agent Pepa'
$form.Size = New-Object System.Drawing.Size(340, 120)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedDialog'
$form.ControlBox = $false
$form.TopMost = $true
$label = New-Object System.Windows.Forms.Label
$label.Text = 'Waking up Agent Pepa...'
$label.Font = New-Object System.Drawing.Font('Segoe UI', 11)
$label.AutoSize = $false
$label.Dock = 'Fill'
$label.TextAlign = 'MiddleCenter'
$form.Controls.Add($label)
$icon = Join-Path $Home2 'pepa.ico'
if (Test-Path $icon) { $form.Icon = New-Object System.Drawing.Icon($icon) }
$form.Show()
[System.Windows.Forms.Application]::DoEvents()

function Stop-Pepa {
    $label.Text = 'Agent Pepa is going to sleep...'
    [System.Windows.Forms.Application]::DoEvents()
    try { & wsl.exe -d $Distro --cd ~ -- bash -l pepa/bin/pepa-down.sh | Out-Null } catch {}
    & wsl.exe --terminate $Distro | Out-Null
    Write-Log 'stopped'
}

try {
    Write-Log 'starting'
    $out = & wsl.exe -d $Distro --cd ~ -- bash -l pepa/bin/pepa-up.sh 2>$null
    $url = ($out | Select-Object -Last 1)
    if (-not $url -or $url -notlike "$PageUrl*") { throw "Agent Pepa did not start ($url)" }
    Write-Log 'pepa ready'

    $browser = @(
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $browser) { throw 'Edge or Chrome is needed to show the Agent Pepa window.' }

    # Keep the Linux space awake while the window is open (WSL stops an idle distro ~15 s
    # after the last wsl.exe exits, which would take Pepa down with it)
    $keepAlive = Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $Distro, '--cd', '~', '--', 'sleep', 'infinity') -WindowStyle Hidden -PassThru
    Write-Log "keep-alive started (pid $($keepAlive.Id))"

    $form.Hide()
    # Own profile folder = its own browser process, so we know exactly when the window is closed
    $bArgs = @("--app=$url", "--user-data-dir=`"$WinProfile`"", '--no-first-run', '--no-default-browser-check', '--window-size=1100,850', '--autoplay-policy=no-user-gesture-required')
    Start-Process -FilePath $browser -ArgumentList $bArgs | Out-Null

    function Get-ProfileProcs {
        Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" |
            Where-Object { $_.CommandLine -like "*$WinProfile*" }
    }
    function Get-PepaWindows {
        $ids = @((Get-ProfileProcs).ProcessId)
        if ($ids.Count -eq 0) { return @() }
        @(Get-Process -Id $ids -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 })
    }
    # Wait up to 30 s for the window to appear
    $t = 0
    while ((Get-PepaWindows).Count -eq 0 -and $t -lt 60) { Start-Sleep -Milliseconds 500; $t++ }
    Write-Log 'window open'
    # Then wait until it has been gone for 2 checks in a row.
    # Every ~10 s also check Pepa answers; if she stopped, bring her back.
    $gone = 0; $tick = 0; $down = 0
    while ($gone -lt 2) {
        Start-Sleep -Seconds 1
        if ((Get-PepaWindows).Count -gt 0) { $gone = 0 } else { $gone++ }
        $tick++
        if ($gone -eq 0 -and $tick % 10 -eq 0) {
            try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 4 "$($PageUrl)api/status" | Out-Null; $down = 0 }
            catch { $down++ }
            if ($keepAlive.HasExited) {
                $keepAlive = Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d', $Distro, '--cd', '~', '--', 'sleep', 'infinity') -WindowStyle Hidden -PassThru
                Write-Log 'keep-alive restarted'
            }
            if ($down -ge 3) {
                Write-Log 'Pepa not answering - restarting her'
                & wsl.exe -d $Distro --cd ~ -- bash -l pepa/bin/pepa-up.sh | Out-Null
                $down = 0
            }
        }
    }
    if ($keepAlive -and -not $keepAlive.HasExited) { Stop-Process -Id $keepAlive.Id -Force -ErrorAction SilentlyContinue }
    # Browser leftovers of this window only (never the user's normal browser)
    Get-ProfileProcs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Log 'window closed'
    $form.Show()
}
catch {
    Write-Log "error: $($_.Exception.Message)"
    $form.Hide()
    [System.Windows.Forms.MessageBox]::Show("Agent Pepa could not start.`n`n$($_.Exception.Message)`n`nLog: $Log", 'Agent Pepa') | Out-Null
    $form.Show()
}
finally {
    Stop-Pepa
    $form.Close()
    $mutex.ReleaseMutex()
}
