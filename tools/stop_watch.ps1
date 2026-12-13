# stop_watch.ps1 - stop only the background watcher, leave the web UI alive.
# Matched by command line so other python processes are left alone.
$ErrorActionPreference = 'SilentlyContinue'
$hits = Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -match 'run\.py"?\s+watch\s*$' }
if (-not $hits) { 'no watch running'; return }
foreach ($h in $hits) {
    Stop-Process -Id $h.ProcessId -Force
    "stopped watch pid=$($h.ProcessId)"
}
