"""桌面批次已登记资源的汇总、导出和清理。"""

from __future__ import annotations

import io
import os
import re
import shutil
import stat
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

from .export import gallery, reserve_name
from .manifest import read_json
from .runner import Batch
from .workbench import (
    _artifact_identity, _artifact_path, _checked, _records, _relative, _write,
    batch_operation, load_candidate_snapshot, load_run_snapshot,
)

_KINDS = ("raw", "restore", "compare", "exports")
_IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
_IDENTIFIER = re.compile(r"[0-9a-f]{32}")
_INVALID = (KeyError, TypeError, ValueError, RecursionError)


class _Protected(ValueError):
    pass


class _Busy(ValueError):
    pass


def _batch_paths(workspace):
    root = _checked(workspace / "batches", missing_ok=True)
    return sorted(root.iterdir()) if root.is_dir() else []


def _origins(workspace):
    """损坏的候选快照可能藏有无法核对的来源；遇到这种情况禁止写入或删除。"""
    batches, skipped = {}, []
    for path in _batch_paths(workspace):
        try:
            batches[path] = load_candidate_snapshot(path)
        except FileNotFoundError:
            continue
        except (*_INVALID, OSError):
            skipped.append({"batch": str(path), "reason": "candidate_unavailable"})
    return batches, skipped


def _protected(path, batches):
    for candidate in batches.values():
        source_dir = candidate["source_dir"]
        if source_dir is None:
            continue
        root = Path(os.path.abspath(source_dir))
        if path.is_relative_to(root):
            raise _Protected("产物路径位于原图库内")


def _target(workspace, target, batches):
    target = Path(target)
    if ".." in target.parts:
        raise ValueError("导出目录不可包含上级导航")
    target = _checked(target, missing_ok=True)
    _protected(target, batches)
    if target == workspace or any(target.is_relative_to(workspace / name)
                                  for name in ("batches", "presets", "runs", "legacy-export-receipts", "owned-thumbnails")):
        raise ValueError("不可导出到工作台记录位置")
    if target.exists() and not target.is_dir():
        raise ValueError("导出目标不是目录")
    return target


def _receipt_dir(batch):
    return batch / "export-receipts"


def _receipts(batch, *, legacy=False):
    root = batch / "legacy-export-receipts" if legacy else _receipt_dir(batch)
    directory = _checked(root, missing_ok=True)
    if not directory.is_dir():
        return
    for receipt in sorted(directory.glob("*.json")):
        try:
            row = read_json(_checked(receipt))
            if (row["id"] == receipt.stem and row["kind"] == "exports"
                    and ((legacy and row.get("legacy") is True) or (not legacy and row["batch"] == str(batch)))):
                yield row
        except (*_INVALID, OSError):
            continue


def _index(batches, *, legacy_workspace=None):
    rows, skipped = [], []
    for batch in batches:
        try:
            for row in _records(batch):
                rows.append({**row, "batch": str(batch)})
        except (*_INVALID, OSError):
            skipped.append({"batch": str(batch), "reason": "registry_unavailable"})
        try:
            rows.extend(_receipts(batch))
        except (*_INVALID, OSError):
            skipped.append({"batch": str(batch), "reason": "receipt_unavailable"})
    if legacy_workspace is not None:
        try:
            rows.extend(_receipts(legacy_workspace, legacy=True))
        except (*_INVALID, OSError):
            skipped.append({"batch": str(legacy_workspace), "reason": "receipt_unavailable"})
    valid = [row for row in rows if isinstance(row.get("id"), str) and _IDENTIFIER.fullmatch(row["id"])]
    counts = Counter(row["id"] for row in valid)
    return {row["id"]: row for row in valid if counts[row["id"]] == 1}, skipped


def _directory_id(path):
    info = _checked(path).stat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError("无法核对目录身份")
    return [info.st_dev, info.st_ino]


