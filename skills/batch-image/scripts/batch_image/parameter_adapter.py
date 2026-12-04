"""根据模型和当前路由，把统一的图像选项换成实际请求字段。"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .builtin_catalog import canonical_model_id, gateway_aliases, merge_model_metadata

_DIMENSIONS = re.compile(r"([1-9][0-9]{0,5})x([1-9][0-9]{0,5})", re.I)
_RATIO = re.compile(r"([1-9][0-9]{0,2}):([1-9][0-9]{0,2})")
_H3 = {"minimax-h3-image", "minimax-h3-image-highspeed"}
_FOUNDRY_EDIT = {"mai-image-2.7", "mai-image-2.7-flash"}
_GPT_CUSTOM = {"gpt-image-2", "gpt-image-2.5", "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
               "gpt-image-2.6-flare", "gpt-image-2.6-sunburst"}
_ALPHA = {"png", "webp"}
_LABELS = {"low": "低", "medium": "中", "high": "高", "xhigh": "超高", "max": "最高",
           "auto": "自动", "opaque": "不透明", "transparent": "透明", "jpeg": "JPEG",
           "jpg": "JPG", "png": "PNG", "webp": "WebP"}
_OPTION_VALUES = {
    "resolution": ("1K", "2K", "4K"),
    "ratio": ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "9:21", "3:1", "1:3"),
    "quality": ("low", "medium", "high"), "n": (1, 2, 3, 4),
    "background": ("opaque", "transparent"), "output_format": ("png", "jpeg", "webp"),
}
# OpenAI custom sizes use multiples of 16. MiniMax's area levels have different semantics.
_OPENAI_SIZE = {
    "1K": {"1:1": (1024, 1024), "16:9": (1280, 720), "4:3": (1024, 768),
           "3:2": (1536, 1024), "21:9": (1344, 576), "3:1": (1440, 480)},
    "2K": {"1:1": (2048, 2048), "16:9": (2048, 1152), "4:3": (2048, 1536),
           "3:2": (1920, 1280), "21:9": (2016, 864), "3:1": (2016, 672)},
    "4K": {"1:1": (2880, 2880), "16:9": (3840, 2160), "4:3": (3328, 2496), "3:2": (3456, 2304),
           "21:9": (3696, 1584), "3:1": (3840, 1280)},
}
_MINIMAX_SIZE = {
    "2K": {"1:1": (2048, 2048), "4:3": (2368, 1760), "16:9": (2720, 1536), "3:1": (3552, 1184)},
    "4K": {"1:1": (4096, 4096), "4:3": (4736, 3552), "16:9": (5472, 3072), "3:1": (7104, 2368)},
}
_MINIMAX_AREA_EDGE = {"1K": 1024, "2K": 2048, "4K": 4096}
_MINIMAX_FORMATS = {"png", "jpeg", "jpg", "webp"}


def _default(value):
    return value is None or value == "default"


def _choices(declaration):
    if isinstance(declaration, dict):
        declaration = declaration.get("values", declaration.get("enum"))
    return declaration if isinstance(declaration, (list, tuple)) else None


def _match(declaration, value):
    values = _choices(declaration)
    if values is not None:
        return any(type(value) is type(item) and value == item for item in values)
    if type(declaration) is bool:
        return declaration
    if isinstance(declaration, dict):
        low, high = declaration.get("min"), declaration.get("max")
        if (low is not None or high is not None) and all(
            bound is None or type(bound) in (int, float) for bound in (low, high)
        ):
            return type(value) in (int, float) and (low is None or value >= low) and (high is None or value <= high)
    return None


def _caps(gateway, operation):
    capabilities = gateway.get("capabilities")
    if not isinstance(capabilities, dict):
        return {}
    specific = capabilities.get(operation)
    return {**capabilities, **specific} if isinstance(specific, dict) else capabilities


def _minimax_endpoint(endpoint):
    if not isinstance(endpoint, str):
        return False
    try:
        url = urlsplit(endpoint)
        return (url.scheme == "https" and url.hostname == "api.minimax.io"
                and url.port in (None, 443) and url.path.rstrip("/") == "/v1"
                and url.username is None and url.password is None and not (url.query or url.fragment))
    except ValueError:
        return False


def _pair(pattern, value):
    match = pattern.fullmatch(value) if isinstance(value, str) else None
    return tuple(map(int, match.groups())) if match else None


def _size_from_table(table, resolution, ratio):
    widths = table.get(resolution, {})
    if ratio in widths:
        return widths[ratio]
    reverse = ":".join(reversed(ratio.split(":")))
    return widths[reverse][::-1] if reverse in widths else None


def _ratio_valid(ratio):
    pair = _pair(_RATIO, ratio)
    return bool(pair and max(pair) <= 3 * min(pair))


def _geometry_size(model, resolution, ratio):
    if model in _H3:
        # 精确像素只显示已有的官方面积档示例；其余使用已知的标准尺寸。
        return (_size_from_table(_MINIMAX_SIZE, resolution, ratio)
                or (_size_from_table(_OPENAI_SIZE, resolution, ratio) if resolution == "1K" else None))
    return _size_from_table(_OPENAI_SIZE, resolution, ratio)


def _size_valid(model, size):
    if size == "auto":
        return True
    pair = _pair(_DIMENSIONS, size)
    if not pair:
        return False
    width, height = pair
    area = width * height
    if model in _GPT_CUSTOM:
        return (not (width % 16 or height % 16) and max(pair) <= 3840 and max(pair) <= 3 * min(pair)
                and 655_360 <= area <= 8_294_400)
    if model in _H3:
        return max(pair) <= 3 * min(pair) and 655_360 <= area <= 20_000_000
    return True


def _format(value):
    if isinstance(value, str):
        name = value.lower().removeprefix("image/")
        return "jpeg" if name == "jpg" else name
    return None


def _known_official(model, metadata, field, value):
    if model in _GPT_CUSTOM:
        if field == "quality" and value in ("low", "medium", "high", "auto"):
            return True
        if field == "quality" and value in ("xhigh", "max") and model not in {"gpt-image-2"}:
            return True
        if field in ("size", "image_size"):
            return _size_valid(model, value)
    if model in _H3:
        if field in ("size", "image_size"):
            return _size_valid(model, value)
        if field == "area":
            return value in _MINIMAX_AREA_EDGE
        if field == "aspect_ratio":
            return _ratio_valid(value)
        if field in ("n", "num_images"):
            return type(value) is int and 1 <= value <= 10
        if field == "output_format":
            return value in _MINIMAX_FORMATS
        if field == "response_format":
            return value == "b64_json"
    return _match(metadata.get(field), value) is True


def adapt_parameters(model_id: str, selection: dict, gateway_row: dict | None, *, operation: str = "edit",
                     inherit_single: bool = False) -> dict:
    """返回候选请求参数、像素和本地检查；显式的 unknown 参数需通过单图试跑。"""
    chosen = dict(selection or {})
    gateway = gateway_row if isinstance(gateway_row, dict) else {}
    caps = _caps(gateway, operation)
    model = canonical_model_id(model_id.casefold())
    metadata = merge_model_metadata(model, None)["parameters"]
    aliases = gateway_aliases()
    route_names = (model_id, gateway.get("route_alias"), gateway.get("id"))
    rejects_transparent = any(aliases.get(name.casefold(), {}).get("status") == "route_rejects_transparent"
                              for name in route_names if isinstance(name, str))
    native_endpoint = model in _H3 and _minimax_endpoint(gateway.get("endpoint"))
    native = model in _H3 and (native_endpoint or gateway.get("parameter_protocol") == "minimax-native")
    has_area_protocol = model in _H3 and (native or {"area", "aspect_ratio"} <= caps.keys())
    legacy_size = model in _H3 and not has_area_protocol and "image_size" in caps and "size" not in caps
    legacy_count = model in _H3 and not native and "num_images" in caps and "n" not in caps
    operations = _match(caps.get("operations"), operation)
    rows = {}
    payload = {}
    participants = {}

    def field(name, wire, value, *, reason=None, omitted=False):
        declaration = caps.get(wire)
        if omitted:
            state = "omitted"
        else:
            known = _known_official(model, metadata, wire, value)
            match = _match(declaration, value)
            if reason is None and operations is False:
                reason = "当前网关不支持此操作"
            if reason is None and match is False:
                reason = "当前网关不接受此参数"
            if reason is None and model in _FOUNDRY_EDIT and operation == "edit" and match is not True:
                reason = ("编辑接口固定返回 PNG，不接收格式设置" if wire == "output_format"
                          else "官方编辑接口未列出此请求字段")
            if reason is None and native and wire in {"quality", "background"}:
                reason = "MiniMax 官方接口不接受此请求字段"
            if reason is None and native and wire == "output_format" and not known:
                reason = "MiniMax 官方接口仅支持 PNG、JPEG 或 WebP"
            if reason:
                state = "conflict"
            else:
                state = "supported" if match is True or (native_endpoint and known) else "unknown"
                if state == "unknown":
                    reason = ("官方支持 · 当前网关未验证" if known else "当前网关未声明此参数")
            if state in {"supported", "unknown"}:
                payload[wire] = value
                participants.setdefault(wire, []).append(name)
        rows[name] = {"field": name, "wire_field": wire, "state": state, "value": value, "declared": declaration}
        if reason:
            rows[name]["reason"] = reason

    def conflict(wires, reason):
        for wire in wires:
            payload.pop(wire, None)
            for name in participants.get(wire, ()):
                rows[name].update(state="conflict", reason=reason)

    resolution = chosen.get("resolution")
    ratio = chosen.get("ratio")
    exact = chosen.get("size")
    resolution_explicit, ratio_explicit = not _default(resolution), not _default(ratio)
    pixels = None
    size_key = "image_size" if legacy_size else "size"

    if not _default(exact):
        known = _size_valid(model, exact)
        declared_token = isinstance(exact, str) and _match(_choices(caps.get(size_key)), exact) is True
        reason = None if known or (declared_token and not native) else "当前接口不支持此像素尺寸"
        if resolution_explicit or ratio_explicit:
            reason = "精确尺寸不能与清晰度或比例同时设置"
        field("resolution", size_key, exact, reason=reason)
        field("ratio", size_key, ratio, reason=reason, omitted=not ratio_explicit)
        pixels = _pair(_DIMENSIONS, exact)
    elif has_area_protocol:
        field("resolution", "area", resolution, omitted=not resolution_explicit,
              reason="官方接口未提供此清晰度档位" if resolution_explicit and resolution not in ("1K", "2K", "4K") else None)
        field("ratio", "aspect_ratio", ratio, omitted=not ratio_explicit,
              reason="比例超出接口支持范围" if ratio_explicit and not _ratio_valid(ratio) else None)
        if resolution_explicit and ratio_explicit and isinstance(resolution, str) and _ratio_valid(ratio):
            pixels = _size_from_table(_MINIMAX_SIZE, resolution, ratio)
    else:
        reason = None
        wire_size = None
        if resolution_explicit or ratio_explicit:
            if not isinstance(resolution, str) and resolution_explicit:
                reason = "清晰度无效"
            elif ratio_explicit and not _ratio_valid(ratio):
                reason = "比例超出接口支持范围"
            else:
                pixels = _geometry_size(model, resolution if resolution_explicit else "1K", ratio if ratio_explicit else "1:1")
                if pixels:
                    wire_size = "x".join(map(str, pixels))
                else:
                    reason = "此清晰度与比例没有可发送的精确尺寸"
        field("resolution", size_key, wire_size, reason=reason, omitted=not resolution_explicit)
        if legacy_size and "aspect_ratio" in caps:
            field("ratio", "aspect_ratio", ratio, reason=reason, omitted=not ratio_explicit)
        else:
            field("ratio", size_key, wire_size, reason=reason, omitted=not ratio_explicit)

    for name in ("quality", "n", "background", "output_format"):
        value = chosen.get(name)
        omitted = _default(value)
        if (name == "n" and inherit_single and value == 1 and model in _FOUNDRY_EDIT
                and operation == "edit" and "n" not in caps):
            # 该编辑路由默认回一张，且没有声明可显式传入 n。
            omitted = True
        reason = None
        if not omitted:
            if name == "n" and (type(value) is not int or not 1 <= value <= 10):
                reason = "每图张数必须为 1–10"
            elif name != "n" and (not isinstance(value, str) or not value.strip()):
                reason = "参数值无效"
            elif name == "background":
                if value not in ("opaque", "transparent"):
                    reason = "背景只能设为不透明、透明或网关默认"
                elif value == "transparent" and rejects_transparent:
                    reason = "当前路由拒绝透明参数"
                elif value == "transparent" and model in _H3:
                    reason = "MiniMax 官方接口不支持透明背景"
        field(name, "num_images" if name == "n" and legacy_count else name, value,
              reason=reason, omitted=omitted)

    if chosen.get("background") == "transparent":
        explicit = _format(chosen.get("output_format"))
        if explicit and explicit not in _ALPHA:
            conflict(("background", "output_format"), "透明背景需要 PNG 或 WebP")
        else:
            formats = [_choices(caps.get(key)) for key in ("output_format", "transparent_formats")]
            alpha = _ALPHA.intersection(*({_format(v) for v in values} for values in formats if values is not None))
            if caps.get("transparent_formats") is False or not alpha or (explicit and explicit not in alpha):
                conflict(("background", "output_format"), "当前网关没有兼容的透明格式")

    restrictions = caps.get("restrictions")
    if isinstance(restrictions, list):
        effective = {"n": 1, **payload}
        for restriction in restrictions:
            if not isinstance(restriction, dict):
                continue
            when, allow = restriction.get("when"), restriction.get("allow")
            if not isinstance(when, dict) or not isinstance(allow, dict):
                continue
            if all(wire in effective and effective[wire] == value for wire, value in when.items()):
                denied = [wire for wire, declaration in allow.items()
                          if wire in effective and _match(declaration, effective[wire]) is False]
                if denied:
                    conflict((*when, *denied), "当前网关不接受此参数组合")

    if native_endpoint:
        field("response_format", "response_format", "b64_json")
        dimensions = _pair(_DIMENSIONS, payload.get("size"))
        edge = _MINIMAX_AREA_EDGE[payload.get("area", "4K")]
        area = dimensions[0] * dimensions[1] if dimensions else edge * edge
        output_format = payload.get("output_format", "jpeg")
        limit = 20_000_000 if output_format == "png" else 80_000_000
        if payload.get("response_format") == "b64_json" and area * payload.get("n", 1) > limit:
            conflict(("size", "area", "aspect_ratio", "n", "output_format"),
                     "当前尺寸与张数超过 MiniMax 内联回图像素限制")
    return {"params": payload, "display": {"resolution": resolution, "ratio": ratio,
                                           "pixels": "×".join(map(str, pixels)) if pixels else None},
            "checks": list(rows.values()), "omitted": [name for name, row in rows.items() if row["state"] == "omitted"]}


def parameter_status(model_id: str, selection: dict, gateway_row: dict | None, *, operation: str = "edit") -> list[dict]:
    return adapt_parameters(model_id, selection, gateway_row, operation=operation)["checks"]


def selection_options(model_id: str, selection: dict, gateway_row: dict | None, *, operation: str = "edit") -> dict:
    """用同一套组装逻辑计算每个按钮的状态和像素。"""
    chosen = dict(selection or {})
    gateway = gateway_row if isinstance(gateway_row, dict) else {}
    caps = _caps(gateway, operation)
    model = canonical_model_id(model_id.casefold())
    official = merge_model_metadata(model, None)["parameters"]
    options = {}
    for group, common in _OPTION_VALUES.items():
        values = list(common)
        if group == "quality" and model in _GPT_CUSTOM and model != "gpt-image-2":
            values.extend(("xhigh", "max"))
        wire = {"ratio": "aspect_ratio", "resolution": "area"}.get(group, group)
        declarations = (*(_choices(official.get(group)) or ()), *(_choices(caps.get(wire)) or ()))
        if group == "n":
            values.extend(number for number in range(1, 11) if _match(caps.get("n") or official.get("n"), number) is True)
        values.extend(value for value in declarations if
                      (type(value) is int and 1 <= value <= 10 if group == "n"
                       else isinstance(value, str) and value and not _default(value)))
        selected = chosen.get(group)
        if not _default(selected) and isinstance(selected, (str, int)):
            values.append(selected)
        options[group] = []
        for value in (None, *dict.fromkeys(values)):
            candidate = {**chosen, group: value}
            if group in ("resolution", "ratio") and value is not None:
                candidate.pop("size", None)
            adapted = adapt_parameters(model_id, candidate, gateway, operation=operation)
            row = next(row for row in adapted["checks"] if row["field"] == group)
            options[group].append({"value": value, "state": "omitted" if value is None else row["state"],
                                   "reason": None if value is None else row.get("reason"),
                                   "label": "网关默认" if value is None else _LABELS.get(value, str(value)),
                                   "pixels": adapted["display"]["pixels"] if group in ("resolution", "ratio") else None})
    return options
