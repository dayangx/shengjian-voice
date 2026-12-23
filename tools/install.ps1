# Personal installation for the current Windows user. Run from the repository.
[CmdletBinding()]
param([switch]$Offline)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$app = Join-Path $env:LOCALAPPDATA 'DayangVoice'
$python = Join-Path $app 'venv\Scripts\python.exe'
$pythonw = Join-Path $app 'venv\Scripts\pythonw.exe'
$live = Join-Path $app 'current'
$env:PYTHONUTF8 = '1'
function Assert-VoiceStep([string]$Stage) {
    if ($LASTEXITCODE -ne 0) { throw "Failed: $Stage" }
}
if (!(Test-Path -LiteralPath $python)) {
    if ($Offline) { throw 'The dedicated Python runtime is missing.' }
    py -3.11 -m venv --without-pip (Join-Path $app 'venv')
    Assert-VoiceStep 'Python 3.11'
}
if (!$Offline) {
    uv pip install --system-certs --no-cache --python $python -r (Join-Path $root 'requirements.txt')
    Assert-VoiceStep 'dependencies'
}
& $python -I -B -c "import jwt, cryptography, jwt.algorithms;assert jwt.algorithms.has_crypto"
Assert-VoiceStep 'ChatGPT sign-in dependencies'
$check = @()
if ($Offline) { $check += '--check' }
foreach ($script in 'fetch_speech.py','fetch_writer.py') {
    & $python -B (Join-Path $PSScriptRoot $script) @check
    Assert-VoiceStep $script
}
$program = Join-Path $live 'voice_input'
New-Item -ItemType Directory -Path $program -Force | Out-Null
Get-ChildItem -LiteralPath (Join-Path $root 'src\voice_input') -File -Filter '*.py' |
    ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $program -Force }
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'launch.pyw') -Destination $live -Force
$icon = Join-Path $live 'voice.ico'
Push-Location -LiteralPath $live
try {
    & $python -I -B -c "import os,sys;sys.path.insert(0,os.getcwd());from voice_input.app import QApplication,logo;app=QApplication([]);assert logo(128).save('voice.ico')"
    Assert-VoiceStep 'application import and icon'
} finally {
    Pop-Location
}
$desktop = [Environment]::GetFolderPath('Desktop')
$name = [string][char]0x58F0 + [string][char]0x7B3A
$target = Join-Path $desktop ($name + '.lnk')
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($target)
if ((Test-Path -LiteralPath $target) -and $shortcut.TargetPath -ne $pythonw) {
    throw 'Unrelated shortcut with the same name exists.'
}
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '-I -B launch.pyw'
$shortcut.WorkingDirectory = $live
$shortcut.IconLocation = "$icon,0"
$shortcut.Description = "$name  |  Right Alt  |  F7  |  F8  |  v0.7.0"
$shortcut.Save()
Write-Output $target