def _path(workspace, row, batches, *, for_copy=False):
    batch = Path(row["batch"])
    if row.get("external") is True:
        # 仅处理应用逐文件登记的位置和名称，不遍历外部目录。
        legacy = row.get("legacy") is True
        if not legacy:
            run = load_run_snapshot(batch, row["source"]["run_id"])
            if row["source"]["task_id"] not in run["selected_ids"]:
                raise ValueError("导出来源不属于该运行")
            if row["source_kind"] not in ("raw", "restore"):
                raise ValueError("导出来源类别无效")
        target_value = Path(row["target"])
        if not target_value.is_absolute():
            raise ValueError("登记的导出目录不是绝对路径")
        target = _target(workspace, target_value, batches)
        if legacy and target.is_relative_to(batch):
            raise ValueError("导出目录不能位于来源批次内")
        name = _relative(row["export_name"])
        if len(name.parts) != 1 or (
            name.suffix.lower() not in _IMAGES
            and name.name != f"quick-batch-{row['export_id']}.html"
            and not (legacy and name.name in ("index.html", "export.json"))
        ):
            raise ValueError("登记的导出文件名无效")
        parent = target / "thumbnails" if row.get("thumbnail") else target
        _protected(parent, batches)
        if _directory_id(parent) != row["parent_identity"]:
            raise ValueError("导出目录已变化")
        path = _checked(parent / name)
    else:
        path = batch / _relative(row["relative"])
        _protected(path, batches)
        path = _artifact_path(batch, row["kind"], path, row["source"])
    if for_copy and path.suffix.lower() not in _IMAGES:
        raise ValueError("不是可导出的图片")
    return path


def _match(path, row):
    identity, digest = _artifact_identity(path)
    return identity == row["identity"] and digest == row["sha256"]


def _display_path(row):
    if row.get("external") is True:
        return row.get("path")
    try:
        return str(Path(row["batch"]) / _relative(row["relative"]))
    except _INVALID:
        return None


def _status(workspace, row, batches, *, verify_content=True):
    try:
        path = _path(workspace, row, batches)
        if not verify_content:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "unavailable", str(path)
            expected = row["identity"]
            unchanged = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size) == (
                expected["dev"], expected["ino"], expected["mtime_ns"], expected["size"],
            )
            return ("present" if unchanged else "replaced"), str(path)
        return ("present" if _match(path, row) else "replaced"), str(path)
    except _Protected:
        return "protected_source", _display_path(row)
    except FileNotFoundError:
        return "missing", _display_path(row)
    except OSError as exc:
        return ("busy" if getattr(exc, "winerror", None) in (32, 33) else "unavailable"), _display_path(row)
    except _INVALID:
        return "unavailable", _display_path(row)


def list_resources(workspace: Path, *, verify_content=True) -> dict:
    """仅读取工作区批次的文件登记，不遍历图库或外部导出目录。"""
    workspace = _checked(workspace, missing_ok=True)
    batches, issues = _origins(workspace)
    index, skipped = _index(batches, legacy_workspace=workspace)
    items, by_kind = [], {kind: {"count": 0, "bytes": 0} for kind in _KINDS}
    for row in index.values():
        kind = row.get("kind")
        if kind not in _KINDS:
            continue
        status, path = _status(workspace, row, batches, verify_content=verify_content)
        size = row["size"] if status == "present" else 0
        items.append({**row, "path": path, "status": status, "current_size": size})
        if status == "present":
            by_kind[kind]["count"] += 1
            by_kind[kind]["bytes"] += size
    return {"workspace": str(workspace), "items": items, "by_kind": by_kind,
            "total_bytes": sum(value["bytes"] for value in by_kind.values()), "skipped": issues + skipped}


def _chosen(index, selections, skipped, *, legacy_workspace=None):
    grouped, seen = defaultdict(list), set()
    for selection in selections:
        key = selection.get("id") if isinstance(selection, dict) else selection
        if not isinstance(key, str) or key in seen:
            continue
        seen.add(key)
        if key not in index:
            skipped.append({"id": key, "reason": "unregistered"})
        else:
            row = index[key]
            group = legacy_workspace if row.get("legacy") and legacy_workspace is not None else Path(row["batch"])
            grouped[group].append(row)
    return grouped


