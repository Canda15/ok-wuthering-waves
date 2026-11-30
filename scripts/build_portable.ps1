param([Parameter(Mandatory)][string]$Tag, [switch]$ReleaseHistory)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) { $python = (Get-Command python -CommandType Application).Source }
& "$PSScriptRoot/build_runtime.ps1"
& "$PSScriptRoot/build_launcher.ps1"
$flags = @()
if ($ReleaseHistory) { $flags += '--release-history' }
& $python -B "$PSScriptRoot/portable.py" --tag $Tag @flags
if ($LASTEXITCODE -ne 0) { throw '完整便携包或解压升级验证失败。' }
