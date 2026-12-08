"""离线汇总已登记的生图结果。"""

import hashlib
from io import BytesIO
from html import escape
from pathlib import Path
import re
import stat
from urllib.parse import quote

from .manifest import RESERVED, TASK_ID
from .runner import Batch, write_json


GROUP_ID = re.compile(r"([0-9]+)-([0-9]+)")
OUTPUT_FILE = re.compile(r"[0-9]{3,}\.(?:png|jpg|webp)")
SHA256 = re.compile(r"[0-9a-f]{64}")


def plain(path, kind):
    try:
        info = path.lstat()
    except OSError:
        return False
    return kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def valid_task_id(name):
    return isinstance(name, str) and TASK_ID.fullmatch(name) and not RESERVED.fullmatch(name)


def snapshot_tasks(batch):
    tasks = batch.load()["requests"]
    if not isinstance(tasks, list) or any(not isinstance(task, dict) or not valid_task_id(task.get("id"))
                                          for task in tasks):
        raise ValueError("批次含无效任务 ID")
    return tasks


def select(batches, args):
    rows = [(batch, task) for batch in batches for task in snapshot_tasks(batch)]
    if args.range:
        start, end = args.range
        if not 1 <= start <= end <= len(rows):
            raise ValueError(f"任务序号须在 1–{len(rows)} 之间，起止均包含")
        rows = rows[start - 1:end]
    elif args.groups:
        start, end = args.groups
        if not 1 <= start <= end:
            raise ValueError("组号须为正整数，起始组不能大于结束组")
        numbered = []
        for batch, task in rows:
            match = GROUP_ID.fullmatch(task["id"])
            if match and start <= int(match[1]) <= end:
                numbered.append((int(match[1]), int(match[2]), batch, task))
        rows = [(batch, task) for _, _, batch, task in sorted(numbered, key=lambda item: item[:2])]
    elif args.ids:
        wanted = {name.casefold() for name in args.ids}
        rows = [(batch, task) for batch, task in rows if task["id"].casefold() in wanted]
        missing = wanted - {task["id"].casefold() for _, task in rows}
        if missing:
            raise ValueError("未找到指定任务 ID：" + "、".join(sorted(missing)))
    if not rows:
        raise ValueError("指定范围内没有任务")
    return rows


def valid_output_key(name, path, digest):
    prefix = f"images/{name}/"
    return (isinstance(path, str) and path.startswith(prefix) and OUTPUT_FILE.fullmatch(path[len(prefix):])
            and isinstance(digest, str) and SHA256.fullmatch(digest))


def get_image(batch, name, output):
    if not isinstance(output, dict):
        return None, None, "invalid_output_record"
    path, digest = output.get("path"), output.get("sha256")
    if not valid_output_key(name, path, digest):
        return None, None, "invalid_output_record"
    source = batch.folder / path
    if not plain(source.parent, stat.S_ISDIR) or not plain(source, stat.S_ISREG):
        return None, None, "missing_or_linked_image"
    try:
        payload = source.read_bytes()
    except OSError:
        return None, None, "unreadable_image"
    if hashlib.sha256(payload).hexdigest() != digest:
        return None, None, "hash_mismatch"
    return source, payload, None


def exact_selection(batches, selected):
    if not selected:
        raise ValueError("请至少选择一张图片")
    allowed = {batch.folder for batch in batches}
    canonical = {}
    wanted = {}
    for folder, name, path, digest in selected:
        if not isinstance(folder, Path) or not valid_task_id(name) or not valid_output_key(name, path, digest):
            raise ValueError("选中的图片记录无效")
        if folder not in canonical:
            canonical[folder] = folder if folder in allowed else folder.absolute()
        folder = canonical[folder]
        if folder not in allowed:
            raise ValueError("选中的图片来自未指定的批次")
        wanted.setdefault((folder, name), set()).add((path, digest))
    return wanted


