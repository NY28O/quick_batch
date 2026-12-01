"""随程序打包的模型官方元数据。

目录只提供供应商文档、字段映射和显示约束；当前网关的实时声明仍然是
“能否直接提交”的权威依据。资料不完整的条目保留在目录中，并显式标记
``official_unverified``，不会因此把字段当成已验证能力。
"""
from __future__ import annotations

from copy import deepcopy

_CHECKED = "2026-12-01"


def _row(provider: str, model: str, source: str, verification: str = "official_unverified", *,
         interface: str = "images.edit", aliases: list[dict] | None = None,
         parameters: dict | None = None, constraints: list[dict] | None = None) -> dict:
    return {
        "provider": provider, "model": model, "interface": interface,
        "official_source": source, "checked_on": _CHECKED,
        "parameters": parameters or {}, "constraints": constraints or [],
        "aliases": aliases or [], "verification": verification,
    }


_OPENAI_PARAMETERS = {
    "resolution": {"values": ["1K", "2K"]},
    "ratio": {"values": ["1:1", "16:9"]},
    "quality": {"values": ["low", "medium", "high"]},
    "n": {"min": 1, "max": 4},
    "background": {"values": ["default", "opaque", "transparent"]},
    "output_format": {"values": ["png", "jpeg", "webp"]},
}
_MINIMAX_PARAMETERS = {
    "resolution": {"values": ["1K", "2K"]},
    "ratio": {"values": ["1:1", "16:9"]},
    "n": {"min": 1, "max": 4},
    "output_format": {"values": ["png", "jpeg", "webp"]},
    "background": {"values": ["default"]},
}


# 首批十个条目。资料暂不完整的模型也录入，但只使用官方来源做显示和
# 人工核对提示，不把这些字段自动升级为网关可发送能力。
_CATALOG = {
    "gpt-image-2.6-flare": _row(
        "OpenAI", "gpt-image-2.6-flare",
        "https://developers.openai.com/api/docs/models/gpt-image-2.6-flare",
        "official_and_gateway_unverified",
        aliases=[{"name": "gpt-image-2.6-flare-tokenhub", "status": "route_rejects_transparent", "reason": "当前路由拒绝透明参数"}],
        parameters=deepcopy(_OPENAI_PARAMETERS),
        constraints=[{"when": {"background": "transparent"}, "require": {"output_format": ["png", "webp"]}}],
    ),
    "gpt-image-2.6-sunburst": _row(
        "OpenAI", "gpt-image-2.6-sunburst",
        # 清单只给出这一份 GPT-Image 2.6 官方模型页；Sunburst 路由本身仍标记未验证。
        "https://developers.openai.com/api/docs/models/gpt-image-2.6-flare",
        "official_and_gateway_unverified",
        aliases=[{"name": "gpt-image-2.6-sunburst-tokenhub", "status": "unverified"}],
        parameters=deepcopy(_OPENAI_PARAMETERS),
        constraints=[{"when": {"background": "transparent"}, "require": {"output_format": ["png", "webp"]}}],
    ),
    "mai-image-2.7": _row(
        "Microsoft", "mai-image-2.7",
        "https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-mai-image?tabs=python&view=foundry",
        "official_unverified",
        parameters={"output_format": {"values": ["png"]}, "background": {"values": ["default"]}},
    ),
    "mai-image-2.7-flash": _row(
        "Microsoft", "mai-image-2.7-flash",
        "https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-mai-image?tabs=python&view=foundry",
        "official_unverified",
        parameters={"output_format": {"values": ["png"]}, "background": {"values": ["default"]}},
    ),
    "minimax-h3-image": _row(
        "MiniMax", "minimax-h3-image",
        "https://platform.minimax.io/docs/guides/image-generation",
        "official_and_gateway_unverified",
        parameters=deepcopy(_MINIMAX_PARAMETERS),
        constraints=[{"when": {"background": "transparent"}, "forbid": True}],
    ),
    "minimax-h3-image-highspeed": _row(
        "MiniMax", "minimax-h3-image-highspeed",
        "https://platform.minimax.io/docs/guides/image-generation",
        "official_unverified",
        parameters=deepcopy(_MINIMAX_PARAMETERS),
        constraints=[{"when": {"background": "transparent"}, "forbid": True}],
    ),
    "gpt-image-2.5": _row(
        "OpenAI", "gpt-image-2.5",
        "https://developers.openai.com/api/docs/models/gpt-image-2.5",
        "official_unverified", parameters=deepcopy(_OPENAI_PARAMETERS),
    ),
    "doubao-seedream-5-5-261028": _row(
        "火山引擎", "doubao-seedream-5-5-261028",
        "https://www.volcengine.com/docs/82379/", "official_unverified",
    ),
    "flux-1.1-pro": _row(
        "Black Forest Labs", "flux-1.1-pro", "https://docs.bfl.ai/", "official_unverified",
    ),
    "imagen-4": _row(
        "Google", "imagen-4", "https://ai.google.dev/gemini-api/docs/imagen", "official_unverified",
    ),
}


