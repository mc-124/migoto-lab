param(
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $Here
Set-Location $Here

if (-not $SkipInstall) {
    py -3.13 -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "安装 blend 导出器构建依赖失败" }
}

py -3.13 -m PyInstaller --noconfirm --clean MigotoLabBlend.spec --distpath (Join-Path $Root "dist\blend") --workpath (Join-Path $Root "build\blend")
if ($LASTEXITCODE -ne 0) { throw "Blend 导出器 PyInstaller 构建失败" }

Write-Host "Blend 导出器: $(Join-Path $Root 'dist\blend\MigotoLabBlend\MigotoLabBlend.exe')"
