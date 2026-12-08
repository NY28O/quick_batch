"""为已验证的 Windows EXE 生成发布校验文件和更新清单。"""

from hashlib import file_digest
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/batch-image/scripts"))

from batch_image.desktop_version import get_desktop_version
from batch_image.workbench_update import MANIFEST_NAME, MAX_NOTES, RELEASE_ASSETS, ReleaseInfo


def main(dist: Path, notes_path: Path) -> None:
    exe, checksum = RELEASE_ASSETS
    tag = f"v{get_desktop_version()}"
    with (dist / exe).open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    notes = notes_path.read_text(encoding="utf-8").strip()
    manifest = ReleaseInfo(tag, notes[:MAX_NOTES], digest).to_manifest()
    (dist / checksum).write_text(f"{digest}  {exe}\n", encoding="utf-8", newline="\n")
    (dist / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