@contextmanager
def _lock(batch):
    entered = False
    try:
        with batch_operation(batch):
            entered = True
            yield
    except ValueError as exc:
        if not entered:
            raise _Busy("本批次正在使用") from exc
        raise


def _skip(row, reason):
    return {"id": row["id"], "path": _display_path(row), "reason": reason}


def _remove_owned_dirs(batch, row, destination, registered, batches):
    root = batch / "runs" / row["source"]["run_id"] / row["kind"]
    for directory in (root / row["source"]["task_id"], root):
        if directory not in destination.parents:
            continue
        relative = directory.relative_to(batch).as_posix()
        try:
            _protected(directory, batches)
            info = _checked(directory).stat()
            identity = [info.st_dev, info.st_ino]
            if os.name == "nt":
                identity.append(info.st_ctime_ns)
            if any(
                isinstance(item.get("owned_dirs"), dict) and item["owned_dirs"].get(relative) == identity
                for item in registered.values()
            ):
                directory.rmdir()
        except (OSError, ValueError):
            pass


def cleanup_resources(workspace: Path, ids) -> dict:
    """每项只使用登记内容；在写入共用锁内重新验证路径和文件身份。"""
    workspace = _checked(workspace, missing_ok=True)
    batches, issues = _origins(workspace)
    index, _ = _index(batches, legacy_workspace=workspace)
    report = {"deleted": [], "skipped": []}
    for batch, rows in _chosen(index, ids, report["skipped"], legacy_workspace=workspace).items():
        try:
            with _lock(batch):
                current_batches, invalid = _origins(workspace)
                current, _ = _index(
                    {batch: current_batches[batch]} if batch in current_batches else {},
                    legacy_workspace=workspace if batch == workspace else None,
                )
                for row in rows:
                    if issues or invalid:
                        report["skipped"].append(_skip(row, "candidate_unavailable"))
                        continue
                    if current.get(row["id"]) != row:
                        report["skipped"].append(_skip(row, "registration_changed"))
                        continue
                    status, path = _status(workspace, row, current_batches)
                    if status == "present":
                        try:
                            destination = _checked(Path(path))
                            info = destination.stat()
                            expected = row["identity"]
                            if (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size) != (
                                expected["dev"], expected["ino"], expected["mtime_ns"], expected["size"],
                            ):
                                report["skipped"].append(_skip(row, "replaced"))
                                continue
                            destination.unlink()
                        except FileNotFoundError:
                            status = "missing"
                        except PermissionError:
                            status = "busy"
                        except (OSError, ValueError):
                            status = "unavailable"
                        else:
                            report["deleted"].append(row["id"])
                            if row.get("thumbnail"):
                                _remove_thumbnail_dir(workspace, destination.parent)
                            elif not row.get("external"):
                                _remove_owned_dirs(batch, row, destination, current, current_batches)
                            continue
                    report["skipped"].append(_skip(row, status))
        except _Busy:
            report["skipped"].extend(_skip(row, "busy") for row in rows)
        except OSError:
            report["skipped"].extend(_skip(row, "unavailable") for row in rows)
    return report


def _open_plain(path):
    # 导出只读取用户选择的普通文件，不判定恢复技术结果或摘要是否变更。
    expected = _checked(path).stat()
    if not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
        raise ValueError("产物不是独立文件")
    stream = path.open("rb")
    info = os.fstat(stream.fileno())
    if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
        stream.close()
        raise ValueError("产物在打开前已变化")
    return stream


def _restore_name(stem, suffix, used):
    name = f"{stem}{suffix}"
    index = 2
    while name.casefold() in used:
        name = f"{stem}__{index:02d}{suffix}"
        index += 1
    used.add(name.casefold())
    return name


