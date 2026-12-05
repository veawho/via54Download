<#
via54Download - Windows 安装脚本

用法（在 PowerShell 中执行）：
  powershell -ExecutionPolicy Bypass -File install.ps1
  powershell -ExecutionPolicy Bypass -File install.ps1 -Source .\dist\via54dl-gui-2.4.2-windows-x86_64.exe
  powershell -ExecutionPolicy Bypass -File install.ps1 -NoShortcuts -AddToPath

说明：
  * 桌面程序（带窗口，无控制台）：安装为 %LOCALAPPDATA%\Programs\via54dl\via54Download.exe，
    并在开始菜单与桌面创建快捷方式（可用 -NoShortcuts 跳过）；
  * 命令行程序：同一目录下的 via54dl.exe，-AddToPath 会把它登记到当前用户 PATH；
  * 全部安装到当前用户目录，不需要管理员权限。
#>
param(
  [string]$Source = "",
  [string]$CliSource = "",
  [string]$Dest = "",
  [switch]$AddToPath,
  [switch]$NoShortcuts
)

$ErrorActionPreference = "Stop"

if (-not $Dest) { $Dest = Join-Path $env:LOCALAPPDATA "Programs\via54dl" }

function Find-Exe([string]$pattern) {
  Get-ChildItem -Path "." -Filter $pattern -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -notlike "via54dl-gui-*" } |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
}

if (-not $Source) {
  $candidate = Get-ChildItem -Path "." -Filter "via54dl-gui-*-windows-*.exe" -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if (-not $candidate) {
    $candidate = Find-Exe "via54dl-*-windows-*.exe"
  }
  if ($candidate) { $Source = $candidate.FullName }
}
if (-not $CliSource) {
  $cli = Find-Exe "via54dl-*-windows-*.exe"
  if ($cli) { $CliSource = $cli.FullName }
}

if (-not $Source -or -not (Test-Path $Source)) {
  Write-Error "未找到 Windows 可执行产物，请先执行：python scripts\build_release.py --binary"
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null

$guiTarget = Join-Path $Dest "via54Download.exe"
Copy-Item -Path $Source -Destination $guiTarget -Force
Write-Host "已安装桌面程序：$guiTarget"

if ($CliSource -and (Test-Path $CliSource) -and ((Resolve-Path $CliSource).Path -ne (Resolve-Path $Source).Path)) {
  $cliTarget = Join-Path $Dest "via54dl.exe"
  Copy-Item -Path $CliSource -Destination $cliTarget -Force
  Write-Host "已安装命令行程序：$cliTarget"
} else {
  $cliTarget = $null
}

if (-not $NoShortcuts) {
  $shell = New-Object -ComObject WScript.Shell
  $startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
  foreach ($dir in @($startMenu, [Environment]::GetFolderPath("Desktop"))) {
    if (-not (Test-Path $dir)) { continue }
    $lnkPath = Join-Path $dir "via54Download.lnk"
    $lnk = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath = $guiTarget
    $lnk.WorkingDirectory = $Dest
    $lnk.Description = "via54Download 桌面下载器"
    $lnk.Save()
    Write-Host "已创建快捷方式：$lnkPath"
  }
}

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

Write-Host ""
Write-Host "完成。双击桌面/开始菜单的 via54Download 即可打开下载器界面。"
