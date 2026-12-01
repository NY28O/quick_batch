"""将统一 UI 参数转换为网关实时声明允许的接口字段。"""
from __future__ import annotations
from .builtin_catalog import merge_model_metadata

_FIELDS = ("resolution", "ratio", "quality", "n", "background", "output_format")

def _value(decl):
    if isinstance(decl, dict): return decl.get("values", decl.get("enum"))
    return decl if isinstance(decl, list) else None

def _supports(caps, key, value):
    if not isinstance(caps, dict) or key not in caps: return None
    decl = caps[key]
    vals = _value(decl)
    if vals is not None: return value in vals
    if isinstance(decl, dict):
        return (isinstance(value, int) and (decl.get("min") is None or value >= decl["min"]) and (decl.get("max") is None or value <= decl["max"]))
    return bool(decl) if isinstance(decl, bool) else None

def _size(resolution, ratio):
    table = {("1K", "1:1"): "1024x1024", ("1K", "16:9"): "1024x576", ("2K", "1:1"): "2048x2048", ("2K", "16:9"): "1536x864"}
    return table.get((resolution, ratio))

def _mapping(model_id, selection):
    resolution, ratio = selection.get("resolution"), selection.get("ratio")
    size = _size(resolution, ratio)
    if model_id.startswith("minimax"):
        return {"image_size": size, "aspect_ratio": ratio, "quality": selection.get("quality"), "num_images": selection.get("n"), "background": selection.get("background"), "output_format": selection.get("output_format")}
    return {"size": size, "quality": selection.get("quality"), "n": selection.get("n"), "background": selection.get("background"), "output_format": selection.get("output_format")}

def parameter_status(model_id: str, selection: dict, gateway_row: dict | None) -> list[dict]:
    caps = gateway_row.get("capabilities") if isinstance(gateway_row, dict) else None
    target = {"resolution": "image_size" if model_id.startswith("minimax") else "size", "ratio": "aspect_ratio" if model_id.startswith("minimax") else "size", "quality": "quality", "n": "num_images" if model_id.startswith("minimax") else "n", "background": "background", "output_format": "output_format"}
    rows = []
    for field in _FIELDS:
        value = selection.get(field)
        if value in (None, "default"): rows.append({"field": field, "state": "omitted", "value": value}); continue
        key = target[field]
        if field == "resolution": value = _size(selection.get("resolution"), selection.get("ratio"))
        elif field == "ratio" and not model_id.startswith("minimax"): continue
        state = _supports(caps, key, value)
        if field == "background" and value == "transparent" and isinstance(gateway_row, dict) and gateway_row.get("route_alias", "").endswith("tokenhub") and "flare" in model_id:
            state, reason = False, "route_rejects_transparent"
        else: reason = "gateway_undeclared" if state is None else None
        rows.append({"field": field, "state": "supported" if state is True else "conflict" if state is False else "unknown", "value": value, **({"reason": reason} if reason else {})})
    return rows

def adapt_parameters(model_id: str, selection: dict, gateway_row: dict | None) -> dict:
    selection = dict(selection or {})
    statuses = parameter_status(model_id, selection, gateway_row)
    status_by_field = {row["field"]: row for row in statuses}
    mapped = _mapping(model_id, selection)
    params = {"model": model_id}
    for field, value in mapped.items():
        if value in (None, "default"): continue
        target = field
        source = next((f for f, t in (("resolution", "image_size" if model_id.startswith("minimax") else "size"), ("ratio", "aspect_ratio"), ("quality", "quality"), ("n", "num_images" if model_id.startswith("minimax") else "n"), ("background", "background"), ("output_format", "output_format")) if t == field), field)
        row = status_by_field.get(source)
        if row and row["state"] == "supported": params[target] = value
    omitted = [field for field in _FIELDS if field not in params and selection.get(field) in (None, "default")]
    checks = statuses
    pixels = _size(selection.get("resolution"), selection.get("ratio"))
    display = {"resolution": selection.get("resolution"), "ratio": selection.get("ratio"), "pixels": pixels.replace("x", "×") if pixels else None}
    return {"params": params, "display": display, "checks": checks, "omitted": omitted}