def _publish(parent, base_id, source, stream, *, exact_name=None, restore_stem=None):
    if not parent.exists():
        _checked(parent, missing_ok=True)
        parent.mkdir(parents=True, exist_ok=True)
    parent_id = _directory_id(parent)
    names = {entry.name.casefold() for entry in parent.iterdir()}
    while True:
        if exact_name:
            name = exact_name
        elif restore_stem is not None:
            name = _restore_name(restore_stem, source.suffix, names)
        else:
            name = reserve_name(base_id, source, names)
        path = parent / name
        if _directory_id(parent) != parent_id:
            raise ValueError("导出目录发生变化")
        try:
            destination = path.open("xb")
        except FileExistsError:
            if exact_name:
                raise
            continue
        break
    try:
        with destination:
            expected = os.fstat(destination.fileno())
            shutil.copyfileobj(stream, destination)
            destination.flush()
            os.fsync(destination.fileno())
        published, digest = _artifact_identity(path)
        if (published["dev"], published["ino"]) != (expected.st_dev, expected.st_ino):
            raise ValueError("导出文件发生变化")
    except Exception:
        # 只清除此次创建且仍指向同一文件的失败副本。
        try:
            info = _checked(path).stat()
            if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                path.unlink()
        except (NameError, OSError, ValueError):
            pass
        raise
    return path, parent_id, published, digest


def _copy_one(batch, row, target, source_path, stream, *, thumbnail=False, gallery_name=None, restore_stem=None):
    parent = target / "thumbnails" if thumbnail else target
    name_source = source_path.with_suffix(".png") if thumbnail else source_path
    path, parent_id, identity, digest = _publish(
        parent, row["source"]["task_id"], name_source, stream, exact_name=gallery_name, restore_stem=restore_stem,
    )
    result = {
        "id": uuid.uuid4().hex, "batch": str(batch), "kind": "exports", "external": True,
        "export_id": row["export_id"], "target": str(target), "export_name": path.name,
        "path": str(path), "parent_identity": parent_id, "thumbnail": thumbnail,
        "source": row["source"], "source_kind": row["kind"], "source_artifact_id": row["id"],
        "sha256": digest, "identity": identity, "size": identity["size"],
    }
    try:
        _write(_receipt_dir(batch) / (result["id"] + ".json"), result)
    except (OSError, ValueError):
        if _directory_id(path.parent) == parent_id and _match(path, result):
            path.unlink()
        raise
    return {**result, "status": "present", "current_size": identity["size"]}


def _thumbnail_marker(workspace, parent):
    from .manifest import sha
    return workspace / "owned-thumbnails" / (sha(os.fsencode(os.path.normcase(parent))) + ".json")


def _remove_thumbnail_dir(workspace, parent):
    try:
        marker = _checked(_thumbnail_marker(workspace, parent))
        if read_json(marker) != {"path": str(parent), "identity": _directory_id(parent)}:
            return
        parent.rmdir()
        marker.unlink()
    except (OSError, ValueError):
        pass


