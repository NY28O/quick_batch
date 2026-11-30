# 构建 Windows 图形导出工具

## GitHub 自动发布

1. 更新 `.codex-plugin/plugin.json` 的 `version`，提交并推送到 `main`。
2. 为该提交创建并推送同版本的标签，例如：

   ```powershell
   git tag -a v0.4.1 -m "发布 v0.4.1"
   git push origin v0.4.1
   ```

GitHub Actions 会运行回归测试，构建并启动验证 `BatchImageExport.exe`。通过后自动创建对应的 Release，附上 EXE 和 `SHA256SUMS.txt`。想先试打包时，在 Actions 手动运行「构建并发布 Windows 工具」即可；手动运行只生成构建产物。

## 本地构建

在 Windows 上，使用装有 Tkinter、Pillow 和 PyInstaller 的 Python 3.10 或更新版本，在项目根目录运行：

```powershell
$build = Join-Path ([IO.Path]::GetTempPath()) ('batch-image-exe-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $build | Out-Null
python -B -m PyInstaller --noconfirm --onefile --windowed --noupx --name BatchImageExport --distpath (Join-Path $build 'dist') --workpath (Join-Path $build 'work') --specpath $build '.\skills\batch-image\scripts\export_ui.pyw'
if ($LASTEXITCODE -ne 0) { throw '打包失败' }
Copy-Item -LiteralPath (Join-Path $build 'dist\BatchImageExport.exe') -Destination '.\BatchImageExport.exe'
```

将 EXE 放在与 `runs\` 同级的位置。打包后双击启动并核对：

1. 从左侧搜索并进入批次，在中间切换组号范围或翻页后勾选图片。
2. 跨批次勾选图片，在右侧按批次核对并移除一张，确认列表、图库勾选状态和导出张数同步。点「清空已选」，确认跨批次的勾选全部取消且原图保留。
3. 更改导出目录并执行导出，确认文件数量和保留的图片一致；勾选「生成缩略图总览」时，确认总览页可打开。
