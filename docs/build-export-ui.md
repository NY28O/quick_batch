# Windows 桌面工作台：独立使用与打包

## 独立使用

`BatchImageExport.exe` 是 Windows x64 单文件程序。把它复制到其他目录或另一台 Windows x64 电脑即可启动，无需克隆仓库、安装 Python 或 Qt，也无需安装 Codex 插件。打包入口 `export_ui.pyw` 启动完整工作台：批次准备、批量提交、图片恢复、导出和资源管理。

| 用途 | 运行时需要什么 |
| --- | --- |
| 选图、冻结候选 | 自己选择的原图库。冻结记录保存原图库路径、图片相对路径及校验值，原图仍留在原目录；后续提交和恢复需要能读取原图。 |
| 刷新模型、试跑、提交和续跑 | 可访问的兼容生图网关及其密钥。使用普通网关可以手填；使用 Codex++ 自动回填时，目标电脑的当前用户须已应用 Codex 网关模式、本机服务须在运行。工作台按需读取该用户的 `~/.codex-session-delete/gateway.json`，再连接本机网关。 |
| 恢复、导出和资源管理 | 已有的工作区及对应文件。本地恢复、导出和清理无需连接生图网关。旧命令行批次可从 EXE 同级的 `runs/` 自动发现，也可在「导出 → 旧批次」手动添加。`runs/` 是可选数据目录。 |

新批次、运行记录和用户预设默认保存在 `%LOCALAPPDATA%\Quick Batch`，也可用 `--workspace` 指定其他目录。更换 EXE 时继续使用原工作区即可保留历史数据；换电脑时，如需继续已有批次，请同时迁移工作区并确保记录中的原图库路径仍可访问。只复制 EXE 会得到一个可启动的工作台，不会带上历史数据。

## 包体范围与当前版本

| 已打包 | 由用户提供或单独分发 |
| --- | --- |
| 五个桌面页面、它们依赖的 `batch_image` 业务模块（例如提交调度、图片恢复、导出和资源登记），以及「温暖家居」等写在代码里的内置预设。 | 原图库、批次和回图、用户预设、导出结果、Codex++ 配置及密钥。 |
| Python 3.11 运行时和所需标准库、PySide6/Qt 及 Windows 平台插件、Shiboken、Pillow 等运行依赖。 | 独立命令行入口 `batch.py`、Codex 插件清单和 Skill 文档、示例、项目文档、测试和构建脚本。这些与桌面 EXE 分开使用或维护。 |

`v0.5.1` 起支持「刷新模型时自动回填本机 Codex++ 地址和密钥」，对应源码提交 `9a5b60e`。`v0.5.0` 的 EXE 仍需先手工填写。根目录 `BatchImageExport.exe` 和 `dist/BatchImageExport.exe` 可以来自不同次构建；仓库忽略这两份本地文件，拉取或推送源码后需自行构建替换，或下载对应 Release 的附件。

## 什么时候需要重新打包

| 改动 | 桌面 EXE 是否需要重打包 | 如何生效 |
| --- | --- | --- |
| `export_ui.pyw`、`workbench_*.py`、桌面实际引用的 `batch_image` 模块 | **需要** | 包括页面和按钮、模型刷新与筛选、提交调度、恢复算法、导出或清理规则。重打包并替换 EXE 后生效。 |
| 代码里的默认值或内置预设（如 `preset_defaults.py`），以及随包分发的图标或资源 | **需要** | 已有同名用户预设会覆盖新的内置预设；仅修改个人预设时可直接在界面保存。 |
| Windows 构建用的依赖版本（`requirements.txt`）、Python、PyInstaller、打包入口或参数 | **需要** | 按新设置构建并重新验证、分发。 |
| Codex++ 供应商、模型列表、端口、密钥，或普通网关地址及密钥 | **不需要** | 使用已支持相应配置的 EXE，更新本机配置或手工输入后点击「刷新模型」。若改动的是工作台对配置的读取方式，则归入桌面代码改动。 |
| 原图、个人预设、批次、回图、导出数据 | **不需要** | 在界面读取、保存或重新选择数据。已有批次按已冻结的设置执行；调整预设后要用于已有任务时，重新冻结候选。 |
| 只改 README、文档、示例、测试、Skill、插件元数据，或独立 CLI 的 `batch.py` | **不需要** | 各自按原方式更新。若同时改了桌面引用的共享模块，桌面 EXE 仍需重打包。 |

## GitHub 自动发布

1. 将要发布的代码和 `.codex-plugin/plugin.json` 中的新 `version` 提交并推送到 `main`。
2. 给该提交创建并推送同版本的、尚未使用的 `vX.Y.Z` 标签。例如，版本设为 `0.5.1` 时：

   ```powershell
   git tag -a v0.5.1 -m "发布 v0.5.1"
   git push origin v0.5.1
   ```

推送 `main` 只更新源码。推送满足版本检查的标签后，GitHub Actions 会运行回归测试、构建 `BatchImageExport.exe`，并离线确认五个页面能打开且程序能正常退出。通过后自动创建对应的 Release，附上 EXE 和 `SHA256SUMS.txt`。试打包可以在 Actions 手动运行「构建并发布 Windows 工具」；手动运行只生成构建产物，不创建 Release。

## 本地构建

在 Windows 上使用 PowerShell 7。推荐使用与 GitHub Actions 一致的 64 位 Python 3.11。在项目根目录创建独立构建环境、安装 PySide6、Pillow 和 PyInstaller，然后打包并验证：

```powershell
$ErrorActionPreference = 'Stop'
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
Get-FileHash -LiteralPath $exe -Algorithm SHA256
```

启动验证会在临时工作区用 Windows Qt 平台运行 EXE，不读取正式批次，不需要网关地址或密钥。依次检查「批次准备」「批量提交」「图片恢复」「导出」「资源管理」，并核对退出状态。业务操作请使用临时工作区、测试图片和模拟网关进行验证。

验证通过后，从 `$exe` 复制成品；本地升级时先关闭旧工作台，再替换日常使用的 EXE。保留原工作区和原图库。若需要核对 Release 的下载文件，使用 `Get-FileHash` 得到 SHA-256，与 `SHA256SUMS.txt` 比较。

## 附录：关键文件路径

下列路径相对于 `quick_batch` 仓库根目录。

| 路径 | 用途 |
| --- | --- |
| [`skills/batch-image/scripts/export_ui.pyw`](../skills/batch-image/scripts/export_ui.pyw)、[`skills/batch-image/scripts/workbench_app.py`](../skills/batch-image/scripts/workbench_app.py) | EXE 入口、五个页面和默认工作区。 |
| [`skills/batch-image/scripts/workbench_submit.py`](../skills/batch-image/scripts/workbench_submit.py)、[`skills/batch-image/scripts/batch_image/capabilities.py`](../skills/batch-image/scripts/batch_image/capabilities.py) | 模型刷新、本机网关配置与生图候选读取。 |
| [`skills/batch-image/scripts/workbench_export.py`](../skills/batch-image/scripts/workbench_export.py)、[`skills/batch-image/scripts/batch_image/workbench.py`](../skills/batch-image/scripts/batch_image/workbench.py) | 旧批次发现、候选和新批次数据。 |
| [`requirements.txt`](../requirements.txt)、[`.github/workflows/release.yml`](../.github/workflows/release.yml)、[`scripts/smoke-export-ui.ps1`](../scripts/smoke-export-ui.ps1) | 依赖、构建与发布、单文件启动验证。 |
