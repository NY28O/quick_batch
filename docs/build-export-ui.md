# 构建 Windows 图形导出工具

在 Windows 上，使用装有 Tkinter、Pillow 和 PyInstaller 的 Python 3.10 或更新版本，在项目根目录运行：

```powershell
$build = Join-Path ([IO.Path]::GetTempPath()) ('batch-image-exe-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $build | Out-Null
python -B -m PyInstaller --noconfirm --onefile --windowed --noupx --name BatchImageExport --distpath (Join-Path $build 'dist') --workpath (Join-Path $build 'work') --specpath $build '.\skills\batch-image\scripts\export_ui.pyw'
if ($LASTEXITCODE -ne 0) { throw '打包失败' }
Copy-Item -LiteralPath (Join-Path $build 'dist\BatchImageExport.exe') -Destination '.\BatchImageExport.exe'
```

将 EXE 放在与 `runs\` 同级的位置。打包后双击启动，核对左侧批次列表和右侧缩略图，再跨批次勾选几张图片测试导出。
