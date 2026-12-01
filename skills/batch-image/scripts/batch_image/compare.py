"""按需生成原图、模型原始返回和恢复稿的并排对照。"""
import argparse
from functools import lru_cache
import os
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFont

from .restore import ImageInput, _png_bytes, _rgba


@lru_cache(maxsize=1)
def _fonts():
    for path in (Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
                 Path("/System/Library/Fonts/PingFang.ttc"),
                 Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")):
        try:
            return ImageFont.truetype(str(path), 20), ImageFont.truetype(str(path), 15), True
        except OSError:
            continue
    return ImageFont.load_default(size=20), ImageFont.load_default(size=15), False


def _preview(image: Image.Image, size: tuple[int, int], colors: tuple[str, str]) -> Image.Image:
    ratio = min(size[0] / image.width, size[1] / image.height)
    fitted_size = max(1, round(image.width * ratio)), max(1, round(image.height * ratio))
    fitted = image.resize(fitted_size, Image.Resampling.LANCZOS)
    width, height = size
    panel = Image.new("RGBA", size, colors[0])
    draw = ImageDraw.Draw(panel)
    for y in range(0, height, 12):
        for x in range(0, width, 12):
            if (x // 12 + y // 12) % 2:
                draw.rectangle((x, y, x + 11, y + 11), fill=colors[1])
    panel.alpha_composite(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
    return panel


def render_comparison(source: ImageInput | None, raw: ImageInput | None,
                      restored: ImageInput | None, *, label: str = "", dark: bool = False) -> Image.Image:
    """生成一行三列对照；缺少或无法解码的输入显示在相应列。"""
    margin, gap, card_width, preview_height = 18, 12, 336, 300
    heading = 52 if label else margin
    panel_size = card_width - 20, preview_height
    size = margin * 2 + card_width * 3 + gap * 2, heading + preview_height + 82
    if dark:
        background, card, outline, text, muted = "#111215", "#1a1c21", "#333741", "#e6e9f0", "#9da6b6"
        colors = "#21242d", "#2d323d"
    else:
        background, card, outline, text, muted = "#f3f5f8", "#ffffff", "#dde2ea", "#253143", "#607187"
        colors = "#f1f4f8", "#dce3ed"
    result = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(result)
    title_font, note_font, cjk = _fonts()
    titles = ("原图", "模型原始返回", "恢复稿") if cjk else ("Source", "Raw model output", "Restored")
    if label:
        draw.text((margin, 15), label, font=title_font, fill=text)
    for index, (title, value) in enumerate(zip(titles, (source, raw, restored))):
        left = margin + index * (card_width + gap)
        top = heading + 36
        draw.rounded_rectangle((left, heading, left + card_width - 1, size[1] - margin),
                               radius=8, fill=card, outline=outline)
        draw.text((left + 10, heading + 5), title, font=title_font, fill=text)
        note = "缺少图片" if cjk else "Image missing"
        image = None
        if value is not None:
            try:
                image = _rgba(value, title)
            except ValueError:
                note = "无法读取图片" if cjk else "Image unreadable"
        if image is None:
            draw.rectangle((left + 10, top, left + card_width - 11, top + preview_height - 1),
                           fill=background)
            draw.text((left + card_width // 2, top + preview_height // 2), note,
                      font=note_font, fill=muted, anchor="mm")
        else:
            result.paste(_preview(image, panel_size, colors), (left + 10, top))
            draw.text((left + 10, top + preview_height + 5),
                      f"{image.width} × {image.height}", font=note_font, fill=muted)
    return result


def comparison_png(source: ImageInput | None, raw: ImageInput | None, restored: ImageInput | None,
                   *, label: str = "", dark: bool = False) -> bytes:
    return _png_bytes(render_comparison(source, raw, restored, label=label, dark=dark))


def _read_optional(path: str) -> bytes | None:
    if path != "-":
        try:
            return Path(path).read_bytes()
        except FileNotFoundError:
            pass
    return None


def _write_new(path: Path, data: bytes) -> None:
    absent = []
    parent = path.absolute().parent
    while not parent.exists():
        absent.append(parent)
        parent = parent.parent
    created = []
    opened = False
    try:
        for directory in reversed(absent):
            try:
                directory.mkdir()
                created.append(directory)
            except FileExistsError:
                if not directory.is_dir():
                    raise
        with path.open("xb") as stream:
            opened = True
            stream.write(data)
    except OSError:
        if opened:
            path.unlink(missing_ok=True)
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item", action="append", nargs=4, required=True,
                        metavar=("原图", "回图", "恢复稿", "对照输出"),
                        help="每个 --item 指定一项对照；缺项填 -。可重复指定。")
    parser.add_argument("--dark", action="store_true", help="使用深色背景")
    args = parser.parse_args(argv)
    failed = False
    for source, raw, restored, output in args.item:
        try:
            inputs = [_read_optional(path) for path in (source, raw, restored)]
            title = next((Path(path).name for path in (source, raw, restored) if path != "-"), "")
            _write_new(Path(output), comparison_png(*inputs, label=title, dark=args.dark))
            print(output)
        except OSError as exc:
            failed = True
            print(f"对照输出失败：{output}：{exc}", file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
