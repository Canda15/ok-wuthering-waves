param()
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$cache = Join-Path $project 'build/pyappify'
$version = '1.2.8'
$pinned = 'e0c6087e6769e5b5569201552aac2489b413129b'

function Invoke-Checked([string]$program, [string[]]$arguments) {
    & $program @arguments
    if ($LASTEXITCODE -ne 0) { throw "$program 失败，退出码 $LASTEXITCODE。" }
}

if (-not (Test-Path -LiteralPath $cache)) {
    Invoke-Checked git @('-c', 'core.autocrlf=false', 'clone', '--depth=1', '--branch', "v$version",
        'https://github.com/ok-oldking/pyappify.git', $cache)
}
if ((git -C $cache rev-parse HEAD) -ne $pinned) { throw "启动器源码与官方 v$version 提交不符。" }
# 分别识别已应用的补丁，旧构建缓存增加新补丁后仍能继续构建。
foreach ($name in @("pyappify-v$version.patch", 'pyappify-no-shortcuts.patch')) {
    $patch = Join-Path $project "launcher/$name"
    git -C $cache apply --reverse --check --quiet $patch 2>$null
    if ($LASTEXITCODE -ne 0) { Invoke-Checked git @('-C', $cache, 'apply', $patch) }
}

$utf8 = [Text.UTF8Encoding]::new($false)
Copy-Item -LiteralPath (Join-Path $project 'pyappify.yml') -Destination "$cache/src-tauri/assets/pyappify.yml" -Force
foreach ($icon in @('icon.ico', 'icon.png')) {
    Copy-Item -LiteralPath "$project/icons/$icon" -Destination "$cache/src-tauri/icons/$icon" -Force
}
$conf = Get-Content -LiteralPath "$cache/src-tauri/tauri.conf.json" -Raw | ConvertFrom-Json
# 应用内更新以启动器传入的版本判断 API 能力，必须与固定源码版本一致。
$conf.version = $version
$conf.productName = 'NoNo'
$conf.mainBinaryName = 'NoNo'
$conf.identifier = 'com.canda15.nono'
$conf.app.windows[0].title = 'NoNo'
[IO.File]::WriteAllText("$cache/src-tauri/tauri.conf.json", ($conf | ConvertTo-Json -Depth 12), $utf8)
$cargo = [IO.File]::ReadAllText("$cache/src-tauri/Cargo.toml").Replace('name = "pyappify"', 'name = "NoNo"')
[IO.File]::WriteAllText("$cache/src-tauri/Cargo.toml", $cargo, $utf8)
$buildRs = [IO.File]::ReadAllText("$cache/src-tauri/build.rs").Replace('const UAC: bool = false;', 'const UAC: bool = true;')
[IO.File]::WriteAllText("$cache/src-tauri/build.rs", $buildRs, $utf8)

Push-Location -LiteralPath $cache
try {
    Invoke-Checked pnpm.cmd @('install', '--frozen-lockfile')
    Invoke-Checked pnpm.cmd @('tauri', 'build', '--no-bundle')
} finally { Pop-Location }
$output = Join-Path $project 'build/launcher-dist'
New-Item -ItemType Directory -Path $output -Force | Out-Null
Copy-Item -LiteralPath "$cache/src-tauri/target/release/NoNo.exe" -Destination "$output/NoNo.exe" -Force
Write-Host "已生成入口 $output/NoNo.exe"
