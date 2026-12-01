# Quick Batch

Quick Batch 提供 Windows 桌面工作台和独立命令行。桌面版用于选图、冻结候选、批量提交、恢复原画布、导出和清理；命令行仍可直接执行已准备好的请求清单。执行任务和保存图片不依赖 Codex。

## Windows 桌面工作台

`BatchImageExport.exe` 是可单独运行的 Windows x64 工作台，双击即可启动，无需仓库、Python 或 Codex 插件。EXE 使用构建时的版本，源码更新后需重新打包并替换 EXE 才会获得新功能。包体范围、外部数据与重打包条件见 [Windows 桌面工作台构建说明](docs/build-export-ui.md)。

使用源码时，先运行 `python -m pip install -r requirements.txt`，再运行 `python -B .\skills\batch-image\scripts\workbench_app.py`。数据默认保存在 `%LOCALAPPDATA%\Quick Batch`，EXE 和源码均可用 `--workspace` 指定专用目录。

1. **批次准备**：选择原图库，按文件名或组号筛选，任意勾选图片。命名预设可保存批量提示词和逐图模板，例如内置的「温暖家居」。逐图模板会追加到每张图的默认提示词；选中单张图可直接改写完整提示词。冻结只在本地执行。
2. **批量提交**：点击「刷新模型」，自动读取本机 Codex++ 网关配置并加载生图模型；使用其他网关时，先填写其地址和密钥。勾选本次任务，设置背景与并发上限。运行时可以滚动列表查看进度。人工继续可沿用保护值或指定恢复并发；已成功和待核查的任务不会随续跑重发。选择历史运行，可用「检测待核查」检查已经登记的本地回图；选中待核查行并确认后，也可按原运行配置单独重跑，原运行记录保留。
3. **图片恢复**：选择批次和运行，默认勾选可用回图。恢复按原图主体中心与底边对齐，再等比变换到原画布。结果标签的悬停提示显示 IoU；需要时再生成所选图片的并排对照。
4. **导出**：在左侧选择模型回图、恢复稿或旧批次；中间按批次和组号浏览缩略图，逐图或按范围勾选；右侧核对跨批次的已选图、选择目录与缩略图总览后导出。可导出技术异常的恢复稿。旧批次可从 EXE 同目录的 `runs` 读取，也可手动添加。
5. **资源管理**：查看已登记产物的路径和占用。清理选中项或当前范围前会列出影响；不清理原图库、候选、请求历史或未登记文件。

提交页的「用时记录」可查看每轮及当前批次的单张平均用时、总历时和暂停、冷却等分项。单张平均按有完整计时的成功请求总耗时除以这些请求实际保存的图数计算。旧批次只显示已有的计时，缺失时长不补算。

新运行按设定并发启动，网关声明更低上限时按网关上限启动。偶发的未知原因 `429` 只暂停发送；网关明确报限流，或 60 秒内再次出现 `429`，才会降并发。冷却优先采用网关给出的 `Retry-After`，未提供有效值时分别等 8 秒和 15 秒。

网关地址带版本前缀，例如以 `/v1` 结尾。工作台从该地址下的 `/models` 读取目录和网关声明的能力；只返回模型名时，缺失的参数能力显示为未核实。参数检查不发起生图，独立测试和确认发送会调用网关。密钥只在当前窗口使用，也可通过 `BATCH_IMAGE_API_KEY` 提供。

首次使用前，在 Codex++ 的「Agent 接入」中为 Codex 应用网关模式。在批量提交页留空网关地址，点击「刷新模型」即可回填本机地址和掩码密钥，并从启用的供应商池加载生图模型。改动供应商或模型后，再点一次即可更新。若需要确认实际使用的出图模型，请先单项试跑，再查看 Codex++ 请求日志。

## 安装到 Codex

从 GitHub 添加正式插件源：

```powershell
codex plugin marketplace add NY28O/quick_batch --ref main
codex plugin add batch-image@quick-batch
```

安装后选择「设置」可查看快速开始。也可以在加载插件的会话输入「Batch Image 帮助」，或在命令行运行 `python -B .\skills\batch-image\scripts\batch.py help`，查看生图、续跑和导出的用法。

## 独立运行

需要 Python 3.10 或更新版本。设置 `BATCH_IMAGE_BASE_URL` 为兼容生图网关地址，包含版本前缀（如 `/v1`），但不含生图接口路径；以 `BATCH_IMAGE_API_KEY` 提供该服务的密钥。预检和查看状态不需要密钥，也不发送请求。

克隆仓库后，从项目目录运行。先把[示例清单](examples/requests.json)中的模型名换成网关配置的模型名；[清单格式](skills/batch-image/references/manifest.md)另含改图说明。

```powershell
$batchScript = '.\skills\batch-image\scripts\batch.py'
python -B $batchScript preview .\examples\requests.json --batch-dir .\runs\cover-001
# 核对预检输出后，将下面的占位符换成 confirmation 的值。
python -B $batchScript run .\examples\requests.json --batch-dir .\runs\cover-001 --confirm '实际确认码'
python -B $batchScript status .\runs\cover-001
python -B $batchScript resume .\runs\cover-001
```

图片保存至 `images/<请求 ID>/<输出序号>.<格式>`，请求状态保存在 `requests/`。续跑跳过已完成项和接单状态不明的项。收到 429 时停止添加新请求，保存已在途请求的结果；冷却结束后用 `resume` 继续，续跑并发上限减半（最少 1 路）。`status` 显示下次并发上限和剩余冷却时间。

清单的 `concurrency` 默认为 4，最高 24。建议未验证的网关从 4 路开始，在确认限流和配额后再提高。

最近一次实际尝试发送请求且正常返回的运行结果保存在批次的 `performance.json`，也随 `run`、`status` 和 `resume` 输出。它包含实际 HTTP 并发峰值、执行耗时、每分钟保存张数、成功请求的 P50/P95 耗时及状态码计数。吞吐按当轮执行耗时计算，含起步与收尾；图片数统计落盘结果（含部分返回中成功保存的图片）。

## 使用命令行导出已有结果

```powershell
python -B $batchScript export .\runs\batch-a .\runs\batch-b --groups 22 31 --output-dir .\runs\review-22-31
```

每次选一种范围：`--groups 22 31` 按 `22-1` 这样的任务 ID 匹配组号；`--range 1 20` 按传入批次和清单顺序选第 1–20 项；`--ids cover-a cover-b` 精确选任务；`--all` 选所列批次的全部任务。起止均包含。加 `--preview` 可先核对可导出张数，无需创建目录。加 `--thumbnails` 会生成独立小图和总览；加 `--no-gallery` 会跳过总览，只复制结果图并保存清单。命令行不加这两个选项时，仍生成直接引用结果图的总览。

输出目录须为新目录。原结果保留，重名图片自动编号。生成总览时，打开 `index.html` 浏览整批结果；`export.json` 列出每张图的来源，以及没有结果的任务或跳过的文件。已落盘的部分结果也可导出，待核查项会在总览标明。

本地测试：`python -B -m unittest discover -s tests -v`。重新打包见 [Windows 图形工具构建](docs/build-export-ui.md)。

## 组织参考

- [obra/superpowers](https://github.com/obra/superpowers)：本地插件清单与 Skill 目录。
- [IanShaw027/codex-image](https://github.com/IanShaw027/codex-image)：Skill 调用独立命令行和结构化生图清单。
