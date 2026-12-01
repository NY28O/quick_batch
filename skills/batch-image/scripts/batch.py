"""独立的 Batch Image 命令行入口。"""

import argparse
import hmac
import json
import os
from pathlib import Path
import sys

from batch_image.export import export_results
from batch_image.manifest import load_plan, preview
from batch_image.provider import validate_endpoint
from batch_image.runner import Batch, batch_lock, schedule


def parse():
    parser = argparse.ArgumentParser(description="Batch Image：确认清单、并发生图、断点续跑、汇总结果。")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "run"):
        command = actions.add_parser(action)
        command.add_argument("manifest", type=Path)
        command.add_argument("--batch-dir", required=True, type=Path)
        if action == "run":
            command.add_argument("--confirm", required=True)
    for action in ("status", "resume"):
        actions.add_parser(action).add_argument("batch", type=Path)
    actions.add_parser("help", help="了解能力、准备事项和使用示例")
    gui = actions.add_parser("export-ui", help="打开图形化导出工具")
    gui.add_argument("batches", type=Path, nargs="*", help="预选的批次目录（可选）")
    export = actions.add_parser("export", help="把选定范围的图片复制到一个新目录")
    export.add_argument("batches", type=Path, nargs="+", help="一个或多个已有批次目录")
    export.add_argument("--output-dir", type=Path, required=True, help="存放图片和总览的新目录")
    export.add_argument("--preview", action="store_true", help="只核对可导出图片，不写入文件")
    output_style = export.add_mutually_exclusive_group()
    output_style.add_argument("--thumbnails", action="store_true", help="生成小尺寸缩略图和总览")
    output_style.add_argument("--no-gallery", action="store_true", help="只复制图片并保存导出清单")
    scope = export.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true", help="导出所列批次的全部任务")
    scope.add_argument("--range", nargs=2, type=int, metavar=("START", "END"), help="按清单顺序（从 1 开始）选择")
    scope.add_argument("--groups", nargs=2, type=int, metavar=("START", "END"), help="按数字组号选择，如 22-1 的组号是 22")
    scope.add_argument("--ids", nargs="+", help="只选择这些任务 ID")
    args = parser.parse_args()
    if args.action == "help":
        parser.print_help()
        print("\n快速开始：\n"
              "  预检、确认并生图：preview → run；查看状态或继续：status / resume。\n"
              "  图形导出工具：export-ui。\n"
              "  命令行导出：export 批次1 批次2 --groups 22 31 --output-dir 新目录\n"
              "  预览可导出图片：在 export 命令最后加 --preview。\n"
              "  导出结果和查看帮助无需联网或配置密钥。")
    return args


def emit(result):
    print(json.dumps(result, ensure_ascii=True, indent=2))


def needed_env(name):
    value = os.environ.get(name)
    if not value or not value.strip():
        raise ValueError(f"请先配置 {name}")
    return value


def main():
    args = parse()
    try:
        if args.action == "help":
            return 0
        if args.action == "export-ui":
            try:
                from workbench_app import launch
            except ImportError as error:
                raise ValueError("请先安装桌面组件：python -m pip install -r requirements.txt") from error
            return launch([], legacy_batches=args.batches, initial_page="export")
        if args.action == "export":
            result = export_results(args)
            emit(result)
            return 0 if result["available_images"] else 1
        if args.action in ("preview", "run"):
            folder = args.batch_dir.resolve()
            if folder.exists():
                raise ValueError("批次目录已存在；续跑请使用 resume 或为新清单指定新目录")
            plan = load_plan(args.manifest.resolve(), folder, needed_env("BATCH_IMAGE_BASE_URL"))
            summary = preview(plan)
            if args.action == "preview":
                emit(summary)
                return 0
            if not hmac.compare_digest(args.confirm.encode(), summary["confirmation"].encode()):
                raise ValueError("确认码与当前清单不匹配；请重新预检并确认")
            key = needed_env("BATCH_IMAGE_API_KEY")
            batch = Batch(folder)
            batch.init(plan)
        else:
            batch = Batch(args.batch.resolve())
            plan = batch.load()
            if args.action == "status":
                emit(batch.status(plan))
                return 0
            key = None
        with batch_lock(batch.folder):
            if args.action == "resume" and any(batch.get(t)["state"] in ("pending", "blocked") for t in plan["requests"]):
                if validate_endpoint(needed_env("BATCH_IMAGE_BASE_URL")) != plan["endpoint"]:
                    raise ValueError("当前服务地址与已确认的批次不一致")
                key = needed_env("BATCH_IMAGE_API_KEY")
            result = schedule(batch, plan, key)
        emit(result)
        return 0 if result["counts"].get("done", 0) == len(plan["requests"]) else 1
    except KeyboardInterrupt:
        print("已停止提交；用 status 核对结果后再决定是否续跑。", file=sys.stderr)
        return 130
    except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
        print(f"无法执行：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
