"""桌面版使用构建时随包附带的插件版本。"""

import json
from pathlib import Path
import re
import sys


def parse_release_tag(tag: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    if match is None:
        raise ValueError("正式版本标签须为 vX.Y.Z")
    major, minor, patch = map(int, match.groups())
    return major, minor, patch


def get_desktop_version() -> str:
    bundle = getattr(sys, "_MEIPASS", None)
    path = (Path(bundle) / "plugin.json" if bundle else
            Path(__file__).resolve().parents[4] / ".codex-plugin" / "plugin.json")
    with path.open(encoding="utf-8") as stream:
        version = json.load(stream)["version"]
    parse_release_tag(f"v{version}")
    return version
