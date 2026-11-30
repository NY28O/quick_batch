"""校验清单并绑定待确认的请求。"""

import hashlib
import json
from pathlib import Path
import re

from .provider import prepare, validate_endpoint

TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\Z", re.I)
MAX_INPUT = 50 * 1024 * 1024
MAX_CONCURRENCY = 24


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 对象含有重复字段")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_object)


def exact_fields(value, required, optional=()):
    return isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional)


def valid_int(value, lo, hi):
    return type(value) is int and lo <= value <= hi


def read_source(path):
    if not path.is_file():
        raise ValueError("输入必须是普通文件")
    with path.open("rb") as stream:
        data = stream.read(MAX_INPUT + 1)
    if not 0 < len(data) <= MAX_INPUT:
        raise ValueError("单个输入文件须在 1 字节至 50 MiB 之间")
    return data


def load_plan(path, batch, endpoint):
    spec = read_json(path)
    if not exact_fields(spec, ("version", "requests"), ("concurrency",)):
        raise ValueError("清单仅允许 version、requests、concurrency")
    if not valid_int(spec["version"], 1, 1):
        raise ValueError("version 必须为 1")
    concurrency = spec.get("concurrency", 4)
    if not valid_int(concurrency, 1, MAX_CONCURRENCY):
        raise ValueError(f"concurrency 必须为 1–{MAX_CONCURRENCY} 的整数")
    if not isinstance(spec["requests"], list) or not spec["requests"]:
        raise ValueError("requests 必须是非空数组")

    tasks, ids = [], set()
    for index, job in enumerate(spec["requests"], 1):
        if not exact_fields(job, ("id", "operation", "params"), ("files",)):
            raise ValueError(f"第 {index} 项字段不符：需 id、operation、params，可选 files")
        name = job["id"]
        if not isinstance(name, str) or not TASK_ID.fullmatch(name) or RESERVED.fullmatch(name):
            raise ValueError(f"第 {index} 项的 id 不是有效的文件名标识")
        if name.lower() in ids:
            raise ValueError(f"{name} 的 id 重复（忽略大小写）")
        ids.add(name.lower())
        op, params = job["operation"], job["params"]
        if op not in ("generate", "edit") or not isinstance(params, dict):
            raise ValueError(f"{name}: operation 须为 generate 或 edit，params 须为对象")
        if not all(isinstance(params.get(k), str) and params[k].strip() for k in ("model", "prompt")):
            raise ValueError(f"{name}: params 须包含 model 和 prompt")
        if not valid_int(params.get("n", 1), 1, 10):
            raise ValueError(f"{name}: n 必须为 1–10 的整数，实际能力以网关为准")
        if ("stream" in params and params["stream"] is not False) or params.get("response_format", "b64_json") != "b64_json":
            raise ValueError(f"{name}: 首版仅支持非流式 b64_json 响应")
        if set(params) & {"image", "image[]", "mask"}:
            raise ValueError(f"{name}: 图像和遮罩只能在 files 中指定本地路径")

        files = job.get("files", [])
        if not isinstance(files, list) or (op == "generate" and files):
            raise ValueError(f"{name}: files 只用于 edit")
        checked = []
        for item in files:
            if (not exact_fields(item, ("field", "path"))
                    or item["field"] not in ("image", "image[]", "mask")
                    or not isinstance(item["path"], str) or not item["path"].strip()):
                raise ValueError(f"{name}: files 仅接收 image、image[]、mask 和对应的本地路径")
            source = (path.parent / item["path"]).resolve()
            try:
                data = read_source(source)
            except (ValueError, OSError) as exc:
                raise ValueError(f"{name}: 无法读取参考文件 {source}") from exc
            checked.append({"field": item["field"], "path": str(source), "sha256": sha(data)})
        fields = [row["field"] for row in checked]
        if op == "edit" and (
            not ({"image", "image[]"} & set(fields))
            or fields.count("mask") > 1
            or fields.count("image") > 1
            or ("image" in fields and "image[]" in fields)
        ):
            raise ValueError(f"{name}: edit 使用一个 image 或一个以上 image[]，最多一个 mask")
        task = {"id": name, "operation": op, "params": params, "files": checked}
        # 用空文件内容预检编码参数；真正的请求只在核对文件哈希后构造。
        prepare(task, [(row["field"], Path(row["path"]).name, b"") for row in checked])
        tasks.append(task)
    return {"version": 1, "concurrency": concurrency, "endpoint": validate_endpoint(endpoint),
            "batch_dir": str(batch), "requests": tasks}


def preview(plan):
    return {"batch_dir": plan["batch_dir"], "endpoint": plan["endpoint"], "concurrency": plan["concurrency"],
            "requests_total": len(plan["requests"]), "expected_images": sum(job["params"].get("n", 1) for job in plan["requests"]),
            "requests": plan["requests"], "confirmation": sha(canonical(plan))}
