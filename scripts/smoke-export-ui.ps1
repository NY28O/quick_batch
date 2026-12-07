param(
    [Parameter(Mandatory)] [string] $ExePath,
    [string] $ExpectedVersion = (Get-Content -LiteralPath (Join-Path $PSScriptRoot '../.codex-plugin/plugin.json') -Raw | ConvertFrom-Json).version
)

$ErrorActionPreference = 'Stop'
$exe = Get-Item -LiteralPath $ExePath
$scratch = Join-Path ([IO.Path]::GetTempPath()) ('batch-image-smoke-' + [Guid]::NewGuid().ToString('N'))
$portableExe = Join-Path $scratch $exe.Name
$reportPath = Join-Path $scratch 'smoke.json'
$expected = 'prepare,submit,restore,resources,settings'
$launcher = $null

try {
    New-Item -ItemType Directory -Path $scratch | Out-Null
    Copy-Item -LiteralPath $exe.FullName -Destination $portableExe
    $childInfo = [Diagnostics.ProcessStartInfo]::new($portableExe)
    $childInfo.WorkingDirectory = $scratch
    $childInfo.UseShellExecute = $false
    $childInfo.ArgumentList.Add('--smoke-test')
    $childInfo.ArgumentList.Add('--workspace')
    $childInfo.ArgumentList.Add($scratch)
    $childInfo.ArgumentList.Add('--smoke-report')
    $childInfo.ArgumentList.Add($reportPath)
    foreach ($name in 'BATCH_IMAGE_BASE_URL', 'BATCH_IMAGE_API_KEY', 'PYTHONPATH', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH') {
        [void] $childInfo.Environment.Remove($name)
    }
    $childInfo.Environment['QT_QPA_PLATFORM'] = 'windows'
    $launcher = [Diagnostics.Process]::Start($childInfo)
    if (!$launcher.WaitForExit(60000)) { throw '打包程序未在 60 秒内完成验证。' }
    if ($launcher.ExitCode -ne 0) { throw "打包程序未正常退出：$($launcher.ExitCode)" }
    if (!(Test-Path -LiteralPath $reportPath -PathType Leaf)) {
        throw '打包程序未生成启动验证报告。'
    }
    $report = Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json
    if ($report.platform -cne 'windows' -or $report.pages -isnot [array] -or ($report.pages -join ',') -cne $expected) {
        throw '启动验证报告未确认 Windows Qt 平台和全部五个页面。'
    }
    if ($report.version -cne $ExpectedVersion) {
        throw "打包版本不一致：预期 $ExpectedVersion，实际 $($report.version)。"
    }
    Write-Output "已在 Windows Qt 平台离线验证 v$ExpectedVersion 的五个页面，程序正常退出。"
} finally {
    if ($launcher) {
        if (!$launcher.HasExited) {
            $launcher.Kill($true)
            [void] $launcher.WaitForExit(10000)
        }
        $launcher.Dispose()
    }
    Remove-Item -LiteralPath $portableExe, $reportPath -Force -ErrorAction SilentlyContinue
    if ([IO.Directory]::Exists($scratch)) {
        try { [IO.Directory]::Delete($scratch) }
        catch [IO.IOException] { Write-Warning "临时目录有残留，请检查：$scratch" }
    }
}
