"""网关模型目录、能力对照和透明背景试跑。"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import io
import json
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler

from PIL import Image

from . import provider
from .manifest import canonical, valid_int


@dataclass(frozen=True)
class Catalog:
    models: dict[str, dict]
    max_concurrency: int | None = None
    source: str = "gateway"
    route_alias: str | None = None
    route_config_identity: str | None = None
    image_selection: tuple[str, str, str] | None = None


def _json(body: bytes):
    try:
        return json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("网关返回的 JSON 无效") from exc


def _operation_capabilities(row, operation):
    capabilities = row.get("capabilities")
    if isinstance(capabilities, dict):
        specific = capabilities.get(operation)
        if isinstance(specific, dict):
            return {**capabilities, **specific}
    return capabilities


def _operation_match(row, name):
    capabilities = _operation_capabilities(row, name)
    return _match(capabilities.get("operations"), name) if isinstance(capabilities, dict) else None


def supports_operation(catalog: Catalog, model: str, name: str) -> bool | None:
    row = catalog.models.get(model)
    return _operation_match(row, name) if row is not None else False


def _model_rows(payload, *, include_non_image=False):
    rows = payload.get("data") if isinstance(payload, dict) else None
    if rows is None and isinstance(payload, dict):
        rows = payload.get("models")
    if not isinstance(rows, list):
        raise ValueError("模型列表格式无效")
    models = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            continue
        model_id = row["id"]
        if not include_non_image and all(_operation_match(row, name) is False for name in ("edit", "generate")):
            continue
        models.setdefault(model_id, row)
    return models


_CODEX_IMAGE_FAMILY = re.compile(
    r"(?:gpt-image-|mai-image-|minimax-h[0-9]+-image(?:-|$)|doubao-seedream-)", re.IGNORECASE,
)
_CODEX_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CODEX_CONFIG_LIMIT = 8 * 1024 * 1024
_CODEX_GATEWAY_PATH = "/gw/codex/v1"


def is_local_codex_gateway(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        return (url.scheme in {"http", "https"} and url.hostname in {"localhost", "127.0.0.1", "::1"}
                and url.path.rstrip("/") == _CODEX_GATEWAY_PATH)
    except ValueError:
        return False


def _read_codex_gateway_config() -> tuple[dict, dict]:
    try:
        path = Path.home() / ".codex-session-delete" / "gateway.json"
        with path.open("rb") as stream:
            data = stream.read(_CODEX_CONFIG_LIMIT + 1)
    except FileNotFoundError:
        raise ValueError("未找到 Codex++ 网关配置，请先在 Codex++ 中应用网关模式") from None
    except (OSError, RuntimeError):
        raise ValueError("无法读取 Codex++ 网关配置") from None
    if len(data) > _CODEX_CONFIG_LIMIT:
        raise ValueError("Codex++ 网关配置文件过大")
    try:
        config = json.loads(data)
        binding = config["bindings"]["codex"]
        if not isinstance(binding, dict):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("Codex++ 网关配置格式无效，请重新应用网关模式") from None
    if binding.get("enabled") is not True:
        raise ValueError("Codex++ 的 Codex 客户端未启用网关模式")
    return config, binding


def load_codex_gateway_config() -> tuple[str, str]:
    """读取 Codex++ 已应用的本机网关地址和密钥。"""
    _, binding = _read_codex_gateway_config()
    token = binding.get("token")
    restore = binding.get("restore")
    port = restore.get("appliedPort") if isinstance(restore, dict) else None
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Codex++ 网关端口无效，请重新应用网关模式")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise ValueError("Codex++ 网关密钥无效，请重新应用网关模式")
    return f"http://127.0.0.1:{port}{_CODEX_GATEWAY_PATH}", token


def _codex_image_catalog(api_key: str, advertised: dict[str, dict]):
    """分别读取 Codex++ 明确配置的生图路由和普通候选。"""
    config, binding = _read_codex_gateway_config()
    providers = config.get("providers")
    excluded = binding.get("poolExclude", [])
    if not isinstance(providers, list) or not isinstance(excluded, list):
        raise ValueError("Codex++ 供应商池格式无效，请重新应用网关模式")
    token = binding.get("token")
    if not isinstance(token, str) or not hmac.compare_digest(token.encode("utf-8"), api_key.encode("utf-8")):
        raise ValueError("Codex++ 桌面配置与当前网关密钥不匹配，请刷新或重新应用网关模式")

    image_models = config.get("imageModels")
    configured = image_models.get("codex") if isinstance(image_models, dict) else None
    route = configured.rsplit("/", 1) if isinstance(configured, str) else ()
    models, active_providers, matches_route = {}, [], set()
    for entry in providers:
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            continue
        relay = entry.get("relay")
        relay_id = relay.get("id") if isinstance(relay, dict) else None
        if not isinstance(relay_id, str) or not relay_id:
            continue
        entries = relay.get("modelList")
        model_ids = [model for model in re.split(r"[\s,;]+", entries)
                     if _CODEX_MODEL_ID.fullmatch(model)] if isinstance(entries, str) else []
        # 明确选择的生图路由独立于普通候选池和模型命名规则。
        if len(route) == 2 and route[0] == relay_id and route[1] in model_ids:
            name = relay.get("name")
            supplier = name.strip() if isinstance(name, str) and name.strip() else relay_id
            matches_route.add((relay_id, supplier, route[1]))
        if relay_id in excluded:
            continue
        active_providers.append({key: value for key, value in entry.items()
                                 if key not in {"modelPrices", "modelWindows", "modelsCheckedAtMs",
                                                "upstreamGone", "upstreamNew"}})
        for model_id in model_ids:
            row = advertised.get(model_id, {})
            matches = [_operation_match(row, name) for name in ("edit", "generate")]
            image_model = True in matches or (None in matches and _CODEX_IMAGE_FAMILY.match(model_id))
            if image_model:
                models.setdefault(model_id, row or {"id": model_id})
    selection = next(iter(matches_route)) if len(matches_route) == 1 else None
    if selection:
        model_id = selection[2]
        models.setdefault(model_id, advertised.get(model_id) or {"id": model_id})
    # 仅保存由当前绑定密钥计算的指纹，不保存供应商地址、密钥或配置正文。
    route_config = {key: config[key] for key in ("appVersion", "autoModels", "groups", "keyPolicy", "modelSuffix")
                    if key in config}
    route_config.update(binding={key: value for key, value in binding.items() if key not in {"token", "restore"}},
                        providers=active_providers)
    try:
        identity = hmac.new(api_key.encode("utf-8"), canonical(route_config), hashlib.sha256).hexdigest()
    except (ValueError, RecursionError):
        raise ValueError("Codex++ 路由配置格式无效，请重新应用网关模式") from None
    return models, f"codex-local:{identity}", selection


class Gateway:
    def __init__(self, endpoint: str, api_key: str, *, timeout: float = 30,
                 route_alias: str | None = None, route_config_identity: str | None = None):
        self.endpoint = provider.validate_endpoint(endpoint)
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("网关密钥不能为空")
        self.api_key = api_key
        self.timeout = timeout
        self._configured_route_alias = route_alias
        self._configured_route_config_identity = route_config_identity
        self.route_alias = route_alias
        self.route_config_identity = route_config_identity

    def discover(self) -> Catalog:
        request = Request(self.endpoint + "/models", headers={"Authorization": f"Bearer {self.api_key}",
                                                               "Accept": "application/json"})
        handlers = [provider._NoRedirect()]
        if self.endpoint.startswith("http://"):
            handlers.append(ProxyHandler({}))
        try:
            with build_opener(*handlers).open(request, timeout=self.timeout) as response:
                body = response.read(2 * 1024 * 1024 + 1)
        except HTTPError as exc:
            exc.close()
            raise ValueError(f"读取网关模型列表失败：HTTP {exc.code}") from None
        except OSError:
            raise ValueError("无法读取网关模型列表") from None
        if len(body) > 2 * 1024 * 1024:
            raise ValueError("网关模型列表过大")
        payload = _json(body)
        is_codex = is_local_codex_gateway(self.endpoint)
        models = _model_rows(payload, include_non_image=is_codex)
        limit = payload.get("max_concurrency") if isinstance(payload, dict) else None
        if type(limit) is not int or limit < 1:
            limit = None
        route_alias = payload.get("route_alias", payload.get("routeAlias")) if isinstance(payload, dict) else None
        config_identity = (payload.get("route_config_identity", payload.get("routeConfigIdentity"))
                           if isinstance(payload, dict) else None)
        if not isinstance(route_alias, str) or not route_alias.strip():
            route_alias = self._configured_route_alias
        if not isinstance(config_identity, str) or not config_identity.strip():
            config_identity = self._configured_route_config_identity
        image_selection = None
        if is_codex:
            models, local_identity, image_selection = _codex_image_catalog(self.api_key, models)
            config_identity = config_identity or local_identity
        self.route_alias = route_alias
        self.route_config_identity = config_identity
        return Catalog(models=models, max_concurrency=limit,
                       source="codex_plus_plus" if is_codex else "gateway", route_alias=route_alias,
                       route_config_identity=config_identity, image_selection=image_selection)

    def probe(self, task: dict) -> dict:
        if not isinstance(task, dict) or task.get("operation") not in ("generate", "edit"):
            raise ValueError("试跑任务必须是 generate 或 edit")
        params = task.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("model"), str):
            raise ValueError("试跑任务须包含模型")
        from .runner import expected_image_count, make_request

        prepared = make_request(task)
        result = {**_probe_key(self.endpoint, task, route_alias=self.route_alias,
                               route_config_identity=self.route_config_identity), "outcome": "unknown"}
        try:
            response = provider.send(self.endpoint, self.api_key, prepared, 180)
        except (OSError, ValueError):
            result["reason"] = "no_confirmed_response"
            return result
        result["http_status"] = response.status
        if not 200 <= response.status < 300:
            result["reason"] = "request_rejected"
            return result
        try:
            payload = json.loads(response.body)
            actual_model = _response_model(payload, params['model'])
            if actual_model is not None:
                result["actual_model"] = actual_model
            received, invalid = provider.decode_image_payload(payload)
            if not invalid and len(received) == expected_image_count(params):
                answers = []
                for _, _, data in received:
                    with Image.open(io.BytesIO(data)) as image:
                        rgba = image.convert("RGBA")
                        answers.append(rgba.getchannel("A").getextrema()[0] < 255)
                result["outcome"] = "transparent" if all(answers) else "mixed" if any(answers) else "opaque"
                result["transparent_count"] = sum(answers)
                result["images_checked"] = len(answers)
        except (ValueError, OSError, RecursionError, Image.DecompressionBombError):
            pass
        return result


PARAMETER_FIELDS = ("size", "quality", "output_format", "n")
_ADAPTED_WIRE_FIELDS = ("area", "aspect_ratio", "image_size", "num_images", "response_format")


def _declared_values(cap):
    if isinstance(cap, dict):
        cap = cap.get("values", cap.get("enum"))
    return cap if isinstance(cap, list) else None


def _match(cap, value):
    values = _declared_values(cap)
    if values is not None:
        return value in values
    if isinstance(cap, bool):
        return cap
    if isinstance(cap, dict):
        low, high = cap.get("min"), cap.get("max")
        if all(bound is None or type(bound) in (int, float) for bound in (low, high)) and (low is not None or high is not None):
            return type(value) in (int, float) and (low is None or value >= low) and (high is None or value <= high)
    return None


def _jpeg(value):
    return isinstance(value, str) and value.lower() in {"jpg", "jpeg", "image/jpeg"}


def _formats_with_alpha(capabilities):
    def declared(name):
        value = capabilities.get(name)
        choices = _declared_values(value)
        if choices is not None:
            return [v for v in choices if isinstance(v, str) and v.strip()]
        return [] if value is False else None

    normal, transparent = declared("output_format"), declared("transparent_formats")
    if transparent is not None:
        normal = [v for v in transparent if normal is None or v in normal]
    return None if normal is None else [v for v in normal if not _jpeg(v)]


def check_parameters(catalog: Catalog, model: str, operation: str, params: dict) -> list[dict]:
    wire_fields = ["size", "quality", "n", "output_format", "background"]
    wire_fields.extend(field for field in _ADAPTED_WIRE_FIELDS if field in params)
    fields = ["operation", *wire_fields, "transparent_format", "restriction"]
    cap = catalog.models.get(model)
    if cap is None:
        return [{"field": field, "state": "conflict", "reason": "model_missing"} for field in fields]
    effective = dict(params) if "num_images" in params else {"n": 1, **params}
    capabilities = _operation_capabilities(cap, operation)
    if not isinstance(capabilities, dict):
        current = {**effective, "operation": operation, "transparent_format": effective.get("output_format")}
        rows = [{"field": field, "value": current.get(field), "state": "unknown",
                 "reason": "gateway_undeclared"} for field in fields]
        if params.get("background") == "transparent" and _jpeg(params.get("output_format")):
            rows[-2].update(state="conflict", reason="jpeg_has_no_alpha")
        return rows
    def row(field, value, declaration, *, check=True):
        match = _match(declaration, value) if check else None
        return {"field": field, "value": value, "declared": declaration,
                "state": "supported" if match is True else "conflict" if match is False else "unknown"}

    rows = [row("operation", operation, capabilities.get("operations"))]
    for field in wire_fields:
        rows.append(row(field, effective.get(field), capabilities.get(field), check=field in effective))
    transparent = params.get("background") == "transparent"
    formats = capabilities.get("transparent_formats")
    if transparent:
        value = params.get("output_format")
        if _jpeg(value):
            rows.append({"field": "transparent_format", "state": "conflict", "value": value,
                         "reason": "jpeg_has_no_alpha"})
        elif _formats_with_alpha(capabilities) == []:
            rows.append({"field": "transparent_format", "state": "conflict", "value": value,
                         "reason": "no_compatible_transparent_format"})
        else:
            rows.append(row("transparent_format", value, formats, check=value is not None))
    else:
        rows.append({"field": "transparent_format", "state": "supported", "reason": "not_requested",
                     "declared": formats, "value": params.get("output_format")})
    restrictions = capabilities.get("restrictions")
    conflict = False
    if isinstance(restrictions, list):
        for restriction in restrictions:
            when = restriction.get("when") if isinstance(restriction, dict) else None
            if isinstance(when, dict) and all(effective.get(key) == value for key, value in when.items()):
                allow = restriction.get("allow", {})
                if isinstance(allow, dict) and any(_match(decl, effective[key]) is False
                                                   for key, decl in allow.items() if key in effective):
                    conflict = True
    rows.append({"field": "restriction", "declared": restrictions,
                 "state": "conflict" if conflict else "supported" if isinstance(restrictions, list) else "unknown"})
    return rows


def parameter_options(catalog: Catalog, model: str, params: dict | None = None) -> dict:
    """返回提交页面可展示的模型参数选项；未声明能力使用 None。"""
    params = params or {}
    cap = catalog.models.get(model, {}).get("capabilities")
    if not isinstance(cap, dict):
        return {field: None for field in (*PARAMETER_FIELDS, "background")}

    def values(field):
        declared = cap.get(field)
        choices = _declared_values(declared)
        if choices is not None:
            if field == "n":
                return [v for v in choices if valid_int(v, 1, 10)]
            return [v for v in choices if isinstance(v, str) and v.strip()]
        if declared is False:
            return []
        if declared is True and field == "background":
            return ["transparent"]
        if isinstance(declared, dict):
            low, high = declared.get("min"), declared.get("max")
            if (field == "n" and (low is not None or high is not None)
                    and all(v is None or type(v) is int for v in (low, high))):
                return [v for v in range(1, 11) if _match(declared, v)]
        return None

    result = {field: values(field) for field in PARAMETER_FIELDS}
    background = values("background")
    formats = _formats_with_alpha(cap)
    if params.get("background") == "transparent":
        if formats is not None:
            result["output_format"] = formats
    result["background"] = ([] if formats == [] else
                            None if background is None else [v for v in background if v == "transparent"])
    restrictions = cap.get("restrictions")
    if isinstance(restrictions, list):
        def allowed(field, value):
            effective = {"n": 1, **params, field: value}
            for restriction in restrictions:
                if not isinstance(restriction, dict):
                    continue
                when, allow = restriction.get("when"), restriction.get("allow")
                if (isinstance(when, dict) and isinstance(allow, dict)
                        and all(effective.get(key) == expected for key, expected in when.items())
                        and _match(allow.get(field), value) is False):
                    return False
            return True

        for field, choices in result.items():
            if choices is not None:
                result[field] = list(dict.fromkeys(v for v in choices if allowed(field, v)))
    return result


def _probe_key(endpoint, task, *, route_alias=None, route_config_identity=None):
    params = task.get("params", {})
    return {"endpoint": endpoint, "route_alias": route_alias,
            "route_config_identity": route_config_identity, "model": params.get("model"),
            "operation": task.get("operation"),
            "task_id": task.get("id"), "input_sha256": [item.get("sha256") for item in task.get("files", [])],
            "params_sha256": hashlib.sha256(canonical(params)).hexdigest()}


def _legacy_probe_key(endpoint, task):
    params = task.get("params", {})
    return {"endpoint": endpoint, "model": params.get("model"), "operation": task.get("operation"),
            "task_id": task.get("id"), "input_sha256": [item.get("sha256") for item in task.get("files", [])],
            "params_sha256": hashlib.sha256(canonical(params)).hexdigest()}


def _response_model(payload, requested):
    if not isinstance(payload, dict):
        return None
    rows = [payload]
    if isinstance(payload.get("data"), list):
        rows.extend(item for item in payload["data"] if isinstance(item, dict))
    for key in ("actual_model", "response_model", "model"):
        for row in rows:
            value = row.get(key)
            if (isinstance(value, str) and value.strip()
                    and not (key == "model" and value.strip() == requested)):
                return value.strip()
    return None


def save_probe(batch_dir: Path, record: dict) -> None:
    from .workbench import _write

    if not isinstance(record, dict):
        raise ValueError("试跑记录格式无效")
    # 兼容旧版记录：旧键没有路由身份，读取时仍可按旧哈希找到；新记录
    # 始终把路由字段落盘，避免同一端点切换路由后复用旧结论。
    key = {name: record.get(name) for name in _PROBE_FIELDS}
    _write(_probe_path(batch_dir, key), record, once=False)


_PROBE_FIELDS = ("endpoint", "route_alias", "route_config_identity", "model", "operation", "task_id",
                 "input_sha256", "params_sha256")


def _probe_path(batch_dir, key):
    return Path(batch_dir) / "probes" / (hashlib.sha256(canonical(key)).hexdigest() + ".json")


def load_probe(batch_dir: Path, endpoint: str, task: dict, *, route_alias=None,
               route_config_identity=None):
    from .workbench import _checked

    key = _probe_key(endpoint, task, route_alias=route_alias,
                     route_config_identity=route_config_identity)
    try:
        path = _checked(_probe_path(batch_dir, key))
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Files written before route binding remain usable only when the caller
        # has no route identity to compare. A newly identified route must not
        # inherit such a probe.
        if route_alias is not None or route_config_identity is not None:
            return None
        legacy = _legacy_probe_key(endpoint, task)
        try:
            path = _checked(_probe_path(batch_dir, legacy))
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and all(record.get(k) == v for k, v in legacy.items()) else None
    return record if isinstance(record, dict) and all(record.get(k) == v for k, v in key.items()) else None


def merge_model_metadata(model_id: str, gateway_row: dict | None = None) -> dict:
    """合并内置官方元数据与本次网关返回；网关声明保持实时权威。"""
    from .builtin_catalog import merge_model_metadata as _merge
    return _merge(model_id, gateway_row)
