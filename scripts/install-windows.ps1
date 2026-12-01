$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'sdforge requires 64-bit Windows.'
}

$principal = New-Object Security.Principal.WindowsPrincipal(
    [Security.Principal.WindowsIdentity]::GetCurrent()
)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"'
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $arguments
    exit
}

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Test-PythonCommand {
    param([string]$Exe, [string[]]$PrefixArgs = @())
    $cmd = Get-Command $Exe -ErrorAction SilentlyContinue
    if (-not $cmd) {
        return $false
    }
    try {
        & $cmd.Source @PrefixArgs -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

if (Test-PythonCommand -Exe 'py' -PrefixArgs @('-3')) {
    & py -3 -m venv "$root\.venv"
    & "$root\.venv\Scripts\python.exe" -m pip install --upgrade .
} elseif (Test-PythonCommand -Exe 'python') {
    & python -m venv "$root\.venv"
    & "$root\.venv\Scripts\python.exe" -m pip install --upgrade .
} else {
    throw 'Python 3.10+ is required. Install it from python.org (or via: winget install Python.Python.3.12) and retry.'
}

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
$scripts = Join-Path $root '.venv\Scripts'
if (($userPath -split ';') -notcontains $scripts) {
    [Environment]::SetEnvironmentVariable(
        'Path',
        (($userPath, $scripts | Where-Object { $_ }) -join ';'),
        'User'
    )
}

if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
    Write-Host 'WSL is not installed. Expansion will be unavailable until WSL 2 is set up.'
} else {
    Write-Host 'Run this after installing dependencies:'
    Write-Host 'wsl -u root -- apt update'
    Write-Host 'wsl -u root -- apt install -y python3 util-linux parted fdisk e2fsprogs'
}

Write-Host 'Installed. Open PowerShell as Administrator and run: sdforge list'
Read-Host 'Press Enter to close'
