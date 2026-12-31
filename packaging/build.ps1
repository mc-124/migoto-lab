param(
    [switch]$SkipBlend,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (-not $SkipInstall) {
    py -3.13 -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "安装主程序构建依赖失败" }
}

py -3.13 -m PyInstaller --noconfirm --clean packaging\MigotoLab.spec --distpath dist\main --workpath build\main
if ($LASTEXITCODE -ne 0) { throw "主程序 PyInstaller 构建失败" }

if (-not $SkipBlend) {
    & (Join-Path $Root "blend_exporter\build.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Blend 导出器构建失败" }
    $BlendDist = Join-Path $Root "dist\blend\MigotoLabBlend"
    $MainDist = Join-Path $Root "dist\main\MigotoLab"
    if (Test-Path $BlendDist) {
        $Target = Join-Path $MainDist "MigotoLabBlend"
        if (Test-Path $Target) { Remove-Item -LiteralPath $Target -Recurse -Force }
        Copy-Item -LiteralPath $BlendDist -Destination $Target -Recurse
    } else {
        Write-Warning "没有找到 dist\blend\MigotoLabBlend。请先构建 blend_exporter；否则主程序的 --blend 将不可用。"
    }
}

Write-Host ""
Write-Host "主程序: $Root\dist\main\MigotoLab\MigotoLab.exe"
if (-not $SkipBlend) {
    Write-Host "Blend 导出器: $Root\dist\main\MigotoLab\MigotoLabBlend\MigotoLabBlend.exe"
}
Write-Host "整个 dist\main\MigotoLab 目录需要一起分发。"
