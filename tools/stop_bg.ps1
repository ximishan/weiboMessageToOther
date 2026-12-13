# stop_bg.ps1 - stop the background web / watch processes.
# Matched by command line so other python processes are left alone.
# Covers both python.exe (older launches) and pythonw.exe (current launcher).
$ErrorActionPreference = 'SilentlyContinue'
$hits = Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -match 'run\.py"?\s+(web|watch)\s*$' }
if (-not $hits) { 'no web / watch running'; return }
foreach ($h in $hits) {
    $mode = if ($h.CommandLine -match 'watch\s*$') { 'watch' } else { 'web' }
    Stop-Process -Id $h.ProcessId -Force
    "stopped $mode pid=$($h.ProcessId)"
}
