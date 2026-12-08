# Windows 桌面工作台：独立使用与打包

## 独立使用

`BatchImageExport.exe` 是 Windows x64 单文件程序。把它复制到其他目录或另一台 Windows x64 电脑即可启动，无需克隆仓库、安装 Python 或 Qt，也无需安装 Codex 插件。打包入口 `export_ui.pyw` 启动完整工作台：批次准备、批量提交、图片恢复与另保存、资源管理、设置与更新。

| 用途 | 运行时需要什么 |
| --- | --- |
| 批次准备 | 逐张改图需要原图，共用参考图任务还需要一张组级参考图。冻结时保存路径及 SHA-256，不复制文件。发送前核验两份文件，任一文件缺失或内容变化都会阻止发送；两图合计不得超过 50 MiB。纯文生图不需要原图库。 |
| 刷新模型、确认发送、续跑和重跑 | 可访问的兼容生图网关及其密钥。在「连接设置」可手动填写。使用 Codex++ 自动回填时，当前用户须已应用网关模式，且本机服务正在运行。「预览发送」不发出生图请求。 |
| 检测、恢复、另保存和资源管理 | 已有的工作区及对应文件，无需连接网关。没有对齐原图的回图可直接另保存。旧命令行批次可从 EXE 同级的 `runs/` 自动发现，或在「图片恢复与另保存 → 历史批次 → 旧批次」手动添加。 |

新批次、运行记录和用户预设默认保存在 `%LOCALAPPDATA%\Quick Batch`，也可用 `--workspace` 指定其他目录。更换 EXE 时继续使用原工作区即可保留历史数据；换电脑时，如需继续已有批次，请同时迁移工作区并确保记录中的原图库路径仍可访问。只复制 EXE 会得到一个可启动的工作台，不会带上历史数据。

## 包体范围与当前版本

| 已打包 | 由用户提供或单独分发 |
| --- | --- |
| 五个桌面页面、它们依赖的 `batch_image` 业务模块、`.codex-plugin/plugin.json` 构建版本元数据，以及「温暖家居」等内置预设。 | 原图库、参考图、批次和回图、用户预设、另保存结果、Codex++ 配置及密钥。 |
| Python 3.11 运行时和所需标准库、PySide6/Qt 及 Windows 平台插件、Shiboken、Pillow 等运行依赖。 | 独立命令行入口 `batch.py`、Skill 文档、示例、项目文档、测试和构建脚本。这些与桌面 EXE 分开使用或维护。 |

根目录 `BatchImageExport.exe` 和 `dist/BatchImageExport.exe` 可以来自不同次构建，均不随 Git 更新。支持「设置与更新」的版本会显示 EXE 内置的构建版本。

## 手动更新

1. 在「设置与更新」点「获取更新」。从 `v0.8.3` 起，工作台直接读取 GitHub Release 的 `latest.json`，不需要 GitHub Token。检查失败时保留上次确认的版本和时间（如有），可继续点「打开 GitHub 发布页」。下载同一正式 Release 的 `BatchImageExport.exe` 和 `SHA256SUMS.txt`；旧版入口不可用时，直接从 `NY28O/quick_batch` 的 Releases 取得附件。
2. 执行 `Get-FileHash -LiteralPath .\BatchImageExport.exe -Algorithm SHA256`，核对所得哈希是否与该 Release 的 `SHA256SUMS.txt` 一致。不一致时勿使用。
3. 等待后台任务结束，先冻结需要保留的草稿，再关闭工作台。保留旧 EXE 作为备份，将核验后的新版放到原程序位置，继续使用原工作区。若启动失败，关闭新版后恢复旧 EXE。

## 什么时候需要重新打包

| 改动 | 桌面 EXE 是否需要重打包 | 如何生效 |
| --- | --- | --- |
| `export_ui.pyw`、`workbench_*.py`、桌面实际引用的 `batch_image` 模块 | **需要** | 包括页面和按钮、模型刷新与筛选、提交调度、恢复算法、导出或清理规则。重打包并替换 EXE 后生效。 |
| 代码里的默认值或内置预设（如 `preset_defaults.py`），以及随包分发的图标或资源 | **需要** | 已有同名用户预设会覆盖新的内置预设；仅修改个人预设时可直接在界面保存。 |
| Windows 构建用的依赖版本（`requirements.txt`）、Python、PyInstaller、打包入口或参数 | **需要** | 按新设置构建并重新验证、分发。 |
| Codex++ 供应商、模型列表、端口、密钥，或普通网关地址及密钥 | **不需要** | 使用已支持相应配置的 EXE，更新本机配置或手工输入后点击「刷新模型」。若改动的是工作台对配置的读取方式，则归入桌面代码改动。 |
| 原图、个人预设、批次、回图、导出数据 | **不需要** | 在界面读取、保存或重新选择数据。已有批次按已冻结的设置执行；调整预设后要用于已有任务时，重新冻结候选。 |
| `.codex-plugin/plugin.json` 的发布版本 | **需要** | 新版本从发布元数据嵌入，已打包 EXE 中的版本不会随源码修改。 |
| 只改 README、文档、示例、测试、Skill，或独立 CLI 的 `batch.py` | **不需要** | 各自按原方式更新。若同时改了桌面引用的共享模块，桌面 EXE 仍需重打包。 |