def skipped_selection(report, base, wanted, reason):
    for path, digest in sorted(wanted):
        report["skipped_images"].append({**base, "source": path, "sha256": digest, "reason": reason})


def matched_outputs(outputs, wanted, report, base):
    if not isinstance(outputs, list):
        skipped_selection(report, base, wanted, "selection_record_missing")
        return []
    remaining = wanted.copy()
    recorded_paths = set()
    matches = []
    for output in outputs:
        if not isinstance(output, dict):
            continue
        path, digest = output.get("path"), output.get("sha256")
        if not isinstance(path, str):
            continue
        recorded_paths.add(path)
        if isinstance(digest, str) and (path, digest) in remaining:
            remaining.remove((path, digest))
            matches.append(output)
    for path, digest in sorted(remaining):
        reason = "selection_record_changed" if path in recorded_paths else "selection_record_missing"
        skipped_selection(report, base, [(path, digest)], reason)
    return matches


def reserve_name(name, source, used):
    stem = f"{name}__{source.stem}"
    key = stem + source.suffix
    sequence = 2
    while key.casefold() in used:
        key = f"{stem}__{sequence}{source.suffix}"
        sequence += 1
    used.add(key.casefold())
    return key


def gallery(report, *, manifest_link=True):
    cards = []
    for item in report["files"]:
        name = escape(item["file"])
        label = escape(item["id"]) + (" · 待核查" if item["state"] != "done" else "")
        href = quote(item["file"], safe="")
        thumbnail = quote(item.get("thumbnail", item["file"]))
        cards.append(f'<figure><a href="{href}"><img src="{thumbnail}" alt="{label}" loading="lazy"></a>'
                     f'<figcaption>{label}<small>{name}</small></figcaption></figure>')
    return ("""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Batch Image · 结果总览</title>
<style>
body{font:16px system-ui,sans-serif;background:#eff2f6;color:#202a39;margin:0 auto;max-width:1480px;padding:24px}
header{margin:0 0 20px}h1{margin:0 0 8px}p{margin:0;color:#455369}
main{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,165px),1fr));gap:12px}
figure{margin:0;background:#fff;border:1px solid #dce2eb;border-radius:10px;overflow:hidden}
img{display:block;width:100%;aspect-ratio:1;object-fit:contain;background:#f6f7fa}
figcaption{padding:8px 10px;overflow-wrap:anywhere}small{display:block;color:#455369}
</style></head><body><header><h1>生成结果总览</h1>"""
            f'<p>{len(cards)} 张图片 · {report["selected_requests"]} 个任务 · '
            + ('<a href="export.json">查看导出清单</a>' if manifest_link else '')
            + '</p></header><main>'
            + "\n".join(cards) + "</main></body></html>\n")


def thumbnail_backend():
    try:
        from PIL import Image
    except ImportError:
        raise ValueError("生成缩略图需要 Pillow；可取消勾选并只导出图片。") from None
    return Image


def save_thumbnail(backend, payload, destination):
    with backend.open(BytesIO(payload)) as source:
        image = source.convert("RGBA")
        image.thumbnail((240, 240), getattr(backend, "Resampling", backend).LANCZOS)
        buf = BytesIO()
        image.save(buf, format="PNG")
    with destination.open("xb") as stream:
        stream.write(buf.getvalue())


