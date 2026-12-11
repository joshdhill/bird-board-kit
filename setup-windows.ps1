# Bird board setup for Windows. Run it with "Set up on Windows.bat".
# - checks Python
# - starts the board server now and at every login (a shortcut in Startup)
# - if github-publish.txt exists, refreshes the public copy every 15 minutes
# - opens the board and writes setup-result.txt
$ErrorActionPreference = 'Stop'
$kit = Split-Path -Parent $MyInvocation.MyCommand.Path
$result = Join-Path $kit 'setup-result.txt'
$out = New-Object System.Collections.ArrayList
function Say($t) { [void]$out.Add($t); Write-Host $t }
function Save { Set-Content -LiteralPath $result -Value $out -Encoding UTF8 }
try {
    # 1. Python
    $py = $null
    foreach ($c in 'py', 'python') {
        try { $v = & $c --version 2>&1; if ($LASTEXITCODE -eq 0 -and "$v" -match 'Python 3') { $py = $c; break } } catch { }
    }
    if (-not $py) { throw "Python 3 was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this again." }
    Say "Python found ($py)."

    # 2. Settings reminder
    $ini = Get-Content -LiteralPath (Join-Path $kit 'settings.ini') -Raw
    if ($ini -match '(?m)^\s*latitude\s*=\s*$') { Say "Tip: put your latitude and longitude in settings.ini to turn on the weather corner." }

    # 3. Start at login
    $vbs = Join-Path $kit 'run_server_hidden.vbs'
    $lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'Bird Board.lnk'
    $sc = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
    $sc.TargetPath = Join-Path $env:WINDIR 'System32\wscript.exe'
    $sc.Arguments = '//B "' + $vbs + '"'
    $sc.WorkingDirectory = $kit
    $sc.WindowStyle = 7
    $sc.Description = 'Bird board server'
    $sc.Save()
    Say "The board server will start every time you log in."

    # 4. Start it now (unless it already answers)
    $port = 8099
    if ($ini -match '(?m)^\s*port\s*=\s*(\d+)') { $port = [int]$Matches[1] }
    $url = "http://localhost:$port/"
    $up = $false
    try { $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3; $up = ($r.StatusCode -eq 200) } catch { }
    if (-not $up) {
        Start-Process -FilePath (Join-Path $env:WINDIR 'System32\wscript.exe') -ArgumentList ('//B "' + $vbs + '"') -WindowStyle Hidden
        for ($i = 0; $i -lt 25 -and -not $up; $i++) {
            Start-Sleep -Seconds 1
            try { $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3; $up = ($r.StatusCode -eq 200) } catch { }
        }
    }
    if (-not $up) { throw "The board server did not start. See server-log.txt in this folder." }
    Say "The board is running: $url"

    # 5. Optional public copy on GitHub
    if (Test-Path -LiteralPath (Join-Path $kit 'github-publish.txt')) {
        $bat = Join-Path $kit 'run_board.bat'
        $action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "' + $bat + '" auto') -WorkingDirectory $kit
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15)
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries -Hidden
        Register-ScheduledTask -TaskName 'Bird board public copy' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
        Say "The public copy on GitHub will refresh every 15 minutes."
    }

    Say ""
    $addr = Join-Path $kit 'board-address.txt'
    if (Test-Path -LiteralPath $addr) { Get-Content -LiteralPath $addr | ForEach-Object { Say $_ } }
    Say ""
    Say "If Windows asks whether to let Python use the network, choose 'Private networks' and click Allow."
    Say "DONE"
    Start-Process $url
} catch {
    Say ("FAILED: " + $_.Exception.Message)
}
Save