# 别名单独保留，避免把“模型身份”和“当前网关路由”混成一条记录。
_GATEWAY_ALIASES = {
    alias["name"]: {"model": model_id, **{key: value for key, value in alias.items() if key != "name"}}
    for model_id, row in _CATALOG.items() for alias in row.get("aliases", [])
}


def builtin_models() -> dict[str, dict]:
    """返回可安全修改的内置目录副本。"""
    return deepcopy(_CATALOG)


def gateway_aliases() -> dict[str, dict]:
    """返回独立的网关别名表。"""
    return deepcopy(_GATEWAY_ALIASES)


def canonical_model_id(model_id: str) -> str:
    """把已知网关别名归一到内置模型 ID。"""
    return _GATEWAY_ALIASES.get(model_id, {}).get("model", model_id)


def merge_model_metadata(model_id: str, gateway_row: dict | None) -> dict:
    """合并内置官方元数据与本次网关返回。

    网关声明保持实时权威；缺少声明时仅返回 ``unknown``，不从内置目录
    推断为已支持。
    """
    canonical_id = canonical_model_id(model_id)
    row = deepcopy(_CATALOG.get(canonical_id, {
        "model": canonical_id, "provider": "未知", "interface": "images.edit",
        "official_source": "", "checked_on": _CHECKED, "parameters": {},
        "constraints": [], "aliases": [], "verification": "official_unverified",
    }))
    row["model"] = model_id
    row["canonical_model"] = canonical_id
    row["gateway"] = deepcopy(gateway_row) if isinstance(gateway_row, dict) else None
    caps = gateway_row.get("capabilities") if isinstance(gateway_row, dict) else None
    valid_keys = {"operations", "size", "quality", "n", "output_format", "background",
                  "transparent_formats", "restrictions", "image_size", "aspect_ratio",
                  "num_images", "area"}
    relevant = isinstance(caps, dict) and any(
        key in valid_keys and caps.get(key) not in (None, False, [], {}) for key in caps
    )
    declared_ops = caps.get("operations") if isinstance(caps, dict) else None
    if isinstance(declared_ops, dict):
        declared_ops = declared_ops.get("values", declared_ops.get("enum"))
    has_non_image_ops = isinstance(declared_ops, (list, tuple, set)) and bool(declared_ops) and not any(
        op in {"edit", "generate"} for op in declared_ops
    )
    has_image_op = isinstance(declared_ops, (list, tuple, set)) and any(
        op in {"edit", "generate"} for op in declared_ops
    )
    row["gateway_status"] = "supported" if relevant and (
        not has_non_image_ops and (has_image_op or any(
            key in caps for key in valid_keys - {"operations", "restrictions"}
        ))
    ) else "unknown"
    return row
