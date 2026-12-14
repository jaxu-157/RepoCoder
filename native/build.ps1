$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'sandbox_launcher.cpp'
$destination = Join-Path $env:LOCALAPPDATA 'RepoCoder\bin\sandbox_launcher_v2.exe'
New-Item -ItemType Directory -Path (Split-Path $destination) -Force | Out-Null

& g++ -std=c++17 -municode $source -o $destination -luserenv -ladvapi32
if ($LASTEXITCODE -ne 0) {
    throw '编译 Windows 沙箱启动器失败'
}
Write-Output "沙箱启动器已安装：$destination"
