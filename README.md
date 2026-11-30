# Quick Batch

Batch Image 为已有生图工作流加速。提供已准备好的请求清单，确认后并发发送；中断时从同一批次继续。执行任务和图片保存不依赖 Codex。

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

## 汇总已有结果

Windows 用户可从本仓库的 Releases 下载 `BatchImageExport.exe`，放在项目根目录后双击打开，无需安装 Python。窗口会自动读取 EXE 同目录下的 `runs\`。

以下步骤适用于当前源码构建的版本。已下载的 EXE 以对应 Release 的功能为准。

1. 在左侧搜索并选择批次。有新图或新批次时点「刷新」。
2. 在中间图库按单组或组号区间筛选，也可翻页。点缩略图逐张勾选，或点「全选此范围」。切换批次、范围或页码会保留已勾选的图片。
3. 在右侧按批次核对已选图片，可逐张「移除」，也可点「清空已选」取消所有批次的勾选，不删除原图。核对后点「导出 N 张」。默认在应用同目录的 `导出结果\` 下新建带时间的文件夹；点「更改目录」可更换保存位置。

勾选「生成缩略图总览」会额外生成最长边不超过 240 像素的缩略图和 `index.html`；取消勾选只复制生成图并保存 `export.json`。导出全程离线。使用源码时，可运行 `python -B .\skills\batch-image\scripts\batch.py export-ui` 打开窗口；源码运行需要 Tkinter，生成缩略图还需要 Pillow。

也可以使用命令行导出：

```powershell
python -B $batchScript export .\runs\batch-a .\runs\batch-b --groups 22 31 --output-dir .\runs\review-22-31
```

每次选一种范围：`--groups 22 31` 按 `22-1` 这样的任务 ID 匹配组号；`--range 1 20` 按传入批次和清单顺序选第 1–20 项；`--ids cover-a cover-b` 精确选任务；`--all` 选所列批次的全部任务。起止均包含。加 `--preview` 可先核对可导出张数，无需创建目录。加 `--thumbnails` 会生成独立小图和总览；加 `--no-gallery` 会跳过总览，只复制结果图并保存清单。命令行不加这两个选项时，仍生成直接引用结果图的总览。

输出目录须为新目录。原结果保留，重名图片自动编号。生成总览时，打开 `index.html` 浏览整批结果；`export.json` 列出每张图的来源，以及没有结果的任务或跳过的文件。已落盘的部分结果也可导出，待核查项会在总览标明。

本地测试：`python -B -m unittest discover -s tests -v`。重新打包见 [Windows 图形工具构建](docs/build-export-ui.md)。

## 组织参考

- [obra/superpowers](https://github.com/obra/superpowers)：本地插件清单与 Skill 目录。
- [IanShaw027/codex-image](https://github.com/IanShaw027/codex-image)：Skill 调用独立命令行和结构化生图清单。
