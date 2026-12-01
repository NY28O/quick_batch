# 构建 Windows 桌面工作台

## GitHub 自动发布

1. 更新 `.codex-plugin/plugin.json` 的 `version`，提交并推送到 `main`。
2. 为该提交创建并推送同版本的标签，例如：

   ```powershell
   git tag -a v0.4.2 -m "发布 v0.4.2"
   git push origin v0.4.2
   ```

GitHub Actions 会运行回归测试、构建 `BatchImageExport.exe`，并离线确认工作台五个页面都能打开且程序能正常退出。通过后自动创建对应的 Release，附上 EXE 和 `SHA256SUMS.txt`。想先试打包时，在 Actions 手动运行「构建并发布 Windows 工具」即可；手动运行只生成构建产物。

## 本地构建

在 Windows 上使用 PowerShell 7。推荐使用与 GitHub Actions 一致的 64 位 Python 3.11。在项目根目录创建独立构建环境、安装 PySide6、Pillow 和 PyInstaller，然后打包并验证：

```powershell
$build = Join-Path ([IO.Path]::GetTempPath()) ('batch-image-exe-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $build | Out-Null
python -m venv (Join-Path $build 'venv')
if ($LASTEXITCODE -ne 0) { throw '创建构建环境失败' }
$buildPython = Join-Path $build 'venv\Scripts\python.exe'
& $buildPython -m pip install -r requirements.txt 'PyInstaller==6.22.3'
if ($LASTEXITCODE -ne 0) { throw '安装构建依赖失败' }
& $buildPython -B -m PyInstaller --noconfirm --onefile --windowed --noupx --name BatchImageExport --distpath (Join-Path $build 'dist') --workpath (Join-Path $build 'work') --specpath $build '.\skills\batch-image\scripts\export_ui.pyw'
if ($LASTEXITCODE -ne 0) { throw '打包失败' }
$exe = Join-Path $build 'dist\BatchImageExport.exe'
.\scripts\smoke-export-ui.ps1 -ExePath $exe
Copy-Item -LiteralPath $exe -Destination '.\BatchImageExport.exe'
```

启动验证会在临时工作区用 Windows Qt 平台运行 EXE，不读取正式批次，不需要网关地址或密钥。依次检查「批次准备」「批量提交」「图片恢复」「导出」「资源管理」，并核对退出状态。业务操作请使用临时工作区、测试图片和模拟网关进行验证。

双击验证通过的 EXE 即可启动，目标电脑无需安装 Python。新建批次默认保存在当前用户的应用数据目录；导出已有批次时，可将 EXE 放在旧 `runs\` 的同级目录，以便自动找到这些批次。
