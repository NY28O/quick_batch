"""将统一 UI 参数转换为模型/网关实际接口字段。"""
from __future__ import annotations

from .builtin_catalog import canonical_model_id, merge_model_metadata

_FIELDS = ("resolution", "ratio", "quality", "n", "background", "output_format")
_DEFAULTS = {None, "default"}


def _value(decl):
    if isinstance(decl, dict): return decl.get("values", decl.get("enum"))
    return decl if isinstance(decl, (list, tuple, set)) else None


def _supports(caps, key, value):
    if not isinstance(caps, dict) or key not in caps: return None
    decl = caps[key]
    vals = _value(decl)
    if vals is not None: return value in vals
    if isinstance(decl, dict):
        low, high = decl.get("min"), decl.get("max")
        return (isinstance(value, int) and (low is None or value >= low)
                and (high is None or value <= high))
    return bool(decl) if isinstance(decl, bool) else None


def _size(resolution, ratio):
    table = {
        ("1K", "1:1"): "1024x1024", ("1K", "16:9"): "1024x576",
        ("2K", "1:1"): "2048x2048", ("2K", "16:9"): "2048x1152",
    }
    return table.get((resolution, ratio))


def _mapping(model_id, selection):
    canonical = canonical_model_id(model_id)
    size = _size(selection.get("resolution"), selection.get("ratio"))
    if canonical.startswith("minimax"):
        return {"image_size": size, "aspect_ratio": selection.get("ratio"),
                "quality": selection.get("quality"), "num_images": selection.get("n"),
                "background": selection.get("background"), "output_format": selection.get("output_format")}
    return {"size": size, "quality": selection.get("quality"), "n": selection.get("n"),
            "background": selection.get("background"), "output_format": selection.get("output_format")}


def _targets(model_id):
    if canonical_model_id(model_id).startswith("minimax"):
        return {"resolution": "image_size", "ratio": "aspect_ratio", "quality": "quality",
                "n": "num_images", "background": "background", "output_format": "output_format"}
    return {"resolution": "size", "ratio": "size", "quality": "quality", "n": "n",
            "background": "background", "output_format": "output_format"}


def _route_alias(gateway_row):
    if not isinstance(gateway_row, dict): return ""
    return str(gateway_row.get("route_alias") or gateway_row.get("alias") or gateway_row.get("id") or "")


def _catalog_parameter(model_id, field):
    return merge_model_metadata(model_id, None).get("parameters", {}).get(field)


def parameter_status(model_id: str, selection: dict, gateway_row: dict | None, *, operation: str = "edit") -> list[dict]:
    """返回字段级状态；未声明但有官方字段映射的选择为 ``unknown``。"""
    selection = dict(selection or {})
    caps = gateway_row.get("capabilities") if isinstance(gateway_row, dict) else None
    targets = _targets(model_id)
    # 网关行通常会带 route_alias/id；单元测试和离线目录检查也允许只传别名模型 ID。
    alias = _route_alias(gateway_row) or str(model_id)
    rows = []
    canonical = canonical_model_id(model_id)
    for field in _FIELDS:
        selected = selection.get(field)
        target = targets[field]
        if selected in _DEFAULTS:
            rows.append({"field": field, "wire_field": target, "state": "omitted", "value": selected})
            continue
        value = _size(selection.get("resolution"), selection.get("ratio")) if field == "resolution" else selected
        if field == "ratio" and not canonical.startswith("minimax"):
            continue
        declared = caps.get(target) if isinstance(caps, dict) else None
        match = _supports(caps, target, value)
        reason = None
        if field == "background" and selected == "transparent":
            if "flare" in canonical and alias.lower().endswith("tokenhub"):
                match, reason = False, "当前路由拒绝透明参数"
            elif canonical.startswith("minimax"):
                # MiniMax 官方接口明确不支持透明背景；即使网关误报字段，
                # 也不能把它升级为可发送能力。
                match, reason = False, "官方不支持透明背景"
        if match is None:
            reason = "官方支持 · 当前网关未验证" if _catalog_parameter(model_id, field) else "当前网关未声明此字段"
        elif match is False and reason is None:
            reason = "当前网关不接受此参数"
        rows.append({"field": field, "wire_field": target, "value": value, "declared": declared,
                     "state": "supported" if match is True else "conflict" if match is False else "unknown",
                     **({"reason": reason} if reason else {})})

    entry = merge_model_metadata(model_id, None)
    for constraint in entry.get("constraints", []):
        when = constraint.get("when") if isinstance(constraint, dict) else None
        if not isinstance(when, dict) or not all(selection.get(key) == value for key, value in when.items()): continue
        if constraint.get("forbid"):
            rows.append({"field": "constraint", "wire_field": None, "state": "conflict", "reason": "官方不支持此参数组合"})
        required = constraint.get("require")
        if isinstance(required, dict):
            for field, allowed in required.items():
                if selection.get(field) not in allowed:
                    rows.append({"field": "constraint", "wire_field": field, "state": "conflict",
                                 "reason": f"透明背景需要 {field} 为 {', '.join(map(str, allowed))}"})
    return rows


def adapt_parameters(model_id: str, selection: dict, gateway_row: dict | None, *, operation: str = "edit") -> dict:
    """返回候选请求字段、显示信息、字段检查和省略字段。"""
    selection = dict(selection or {})
    statuses = parameter_status(model_id, selection, gateway_row, operation=operation)
    status_by_field = {row["field"]: row for row in statuses}
    mapped, targets = _mapping(model_id, selection), _targets(model_id)
    params = {}
    for source, target in targets.items():
        value = mapped.get(target)
        if value in _DEFAULTS: continue
        row = status_by_field.get(source)
        if row and row["state"] in {"supported", "unknown"}: params[target] = value
    omitted = [field for field in _FIELDS if selection.get(field) in _DEFAULTS]
    pixels = _size(selection.get("resolution"), selection.get("ratio"))
    return {"params": params,
            "display": {"resolution": selection.get("resolution"), "ratio": selection.get("ratio"),
                        "pixels": pixels.replace("x", "×") if pixels else None},
            "checks": statuses, "omitted": omitted}
