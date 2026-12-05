<#
via54Download — Windows 安装脚本

用法（在 PowerShell 中，产物所在目录执行）：
  powershell -ExecutionPolicy Bypass -File install.ps1
  powershell -ExecutionPolicy Bypass -File install.ps1 -Source .\dist\via54dl-2.3.0-windows-x86_64.exe
  powershell -ExecutionPolicy Bypass -File install.ps1 -AddToPath

说明：
  * 默认安装到 %LOCALAPPDATA%\Programs\via54dl\via54dl.exe（当前用户，无需管理员权限）；
  * -AddToPath 会把该目录追加到**当前用户**的 PATH（可选，仅提示时不会自动改）；
  * 若只有 zipapp 产物，本脚本会提示改用 python 运行方式。
#>
param(
  [string]$Source = "",
  [string]$Dest = "",
  [switch]$AddToPath
)

$ErrorActionPreference = "Stop"

if (-not $Dest) { $Dest = Join-Path $env:LOCALAPPDATA "Programs\via54dl" }

if (-not $Source) {
  $candidate = Get-ChildItem -Path "." -Filter "via54dl-*-windows-*.exe" -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if ($candidate) { $Source = $candidate.FullName }
}

if (-not $Source -or -not (Test-Path $Source)) {
  Write-Error "未找到 Windows 可执行产物，请先执行：python scripts\build_release.py --binary"
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$target = Join-Path $Dest "via54dl.exe"
Copy-Item -Path $Source -Destination $target -Force

Write-Host "已安装：$target"
& $target --version

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$inPath = ($userPath -split ";") -contains $Dest
if (-not $inPath) {
  if ($AddToPath) {
    [Environment]::SetEnvironmentVariable("Path", ($userPath.TrimEnd(";") + ";" + $Dest), "User")
    Write-Host "已把 $Dest 追加到当前用户 PATH（新开的终端生效）"
  } else {
    Write-Host ""
    Write-Host "提示：$Dest 不在 PATH 中。如需全局命令 via54dl，可重跑本脚本并加 -AddToPath"
  }
}