def export_legacy_with_registration(workspace: Path, batches, target: Path, write) -> dict:
    """在新目录执行旧批次导出，并登记这次返回的实际文件。"""
    workspace = _checked(workspace, missing_ok=True)
    origins, issues = _origins(workspace)
    if issues:
        raise ValueError("部分候选记录无法读取，不能核对原图库位置")
    target = _target(workspace, target, origins)
    if target.exists():
        raise ValueError("旧批次导出需要尚不存在的目录")
    sources = {_checked(Path(batch)) for batch in batches}
    for batch in sources:
        if target.is_relative_to(batch):
            raise ValueError("导出目录不能位于来源批次内")
        for task in Batch(batch).load()["requests"]:
            for item in task.get("files", ()):
                reference = Path(item["path"])
                if reference.is_absolute() and target.is_relative_to(reference.parent):
                    raise ValueError("导出目录不能位于来源原图库内")
    workspace.mkdir(parents=True, exist_ok=True)
    with _lock(workspace):
        origins, issues = _origins(workspace)
        if issues:
            raise ValueError("部分候选记录无法读取，不能核对原图库位置")
        _target(workspace, target, origins)
        if target.exists():
            raise ValueError("旧批次导出需要尚不存在的目录")
        report = write()
        if not report.get("copied_images"):
            return report
        if _checked(target) != _checked(Path(report["output_dir"])):
            raise ValueError("导出报告的目录与本次目标不一致")
        export_id = uuid.uuid4().hex
        skipped = []
        thumbnails_written = False

        def register(batch, task, name, *, thumbnail=False, digest=None):
            nonlocal thumbnails_written
            try:
                parent = _checked(target / "thumbnails" if thumbnail else target)
                name = _relative(name)
                if len(name.parts) != 1 or (thumbnail and name.suffix.lower() != ".png"):
                    raise ValueError("不是本次输出文件")
                path = _checked(parent / name)
                identity, actual = _artifact_identity(path)
                if digest is not None and digest != actual:
                    raise ValueError("导出图片在登记前已变更")
                row = {
                    "id": uuid.uuid4().hex, "batch": str(batch), "kind": "exports", "external": True,
                    "legacy": True, "export_id": export_id, "target": str(target), "export_name": name.name,
                    "path": str(path), "parent_identity": _directory_id(parent), "thumbnail": thumbnail,
                    "source": {"run_id": "legacy", "task_id": task}, "sha256": actual,
                    "identity": identity, "size": identity["size"],
                }
                _write(workspace / "legacy-export-receipts" / (row["id"] + ".json"), row)
                thumbnails_written |= thumbnail
            except (*_INVALID, OSError):
                skipped.append(str(name))

        first = None
        for row in report["files"]:
            batch = Path(row["batch"])
            if batch not in sources:
                continue
            task = row["id"]
            if first is None:
                first = (batch, task)
            register(batch, task, row["file"], digest=row["sha256"])
            if row.get("thumbnail"):
                thumb = _relative(row["thumbnail"])
                if thumb.parent == Path("thumbnails"):
                    register(batch, task, thumb.name, thumbnail=True)
        if first is not None:
            if report.get("gallery") and Path(report["gallery"]) == target / "index.html":
                register(*first, "index.html")
            register(*first, "export.json")
        if thumbnails_written:
            try:
                parent = _checked(target / "thumbnails")
                _write(_thumbnail_marker(workspace, parent),
                       {"path": str(parent), "identity": _directory_id(parent)}, once=False)
            except (OSError, ValueError):
                pass
        if skipped:
            report["registration_skipped"] = skipped
        return report


def _copy_thumbnail(workspace, batch, row, target, source_path, copied, batches, *, restore_stem=None):
    from PIL import Image

    with _open_plain(Path(copied["path"])) as stream, Image.open(stream) as source:
        preview = source.convert("RGBA")
        preview.thumbnail((240, 240), Image.Resampling.LANCZOS)
        with io.BytesIO() as payload:
            preview.save(payload, format="PNG")
            payload.seek(0)
            parent = _checked(target / "thumbnails", missing_ok=True)
            _protected(parent, batches)
            try:
                parent.mkdir()
            except FileExistsError:
                created = None
            else:
                created = _directory_id(parent)
            try:
                exported = _copy_one(batch, row, target, source_path, payload, thumbnail=True,
                                     restore_stem=restore_stem)
            except Exception:
                if created is not None:
                    try:
                        if _directory_id(parent) == created:
                            parent.rmdir()
                    except (OSError, ValueError):
                        pass
                raise
            if created is not None:
                try:
                    _write(_thumbnail_marker(workspace, parent),
                           {"path": str(parent), "identity": created}, once=False)
                except (OSError, ValueError):
                    pass  # 无法证明归属时保留目录。
            return exported


