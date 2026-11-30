param(
    [Parameter(Mandatory)] [string] $ExePath
)

$ErrorActionPreference = 'Stop'
$exe = Get-Item -LiteralPath $ExePath
$name = [IO.Path]::GetFileNameWithoutExtension($exe.Name)

# PyInstaller 单文件的界面属于其子进程，父进程没有主窗口。
function Get-AppProcess {
    Get-Process -Name $name -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe.FullName }
}

if (Get-AppProcess) { throw "请先退出正在运行的 $($exe.Name)。" }
$childInfo = [Diagnostics.ProcessStartInfo]::new($exe.FullName)
$childInfo.WorkingDirectory = $exe.DirectoryName
$childInfo.UseShellExecute = $false
$launcher = [Diagnostics.Process]::Start($childInfo)
try {
    $deadline = [Diagnostics.Stopwatch]::StartNew()
    $window = $null
    while (!$window -and $deadline.Elapsed.TotalSeconds -lt 30 -and !$launcher.HasExited) {
        $window = Get-AppProcess | Where-Object {
            $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -eq 'Batch Image · 批次图库'
        } | Select-Object -First 1
        if (!$window) { Start-Sleep -Milliseconds 200 }
    }
    if (!$window) { throw "打包程序未显示批次图库窗口：$($exe.FullName)" }
    if (!$window.CloseMainWindow() -or !$launcher.WaitForExit(10000) -or $launcher.ExitCode -ne 0) {
        throw '打包程序未正常关闭。'
    }
    Write-Output '已验证批次图库窗口正常启动并退出。'
} finally {
    Get-AppProcess | Stop-Process -ErrorAction SilentlyContinue
    $launcher.Dispose()
}
