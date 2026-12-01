"""按原图主体位置恢复模型回图，核验结果；不读写目录。"""
from dataclasses import asdict, dataclass, replace
from io import BytesIO
import math

from PIL import Image, ImageChops


ImageInput = Image.Image | bytes
IOU_THRESHOLD = 0.86
_SUBJECT_LUT = [0] * 128 + [255] * 128
_OPAQUE = (255, 255)


@dataclass(frozen=True)
class RestoreDiagnostics:
    passed: bool = False
    issues: tuple[str, ...] = ()
    source_size: tuple[int, int] | None = None
    raw_size: tuple[int, int] | None = None
    restored_size: tuple[int, int] | None = None
    size_match: bool | None = None
    raw_has_transparency: bool | None = None
    true_transparency: bool | None = None
    iou: float | None = None
    alpha_changed_pixels: int | None = None
    alpha_mean_abs_difference: float | None = None
    scale: float | None = None
    offset: tuple[float, float] | None = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Restoration:
    image: Image.Image | None
    png: bytes | None
    diagnostics: RestoreDiagnostics


def _rgba(value: ImageInput, label: str) -> Image.Image:
    def convert(image):
        if getattr(image, "n_frames", 1) != 1:
            raise ValueError("必须是单帧图片")
        return image.convert("RGBA")

    try:
        if isinstance(value, Image.Image):
            return convert(value)
        with Image.open(BytesIO(value)) as image:
            return convert(image)
    except (OSError, SyntaxError, TypeError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{label}无法读取：{exc}") from exc


def _png_bytes(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _subject(alpha: Image.Image) -> Image.Image:
    return alpha.point(_SUBJECT_LUT)


def _transparent(alpha: Image.Image) -> bool:
    low, high = alpha.getextrema()
    return low == 0 and high > 0


def _check(source_alpha: Image.Image, restored_alpha: Image.Image) -> RestoreDiagnostics:
    size_match = source_alpha.size == restored_alpha.size
    transparent = _transparent(restored_alpha)
    issues = []
    if not size_match:
        issues.append("恢复稿尺寸与原图不一致")
    if not transparent:
        issues.append("恢复稿没有完全透明像素与可见内容")
    iou = changed = mean = None
    if size_match:
        source_subject, restored_subject = _subject(source_alpha), _subject(restored_alpha)
        union = ImageChops.lighter(source_subject, restored_subject).histogram()[255]
        if source_subject.getbbox() is not None and union:
            intersection = ImageChops.darker(source_subject, restored_subject).histogram()[255]
            iou = intersection / union
            if iou < IOU_THRESHOLD:
                issues.append("主体重叠率低于 86%")
        else:
            issues.append("无法定位主体：原图没有 Alpha ≥ 128 的像素")
        if restored_subject.getbbox() is None:
            issues.append("无法定位主体：恢复稿没有 Alpha ≥ 128 的像素")
        difference = ImageChops.difference(source_alpha, restored_alpha).histogram()
        changed = sum(difference[1:])
        mean = sum(value * count for value, count in enumerate(difference)) / sum(difference)
    return RestoreDiagnostics(
        passed=not issues, issues=tuple(issues), source_size=source_alpha.size,
        restored_size=restored_alpha.size, size_match=size_match, true_transparency=transparent,
        iou=iou, alpha_changed_pixels=changed, alpha_mean_abs_difference=mean,
    )


def check_restored(source: ImageInput, restored: ImageInput) -> RestoreDiagnostics:
    """在原画布逐像素比较主体掩膜和 Alpha，不对待核验图片做变换。"""
    source_image = None
    try:
        source_image = _rgba(source, "原图")
        restored_image = _rgba(restored, "恢复稿")
    except ValueError as exc:
        return RestoreDiagnostics(issues=(str(exc),),
                                  source_size=source_image.size if source_image is not None else None)
    return _check(source_image.getchannel("A"), restored_image.getchannel("A"))


def _resample(raw: Image.Image, size: tuple[int, int], scale: float,
              x: float, y: float) -> Image.Image:
    width, height = size
    if scale == 1 and x.is_integer() and y.is_integer():
        # 平移落在整像素时可直接拷贝，连透明像素中存储的 RGB 也保留。
        canvas = Image.new("RGBA", size)
        canvas.paste(raw, (int(x), int(y)))
        return canvas

    # 仅采样可能被回图像素影响的范围；其外保持透明。Lanczos 支撑半径为 3。
    support = 3 * max(1, scale)
    out_left, out_top = max(0, math.floor(x - support)), max(0, math.floor(y - support))
    out_right = min(width, math.ceil(x + raw.width * scale + support))
    out_bottom = min(height, math.ceil(y + raw.height * scale + support))
    out_size = out_right - out_left, out_bottom - out_top
    left, top = (out_left - x) / scale, (out_top - y) / scale
    right, bottom = (out_right - x) / scale, (out_bottom - y) / scale
    pad_left, pad_top = math.ceil(max(0, -left)), math.ceil(max(0, -top))
    pad_right, pad_bottom = math.ceil(max(0, right - raw.width)), math.ceil(max(0, bottom - raw.height))
    padded_size = raw.width + pad_left + pad_right, raw.height + pad_top + pad_bottom
    if padded_size[0] * padded_size[1] > max(16_000_000, 4 * raw.width * raw.height):
        # 极端缩小时省去超大临时画布，仍在同一次逆变换中恢复比例和位置。
        inverse = (1 / scale, 0, -x / scale, 0, 1 / scale, -y / scale)
        return raw.transform(size, Image.Transform.AFFINE, inverse, Image.Resampling.BICUBIC)
    padded = raw
    if padded_size != raw.size:
        padded = Image.new("RGBA", padded_size)
        padded.paste(raw, (pad_left, pad_top))
    box = left + pad_left, top + pad_top, right + pad_left, bottom + pad_top
    # Pillow 的 RGBA LANCZOS 使用预乘 Alpha，避免透明像素的 RGB 污染边缘。
    sampled = padded.resize(out_size, Image.Resampling.LANCZOS, box=box)
    if out_size == size:
        return sampled
    canvas = Image.new("RGBA", size)
    canvas.paste(sampled, (out_left, out_top))
    return canvas


def restore_image(source: ImageInput, raw: ImageInput) -> Restoration:
    """以原图主体水平中心、底边为锚点，等比恢复回图，返回 PNG 和技术核验。"""
    source_image = None
    raw_image = None
    try:
        source_image = _rgba(source, "原图")
        raw_image = _rgba(raw, "模型回图")
    except ValueError as exc:
        return Restoration(None, None, RestoreDiagnostics(
            issues=(str(exc),), source_size=source_image.size if source_image is not None else None,
        ))

    source_alpha, raw_alpha = source_image.getchannel("A"), raw_image.getchannel("A")
    source_box, raw_box = _subject(source_alpha).getbbox(), _subject(raw_alpha).getbbox()
    source_opaque, raw_opaque = source_alpha.getextrema() == _OPAQUE, raw_alpha.getextrema() == _OPAQUE
    if not source_box or not raw_box:
        label = "原图" if not source_box else "模型回图"
        issue = f"无法定位主体：{label}没有 Alpha ≥ 128 的像素"
    elif _transparent(source_alpha) and not _transparent(raw_alpha):
        # 原图有透明画布时，回图也必须提供透明边缘才能确定主体位置。
        # 两张都不透明时仍允许整幅画布恢复，但标记为非真实透明。
        issue = "无法定位主体：模型回图没有完全透明的画布外缘"
    else:
        issue = None
    raw_transparent = _transparent(raw_alpha)
    metadata = {"raw_size": raw_image.size, "raw_has_transparency": raw_transparent}
    if issue:
        return Restoration(None, None, RestoreDiagnostics(
            issues=(issue,), source_size=source_image.size, **metadata,
        ))

    left, top, right, bottom = source_box
    raw_left, raw_top, raw_right, raw_bottom = raw_box
    scale = min((right - left) / (raw_right - raw_left),
                (bottom - top) / (raw_bottom - raw_top))
    x = (left + right - scale * (raw_left + raw_right)) / 2
    y = bottom - scale * raw_bottom
    restored = _resample(raw_image, source_image.size, scale, x, y)
    if profile := raw_image.info.get("icc_profile"):
        restored.info["icc_profile"] = profile
    diagnostics = _check(source_alpha, restored.getchannel("A"))
    issues = diagnostics.issues
    if raw_opaque:
        issues += ("无法定位主体：原图和模型回图均不透明，已按整图边界恢复",)
    return Restoration(restored, _png_bytes(restored), replace(
        diagnostics, passed=not issues, issues=issues, scale=scale, offset=(x, y), **metadata,
    ))
