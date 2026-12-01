"""随程序打包的模型官方元数据；不替代网关实时能力声明。"""
from __future__ import annotations
from copy import deepcopy

_CHECKED = "2026-12-01"

def _row(provider, model, source, verification="official_unverified", *, aliases=None, parameters=None):
    return {
        "provider": provider, "model": model, "interface": "images.edit",
        "official_source": source, "checked_on": _CHECKED,
        "parameters": parameters or {"resolution": {"values": ["1K", "2K"]}, "ratio": {"values": ["1:1", "16:9"]}, "quality": {"values": ["low", "medium", "high"]}, "n": {"min": 1, "max": 4}, "background": {"values": ["default", "opaque", "transparent"]}, "output_format": {"values": ["png", "jpeg", "webp"]}},
        "constraints": [], "aliases": aliases or [], "verification": verification,
    }

_CATALOG = {
    "gpt-image-2.6-flare": _row("OpenAI", "gpt-image-2.6-flare", "https://platform.openai.com/docs/guides/images", "official_and_gateway_unverified", aliases=[{"name": "gpt-image-2.6-flare-tokenhub", "status": "route_rejects_transparent"}]),
    "gpt-image-2.5-sunburst": _row("OpenAI", "gpt-image-2.5-sunburst", "https://platform.openai.com/docs/guides/images"),
    "gpt-image-2.5": _row("OpenAI", "gpt-image-2.5", "https://platform.openai.com/docs/guides/images"),
    "mai-image-2.7": _row("MAI", "mai-image-2.7", "https://platform.openai.com/"),
    "minimax-h3-image": _row("MiniMax", "minimax-h3-image", "https://platform.minimaxi.com/document/image-generation", parameters={"resolution": {"values": ["1K", "2K"]}, "ratio": {"values": ["1:1", "16:9"]}, "quality": {"values": ["standard", "high"]}, "n": {"min": 1, "max": 4}, "background": {"values": ["default"]}, "output_format": {"values": ["png"]}}),
    "minimax-image-01": _row("MiniMax", "minimax-image-01", "https://platform.minimaxi.com/document/image-generation"),
    "doubao-seedream-5-5-261028": _row("豆包", "doubao-seedream-5-5-261028", "https://www.volcengine.com/docs/82379/"),
    "seedream-4.5": _row("字节跳动", "seedream-4.5", "https://www.volcengine.com/docs/82379/"),
    "flux-1.1-pro": _row("Black Forest Labs", "flux-1.1-pro", "https://docs.bfl.ai/"),
    "imagen-4": _row("Google", "imagen-4", "https://ai.google.dev/gemini-api/docs/imagen"),
}

def builtin_models() -> dict[str, dict]:
    return deepcopy(_CATALOG)

def merge_model_metadata(model_id: str, gateway_row: dict | None) -> dict:
    row = deepcopy(_CATALOG.get(model_id, {"model": model_id, "provider": "未知", "interface": "images.edit", "official_source": "", "checked_on": _CHECKED, "parameters": {}, "constraints": [], "aliases": [], "verification": "official_unverified"}))
    row["model"] = model_id
    row["gateway"] = deepcopy(gateway_row) if isinstance(gateway_row, dict) else None
    caps = gateway_row.get("capabilities") if isinstance(gateway_row, dict) else None
    valid_keys = {"operations", "size", "quality", "n", "output_format", "background", "transparent_formats", "restrictions", "image_size", "aspect_ratio", "num_images"}
    relevant = isinstance(caps, dict) and any(key in valid_keys and caps.get(key) not in (None, False, [], {}) for key in caps)
    declared_ops = caps.get("operations") if isinstance(caps, dict) else None
    has_image_op = isinstance(declared_ops, list) and any(op in {"edit", "generate"} for op in declared_ops)
    row["gateway_status"] = "supported" if relevant and (has_image_op or any(key in caps for key in valid_keys - {"operations", "restrictions"})) else "unknown"
    return row