## 正式发布

1. Windows 试用确认后，将 `.codex-plugin/plugin.json` 的 `version` 设为发布版本，与要发布的代码一起提交并推送到 `main`。
2. 给同一提交创建并推送尚未使用的同版本标签。例如，要发布 `0.7.1` 时：

   ```powershell
   git tag -a v0.7.1 -m "发布 v0.7.1"
   git push origin v0.7.1
   ```

推送 `main` 只更新源码。推送满足版本检查的标签后，GitHub Actions 会运行回归测试、构建 EXE 并验证五个页面、构建版本和正常退出。构建验证通过后，流程用该 EXE 的 SHA-256 生成 `SHA256SUMS.txt` 和 `latest.json`，并把当前提交说明同时写入清单和 Release 正文。

正式发布后，检查 `BatchImageExport.exe`、`SHA256SUMS.txt` 和 `latest.json` 均可下载，核对下载文件的 SHA-256。发布作业依次执行，只有最高的完整版正式版本能更新 `releases/latest/download/latest.json` 的指向。若将来发布轻量版或预发行版，请勿把它设为 Latest。

## 构建 Windows 试用包

试用包可直接从当前源码构建。试用阶段不改插件版本、不打发布标签、不创建 Release。也可在 GitHub Actions 手动运行「构建并发布 Windows 工具」，从运行结果下载产物；手动运行不创建 Release。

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
$metadata = (Resolve-Path -LiteralPath '.codex-plugin/plugin.json').Path
& $buildPython -B -m PyInstaller --noconfirm --onefile --windowed --noupx --name BatchImageExport --add-data "${metadata}:." --distpath (Join-Path $build 'dist') --workpath (Join-Path $build 'work') --specpath $build '.\skills\batch-image\scripts\export_ui.pyw'
if ($LASTEXITCODE -ne 0) { throw '打包失败' }
$exe = Join-Path $build 'dist\BatchImageExport.exe'
.\scripts\smoke-export-ui.ps1 -ExePath $exe
Get-FileHash -LiteralPath $exe -Algorithm SHA256
```

启动验证使用临时工作区，不需要网关或密钥。它会检查五个页面能打开、内置版本与源码元数据一致，且程序能正常退出。业务试用可用 `--workspace` 指定单独目录，配合测试图片与模拟网关验证混合提交、待核查与恢复。单文件程序的日常操作见 [Windows 桌面工作台](../README.md#windows-桌面工作台)。

验证通过后，从 `$exe` 复制成品；本地升级时先关闭旧工作台，再替换日常使用的 EXE。保留原工作区和原图库。若需要核对 Release 的下载文件，使用 `Get-FileHash` 得到 SHA-256，与 `SHA256SUMS.txt` 比较。

## 附录：关键文件路径

下列路径相对于 `quick_batch` 仓库根目录。

| 路径 | 用途 |
| --- | --- |
| [`skills/batch-image/scripts/export_ui.pyw`](../skills/batch-image/scripts/export_ui.pyw)、[`skills/batch-image/scripts/workbench_app.py`](../skills/batch-image/scripts/workbench_app.py) | EXE 入口、五个页面和默认工作区。 |
| [`skills/batch-image/scripts/workbench_submit.py`](../skills/batch-image/scripts/workbench_submit.py)、[`skills/batch-image/scripts/batch_image/capabilities.py`](../skills/batch-image/scripts/batch_image/capabilities.py) | 模型刷新、本机网关配置与生图候选读取。 |
| [`skills/batch-image/scripts/workbench_export.py`](../skills/batch-image/scripts/workbench_export.py)、[`skills/batch-image/scripts/batch_image/workbench.py`](../skills/batch-image/scripts/batch_image/workbench.py) | 旧批次发现、候选和新批次数据。 |
| [`requirements.txt`](../requirements.txt)、[`.github/workflows/release.yml`](../.github/workflows/release.yml)、[`scripts/smoke-export-ui.ps1`](../scripts/smoke-export-ui.ps1) | 依赖、构建与发布、单文件启动验证。 |
