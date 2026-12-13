# start_bg.ps1 - start web/watch detached, with zero console window.
# Why WMI: a process spawned from a terminal hangs on that shell's Job and is
# killed when the shell exits (symptom: ERR_CONNECTION_REFUSED). Win32_Process.Create
# makes WmiPrvSE.exe the parent, so the process lives outside any session Job.
# Why pythonw.exe: python.exe always allocates a console, so every (re)start left a
# black window on screen. pythonw.exe is the GUI build - it has no console at all.
# Idempotent: never starts a second copy (two watchers would crawl and transfer twice).
param(
    [ValidateSet('both', 'web', 'watch')]
    [string]$Target = 'both'
)

$ErrorActionPreference = 'Stop'
$proj = Split-Path -Parent $PSScriptRoot

function Resolve-PythonW {
    $cands = @(
        'C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe',
        'C:\Users\Administrator\AppData\Local\Programs\Python\Python313\pythonw.exe'
    )
    foreach ($c in $cands) { if (Test-Path $c) { return $c } }
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw 'pythonw.exe not found, edit Resolve-PythonW in this script'
}
$pyw = Resolve-PythonW

# Match either build: an older python.exe instance still counts as running,
# otherwise we would start a second watcher on top of it.
function Get-RunPy([string]$mode) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match ('run\.py"?\s+' + $mode + '\s*$') }
}

function Start-Detached([string]$mode) {
    $cmd = '"' + $pyw + '" "' + (Join-Path $proj 'run.py') + '" ' + $mode
    $r = ([wmiclass]'root\cimv2:Win32_Process').Create($cmd)
    if ($r.ReturnValue -ne 0) { throw "$mode start failed rc=$($r.ReturnValue)" }
    [pscustomobject]@{ mode = $mode; pid = $r.ProcessId; action = 'started' }
}

$out = @()
if ($Target -eq 'both' -or $Target -eq 'web') {
    $alive = Get-RunPy 'web'
    if ($alive) { $out += [pscustomobject]@{ mode = 'web'; pid = $alive.ProcessId; action = 'already-running' } }
    else { $out += Start-Detached 'web' }
}
if ($Target -eq 'both' -or $Target -eq 'watch') {
    $alive = Get-RunPy 'watch'
    if ($alive) { $out += [pscustomobject]@{ mode = 'watch'; pid = $alive.ProcessId; action = 'already-running' } }
    else { $out += Start-Detached 'watch' }
}
foreach ($o in $out) { "{0,-6} pid={1,-7} {2}" -f $o.mode, $o.pid, $o.action }