def copy_artifacts(workspace: Path, selections, target: Path, thumbnails=False) -> dict:
    """复制已选原始返回或恢复稿，将实际写入的文件逐一登记。"""
    workspace = _checked(workspace, missing_ok=True)
    batches, issues = _origins(workspace)
    if issues:
        raise ValueError("部分候选记录无法读取，不能核对原图库位置")
    target = _target(workspace, target, batches)
    index, _ = _index(batches)
    export_id = uuid.uuid4().hex
    report = {"output_dir": str(target), "export_id": export_id, "files": [], "skipped": [],
              "copied_images": 0, "gallery": None}
    cards = []
    gallery_origin = None
    for batch, rows in _chosen(index, selections, report["skipped"]).items():
        try:
            with _lock(batch):
                current_batches, invalid = _origins(workspace)
                if invalid:
                    report["skipped"].extend(_skip(row, "candidate_unavailable") for row in rows)
                    continue
                current, _ = _index({batch: current_batches[batch]}) if batch in current_batches else ({}, [])
                originals = {task["id"]: task.get("path")
                             for task in current_batches.get(batch, {}).get("selected", ())}
                for row in rows:
                    if row["kind"] not in ("raw", "restore"):
                        report["skipped"].append(_skip(row, "unsupported_kind"))
                        continue
                    if current.get(row["id"]) != row:
                        report["skipped"].append(_skip(row, "registration_changed"))
                        continue
                    try:
                        target = _target(workspace, target, current_batches)
                        path = _path(workspace, row, current_batches, for_copy=True)
                        export_row = {**row, "export_id": export_id}
                        restore_stem = None
                        if row["kind"] == "restore":
                            original = originals.get(row["source"]["task_id"])
                            if original:
                                restore_stem = _relative(original).stem
                        with _open_plain(path) as stream:
                            copied = _copy_one(batch, export_row, target, path, stream, restore_stem=restore_stem)
                        report["files"].append(copied)
                        report["copied_images"] += 1
                        card = {"id": row["source"]["task_id"], "file": copied["export_name"], "state": "done"}
                        cards.append(card)
                        if gallery_origin is None:
                            gallery_origin = (batch, export_row, path)
                    except _Protected:
                        report["skipped"].append(_skip(row, "protected_source"))
                        continue
                    except FileNotFoundError:
                        report["skipped"].append(_skip(row, "missing"))
                        continue
                    except (*_INVALID, OSError):
                        report["skipped"].append(_skip(row, "unavailable"))
                        continue
                    if thumbnails:
                        try:
                            thumbnail = _copy_thumbnail(
                                workspace, batch, export_row, target, path, copied, current_batches,
                                restore_stem=Path(copied["export_name"]).stem if restore_stem is not None else None,
                            )
                            report["files"].append(thumbnail)
                            card["thumbnail"] = "thumbnails/" + thumbnail["export_name"]
                        except (OSError, ValueError, SyntaxError):
                            report["skipped"].append(_skip(row, "thumbnail_unavailable"))
        except _Busy:
            report["skipped"].extend(_skip(row, "busy") for row in rows)
        except OSError:
            report["skipped"].extend(_skip(row, "unavailable") for row in rows)
    if thumbnails and gallery_origin:
        batch, row, source = gallery_origin
        try:
            with _lock(batch):
                current_batches, invalid = _origins(workspace)
                if invalid:
                    raise ValueError("无法核对导出目录")
                _target(workspace, target, current_batches)
                body = gallery({"files": cards, "selected_requests": len(cards)}, manifest_link=False)
                html_name = f"quick-batch-{export_id}.html"
                entry = _copy_one(batch, row, target, source, io.BytesIO(body.encode("utf-8")),
                                  gallery_name=html_name)
                report["files"].append(entry)
                report["gallery"] = entry["path"]
        except (OSError, ValueError):
            report["skipped"].append(_skip(row, "gallery_unavailable"))
    return report