def export_results(args):
    requested = getattr(args, "selected_images", None)
    exact = requested is not None
    folders = [path.absolute() if exact else path.resolve() for path in args.batches]
    if len(folders) != len(set(folders)):
        raise ValueError("不能重复选择同一个批次目录")
    target = args.output_dir.resolve()
    if target.exists():
        raise ValueError("导出目录已存在，请指定新目录")
    batches = [Batch(folder) for folder in folders]
    unavailable = set()
    for batch in batches:
        if not (plain(batch.folder, stat.S_ISDIR) and plain(batch.snapshot, stat.S_ISREG)
                and plain(batch.images, stat.S_ISDIR) and plain(batch.states, stat.S_ISDIR)):
            if not exact:
                raise ValueError(f"无效的 Batch Image 批次目录：{batch.folder}")
            unavailable.add(batch.folder)
        if target.is_relative_to(batch.images) or target.is_relative_to(batch.states):
            raise ValueError("导出目录不能放在批次的 images 或 requests 内")
    if exact:
        wanted = exact_selection(batches, requested)
        selected_requests = len(wanted)
        chosen_folders = {folder for folder, _ in wanted}
        rows = []
        for batch in batches:
            if batch.folder in unavailable or batch.folder not in chosen_folders:
                continue
            try:
                tasks = snapshot_tasks(batch)
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                unavailable.add(batch.folder)
                continue
            rows.extend((batch, task) for task in tasks if (batch.folder, task["id"]) in wanted)
    else:
        rows = select(batches, args)
        selected_requests = len(rows)
    thumbnails = getattr(args, "thumbnails", False)
    build_gallery = not getattr(args, "no_gallery", False)
    backend = thumbnail_backend() if thumbnails and not args.preview else None
    report = {"output_dir": str(target), "selected_requests": selected_requests, "files": [],
              "skipped_images": [], "without_images": []}
    used = set()
    thumb_dir = target / "thumbnails"
    if thumbnails:
        report.update(thumbnail_images=0, thumbnail_errors=[])
    for batch, task in rows:
        name = task["id"]
        picked = wanted.pop((batch.folder, name), None) if exact else None
        if exact and picked is None:
            continue
        base = {"batch": str(batch.folder), "id": name, "state": "unavailable"}
        state_file = batch.states / (name + ".json")
        if not plain(state_file, stat.S_ISREG):
            if exact:
                skipped_selection(report, base, picked, "selection_state_unavailable")
            else:
                report["without_images"].append(base)
            continue
        try:
            state = batch.get(task)
        except (OSError, ValueError, AttributeError, TypeError, RecursionError):
            if not exact:
                raise
            skipped_selection(report, base, picked, "selection_state_unavailable")
            continue
        base["state"] = state["state"]
        outputs = state.get("outputs")
        if exact:
            outputs = matched_outputs(outputs, picked, report, base)
        elif not outputs:
            report["without_images"].append(base)
            continue
        for output in outputs:
            source, payload, reason = get_image(batch, name, output)
            if reason:
                if exact:
                    skipped_selection(report, base, [(output["path"], output["sha256"])], reason)
                else:
                    report["skipped_images"].append({**base, "reason": reason})
                continue
            filename = reserve_name(name, source, used)
            if not args.preview:
                if not report["files"]:
                    target.mkdir(parents=True, exist_ok=False)
                with (target / filename).open("xb") as stream:
                    stream.write(payload)
            item = {**base, "file": filename, "source": output["path"], "sha256": output["sha256"]}
            if backend is not None:
                thumb = thumb_dir / (filename + ".png" if not filename.endswith(".png") else filename)
                thumb_dir.mkdir(exist_ok=True)
                try:
                    save_thumbnail(backend, payload, thumb)
                except (OSError, ValueError, SyntaxError, backend.DecompressionBombError):
                    report["thumbnail_errors"].append(filename)
                else:
                    item["thumbnail"] = thumb.relative_to(target).as_posix()
                    report["thumbnail_images"] += 1
            report["files"].append(item)
    if exact:
        for (folder, name), missing in sorted(wanted.items()):
            base = {"batch": str(folder), "id": name, "state": "unavailable"}
            reason = "selection_batch_unavailable" if folder in unavailable else "selection_task_missing"
            skipped_selection(report, base, missing, reason)
    report["available_images"] = len(report["files"])
    report["copied_images"] = 0 if args.preview else len(report["files"])
    if report["copied_images"]:
        if build_gallery:
            report["gallery"] = str(target / "index.html")
            with (target / "index.html").open("x", encoding="utf-8") as stream:
                stream.write(gallery(report))
        write_json(target / "export.json", report)
    return report
