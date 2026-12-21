# Start both Stremio addons hidden at login (Windows).
# Usage:  .\install-startup.ps1
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = (Get-Command python.exe -ErrorAction Stop).Source }
Write-Host "python: $py"

$startup = [Environment]::GetFolderPath('Startup')

$addons = @(
    @{ Name = 'zarfilm-addon'; Script = Join-Path $root 'zarfilm-addon\addon.py' },
    @{ Name = 'free-source-addon'; Script = Join-Path $root 'free-source-addon\addon.py' },
    @{ Name = 'web-source-addon'; Script = Join-Path $root 'web-source-addon\addon.py' }
)

foreach ($a in $addons) {
    $vbs = Join-Path $startup ("stremio-" + $a.Name + ".vbs")
    $content = @"
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "$(Split-Path -Parent $a.Script)"
sh.Run """$py"" ""$($a.Script)""", 0, False
"@
    Set-Content -Path $vbs -Value $content -Encoding ASCII
    Write-Host "installed: $vbs"
}

Write-Host "Done. Log out and back in (or run the .vbs files) to start the addons."
