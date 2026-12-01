"""按原图主体位置恢复模型回图，核验结果；不读写目录。"""
from dataclasses import asdict, dataclass, replace
from io import BytesIO
import math

from PIL import Image, ImageChops


ImageInput = Image.Image | bytes
IOU_THRESHOLD = 0.86
_SUBJECT_LUT = [0] * 128 + [255] * 128
_RGB_SUBJECT_LUT = [0] * 32 + [255] * 224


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
    method: str | None = None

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


def _has_transparent_edge(alpha: Image.Image) -> bool:
    if not _transparent(alpha):
        return False
    width, height = alpha.size
    edges = ((0, 0, width, 1), (0, height - 1, width, height),
             (0, 0, 1, height), (width - 1, 0, width, height))
    return any(alpha.crop(box).getextrema()[0] == 0 for box in edges)


def _rgb_subject_box(image: Image.Image):
    """只用四周近似同色且与背景明显分离的像素估计主体框。"""
    width, height = image.size
    border = max(2, min(width, height) // 50)
    if min(width, height) < 2 * border + 4:
        return None
    rgb = image.convert("RGB")
    background = rgb.getpixel((0, 0))
    regions = ((0, 0, width, border), (0, height - border, width, height),
               (0, 0, border, height), (width - border, 0, width, height))
    for region in regions:
        if any(max(abs(low - value), abs(high - value)) > 8
               for value, (low, high) in zip(background, rgb.crop(region).getextrema())):
            return None

    red, green, blue = ImageChops.difference(rgb, Image.new("RGB", rgb.size, background)).split()
    mask = ImageChops.lighter(ImageChops.lighter(red, green), blue).point(_RGB_SUBJECT_LUT)
    if box := mask.getbbox():
        left, top, right, bottom = box
        area = (right - left) * (bottom - top)
        coverage = mask.histogram()[255]
        if min(right - left, bottom - top) >= 4 and coverage * 100 >= width * height and coverage * 4 >= area:
            return box
    return None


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
        canvas = Image.new(raw.mode, size)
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
        padded = Image.new(raw.mode, padded_size)
        padded.paste(raw, (pad_left, pad_top))
    box = left + pad_left, top + pad_top, right + pad_left, bottom + pad_top
    # Pillow 的 RGBA LANCZOS 使用预乘 Alpha，避免透明像素的 RGB 污染边缘。
    sampled = padded.resize(out_size, Image.Resampling.LANCZOS, box=box)
    if out_size == size:
        return sampled
    canvas = Image.new(raw.mode, size)
    canvas.paste(sampled, (out_left, out_top))
    return canvas


def _contain(raw, size):
    scale = min(size[0] / raw.width, size[1] / raw.height)
    fitted = tuple(max(1, min(limit, round(length * scale))) for length, limit in zip(raw.size, size))
    offset = tuple((limit - length) // 2 for length, limit in zip(fitted, size))
    image = raw if fitted == raw.size else raw.resize(fitted, Image.Resampling.LANCZOS)
    if fitted != size:
        canvas = Image.new(raw.mode, size)
        canvas.paste(image, offset)
        image = canvas
    return image, scale, offset


def _subject_transform(source_box, raw_box):
    left, top, right, bottom = source_box
    raw_left, raw_top, raw_right, raw_bottom = raw_box
    scale = min((right - left) / (raw_right - raw_left),
                (bottom - top) / (raw_bottom - raw_top))
    return scale, ((left + right - scale * (raw_left + raw_right)) / 2,
                   bottom - scale * raw_bottom)


def _fits_canvas(raw_size, size, scale, offset):
    return all(start >= -1e-9 and start + pixels * scale <= limit + 1e-9
               for pixels, limit, start in zip(raw_size, size, offset))


def _restore(source: ImageInput, raw: ImageInput, *, detect_only=False):
    source_image = None
    raw_image = None
    try:
        source_image = _rgba(source, "原图")
        raw_image = _rgba(raw, "模型回图")
    except ValueError as exc:
        return None, RestoreDiagnostics(
            issues=(str(exc),), source_size=source_image.size if source_image is not None else None,
        )

    source_alpha, raw_alpha = source_image.getchannel("A"), raw_image.getchannel("A")
    source_box, raw_box = _subject(source_alpha).getbbox(), _subject(raw_alpha).getbbox()
    raw_transparent = _transparent(raw_alpha)
    sampled_input = raw_alpha if detect_only else raw_image
    transform = None
    method = "contain"
    if not source_box or not raw_box:
        label = "原图" if not source_box else "模型回图"
        issue = f"无法定位主体：{label}没有 Alpha ≥ 128 的像素"
    elif not _has_transparent_edge(raw_alpha):
        issue = "无法定位主体：模型回图没有完全透明的外缘"
        if (raw_alpha.getextrema() == (255, 255) and _has_transparent_edge(source_alpha)
                and (opaque_box := _rgb_subject_box(raw_image))):
            scale, offset = _subject_transform(source_box, opaque_box)
            if _fits_canvas(raw_image.size, source_image.size, scale, offset):
                transform = scale, offset
                method = "subject_rgb"
                issue = "模型回图没有透明背景：已根据单色边缘估计主体位置，保留整幅回图"
            else:
                issue = "模型回图没有透明背景：按估计主体对齐会裁掉回图，已按整图等比恢复"
    elif not _has_transparent_edge(source_alpha):
        issue = "无法定位主体：原图没有完全透明的外缘"
    else:
        issue = None
        transform = _subject_transform(source_box, raw_box)
        method = "subject"
    metadata = {"raw_size": raw_image.size, "raw_has_transparency": raw_transparent}

    if transform is None:
        restored, scale, offset = _contain(sampled_input, source_image.size)
    else:
        scale, offset = transform
        restored = _resample(sampled_input, source_image.size, scale, *offset)
    restored_alpha = restored if detect_only else restored.getchannel("A")
    if issue is not None:
        diagnostics = RestoreDiagnostics(
            issues=(issue,), source_size=source_image.size, restored_size=restored.size,
            size_match=True, true_transparency=_transparent(restored_alpha),
        )
    else:
        diagnostics = _check(source_alpha, restored_alpha)

    if not detect_only and (profile := raw_image.info.get("icc_profile")):
        restored.info["icc_profile"] = profile
    return restored, replace(diagnostics, scale=scale, offset=offset, method=method, **metadata)


def detect_image(source: ImageInput, raw: ImageInput) -> RestoreDiagnostics:
    """计算预计技术结果；只重采样 Alpha，不生成恢复稿。"""
    return _restore(source, raw, detect_only=True)[1]


def restore_image(source: ImageInput, raw: ImageInput) -> Restoration:
    """优先恢复主体；无法定位时完整保留回图，等比放入原尺寸画布。"""
    image, diagnostics = _restore(source, raw)
    return Restoration(image, _png_bytes(image) if image is not None else None, diagnostics)
