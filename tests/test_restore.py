import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"
sys.path.insert(0, str(SCRIPTS))

from batch_image.compare import comparison_png
from batch_image.restore import check_restored, detect_image, restore_image


def png(image):
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def rectangle(size, box, fill):
    image = Image.new("RGBA", size)
    ImageDraw.Draw(image).rectangle(box, fill=fill)
    return image


class RestoreTests(unittest.TestCase):
    def test_aligns_subject_horizontally_and_by_base_at_one_proportional_scale(self):
        source = rectangle((80, 70), (22, 18, 57, 51), (34, 23, 12, 255))
        raw = rectangle((112, 96), (5, 13, 44, 80), (230, 42, 14, 255))
        restored = restore_image(png(source), png(raw))

        self.assertEqual(restored.image.size, (80, 70))
        subject = restored.image.getchannel("A").point(lambda value: 255 if value >= 128 else 0)
        self.assertEqual(subject.getbbox(), (30, 18, 50, 52))
        self.assertEqual(restored.image.getpixel((40, 34)), (230, 42, 14, 255))
        self.assertEqual(restored.diagnostics.scale, 0.5)
        self.assertAlmostEqual(restored.diagnostics.iou, 20 / 36)
        self.assertFalse(restored.diagnostics.passed)
        self.assertIsNotNone(restored.png)

    def test_unit_scale_keeps_model_channels_including_partial_and_hidden_alpha(self):
        source = rectangle((16, 16), (6, 5, 11, 12), (23, 14, 177, 255))
        raw = rectangle((19, 21), (3, 8, 8, 15), (242, 17, 61, 255))
        raw.putpixel((5, 11), (29, 215, 79, 129))
        raw.putpixel((6, 12), (40, 122, 205, 0))

        restored = restore_image(source, raw)

        with Image.open(io.BytesIO(restored.png)) as decoded:
            self.assertEqual(decoded.getpixel((8, 8)), (29, 215, 79, 129))
            self.assertEqual(decoded.getpixel((9, 9)), (40, 122, 205, 0))
        self.assertEqual(raw.getpixel((5, 11)), (29, 215, 79, 129))
        self.assertEqual(source.getpixel((8, 8)), (23, 14, 177, 255))
        self.assertTrue(restored.diagnostics.passed)
        self.assertTrue(restored.diagnostics.true_transparency)
        self.assertEqual(restored.diagnostics.alpha_changed_pixels, 2)
        self.assertEqual(restored.diagnostics.alpha_mean_abs_difference, (126 + 255) / 256)
        json.dumps(restored.diagnostics.as_dict())

    def test_does_not_remove_checkerboard_pixels_inside_transparent_canvas(self):
        source = rectangle((24, 24), (3, 3, 20, 20), (20, 99, 135, 255))
        source.putpixel((11, 11), (0, 0, 0, 0))
        raw = rectangle((24, 24), (3, 3, 20, 20), (31, 132, 50, 255))
        draw = ImageDraw.Draw(raw)
        for x in range(8, 16, 2):
            for y in range(8, 16, 2):
                value = 170 if (x + y) % 4 else 204
                draw.rectangle((x, y, x + 1, y + 1), (value, value, value, 255))

        restored = restore_image(source, raw)

        self.assertEqual(restored.image.getpixel((11, 11)), raw.getpixel((11, 11)))
        self.assertEqual(restored.image.getpixel((10, 12)), (170, 170, 170, 255))
        self.assertEqual(restored.diagnostics.alpha_changed_pixels, 1)

    def test_iou_gate_uses_unrounded_value_and_includes_alpha_128(self):
        source = rectangle((500, 201), (0, 0, 499, 199), (20, 99, 135, 128))
        for intersection, passing in ((85_999, False), (86_000, True), (86_001, True)):
            with self.subTest(intersection=intersection):
                count, remainder = divmod(intersection, 500)
                candidate = rectangle(source.size, (0, 0, 499, count - 1), (54, 14, 13, 128))
                if remainder:
                    ImageDraw.Draw(candidate).rectangle((0, count, remainder - 1, count),
                                                        (54, 14, 13, 128))
                diagnostics = check_restored(source, candidate)
                self.assertEqual(diagnostics.iou, intersection / 100_000)
                self.assertEqual(diagnostics.passed, passing)

    def test_restores_opaque_or_low_alpha_raw_with_contain_without_faking_a_mask(self):
        source = rectangle((20, 20), (4, 4, 15, 15), (20, 99, 135, 255))
        for raw, rgb_alpha in ((Image.new("RGB", (40, 40), "#334455"), (51, 68, 85, 255)),
                               (Image.new("RGBA", (40, 40), (22, 44, 67, 127)), (22, 44, 67, 127)),
                               (Image.new("RGBA", (40, 40), (22, 44, 67, 160)), (22, 44, 67, 160))):
            with self.subTest(mode=raw.mode, pixel=raw.getpixel((0, 0))):
                result = restore_image(source, raw)

                self.assertIsNotNone(result.png)
                self.assertEqual(result.image.size, (20, 20))
                actual = result.image.getpixel((10, 10))
                self.assertEqual(actual[3], rgb_alpha[3])
                self.assertTrue(all(abs(a - b) <= 1 for a, b in zip(actual[:3], rgb_alpha[:3])))
                self.assertEqual(result.diagnostics.method, "contain")
                self.assertFalse(result.diagnostics.passed)
                self.assertIsNone(result.diagnostics.iou)
                self.assertIn("无法定位主体", " ".join(result.diagnostics.issues))

    def test_opaque_fallback_fits_full_frame_to_original_canvas_without_cropping(self):
        source = rectangle((20, 20), (4, 4, 15, 15), (20, 99, 135, 255))
        raw = Image.new("RGB", (40, 20), "#123456")
        draw = ImageDraw.Draw(raw)
        draw.rectangle((0, 0, 9, 19), "#d02025")
        draw.rectangle((30, 0, 39, 19), "#2590cf")

        result = restore_image(source, raw)

        self.assertIsNotNone(result.png)
        with Image.open(io.BytesIO(result.png)) as decoded:
            self.assertEqual(decoded.size, (20, 20))
            self.assertEqual(decoded.getchannel("A").getbbox(), (0, 5, 20, 15))
            self.assertEqual(decoded.getpixel((0, 10)), (208, 32, 37, 255))
            self.assertEqual(decoded.getpixel((19, 10)), (37, 144, 207, 255))
        self.assertFalse(result.diagnostics.raw_has_transparency)
        self.assertFalse(result.diagnostics.passed)

    def test_opaque_background_with_an_internal_alpha_speck_does_not_count_as_a_silhouette(self):
        source = rectangle((20, 20), (4, 4, 15, 15), (20, 99, 135, 255))
        raw = Image.new("RGBA", (40, 40), "#334455")
        raw.putpixel((20, 20), (0, 0, 0, 0))

        result = restore_image(source, raw)

        self.assertEqual(result.diagnostics.method, "contain")
        self.assertEqual(result.image.getpixel((0, 0)), (51, 68, 85, 255))
        self.assertTrue(result.diagnostics.raw_has_transparency)
        self.assertIsNone(result.diagnostics.iou)
        self.assertFalse(result.diagnostics.passed)

    def test_infers_an_opaque_subject_from_a_solid_border_and_keeps_its_background(self):
        source = rectangle((64, 56), (25, 22, 39, 33), "#102060")
        raw = Image.new("RGB", (44, 36), "#f5f5ee")
        ImageDraw.Draw(raw).rectangle((6, 5, 20, 16), fill="#8e293c")

        result = restore_image(source, raw)

        self.assertEqual(result.diagnostics.method, "subject_rgb")
        self.assertEqual(result.diagnostics.offset, (19, 17))
        self.assertEqual(result.image.getpixel((25, 22)), (142, 41, 60, 255))
        self.assertEqual(result.image.getpixel((19, 17)), (245, 245, 238, 255))
        self.assertEqual(result.image.getpixel((62, 52)), (245, 245, 238, 255))
        self.assertFalse(result.diagnostics.passed)
        self.assertFalse(result.diagnostics.raw_has_transparency)
        self.assertEqual(detect_image(source, raw), result.diagnostics)

    def test_opaque_subject_inference_falls_back_if_the_frame_would_be_cropped(self):
        source = rectangle((44, 36), (25, 22, 39, 33), "#102060")
        raw = Image.new("RGB", (44, 36), "#f5f5ee")
        ImageDraw.Draw(raw).rectangle((6, 5, 20, 16), fill="#8e293c")

        result = restore_image(source, raw)

        self.assertEqual(result.diagnostics.method, "contain")
        self.assertEqual(result.image.getpixel((43, 35)), (245, 245, 238, 255))
        self.assertEqual(result.image.getpixel((6, 5)), (142, 41, 60, 255))

    def test_large_empty_canvas_keeps_antialiasing_when_downsampling_small_subject(self):
        source = rectangle((1024, 1024), (480, 580, 510, 610), (23, 14, 177, 255))
        raw = Image.new("RGBA", (1024, 1024))
        block = Image.frombytes("L", (1022, 1022),
                                (bytes((0, 255)) * 511 + bytes((255, 0)) * 511) * 511)
        raw.paste(block.convert("RGBA"), (1, 1))

        result = restore_image(source, raw)

        red = result.image.crop((482, 582, 509, 609)).getchannel("R")
        self.assertTrue(all(126 <= value <= 129 for value in red.getextrema()))
        self.assertEqual(result.image.getpixel((0, 0)), (0, 0, 0, 0))
        self.assertTrue(result.diagnostics.passed)

    def test_both_opaque_can_be_recovered_without_claiming_true_transparency(self):
        source = Image.new("RGB", (8, 6), "#112233")
        raw = Image.new("RGB", (16, 12), "#814324")

        result = restore_image(source, raw)

        self.assertEqual(result.image.getpixel((4, 3)), (129, 67, 36, 255))
        self.assertTrue(result.diagnostics.size_match)
        self.assertFalse(result.diagnostics.true_transparency)
        self.assertFalse(result.diagnostics.passed)
        self.assertIsNotNone(result.png)

    def test_invalid_input_returns_diagnostic_so_another_image_can_continue(self):
        result = restore_image(b"not an image", Image.new("RGB", (8, 6)))

        self.assertFalse(result.diagnostics.passed)
        self.assertIsNone(result.png)
        self.assertIn("原图", " ".join(result.diagnostics.issues))

    def test_check_reports_wrong_size_without_comparing_incompatible_masks(self):
        source = rectangle((8, 6), (2, 2, 5, 3), (40, 80, 120, 255))
        candidate = rectangle((6, 8), (2, 2, 5, 3), (40, 80, 120, 255))

        result = check_restored(source, candidate)

        self.assertFalse(result.size_match)
        self.assertIsNone(result.iou)
        self.assertIsNone(result.alpha_changed_pixels)
        self.assertFalse(result.passed)


class ComparisonTests(unittest.TestCase):
    def test_png_has_source_and_raw_on_separate_panels_with_missing_restore_marked(self):
        red = Image.new("RGB", (20, 20), "#ff0000")
        green = Image.new("RGB", (20, 20), "#00ff00")
        with Image.open(io.BytesIO(comparison_png(png(red), green, None))) as image:
            w, h = image.size
            self.assertEqual(image.getpixel((w // 6, h // 2)), (255, 0, 0))
            self.assertEqual(image.getpixel((w // 2, h // 2)), (0, 255, 0))
            self.assertNotIn(image.getpixel((w * 5 // 6, h // 2)), ((255, 0, 0), (0, 255, 0)))
            missing_pane = image.crop((w * 2 // 3 + 20, h // 2 - 28, w - 20, h // 2 + 44))
            self.assertGreater(len(missing_pane.getcolors()), 1)

    def test_comparison_still_renders_when_an_image_has_a_very_thin_aspect_ratio(self):
        panorama = Image.new("RGB", (4000, 1), "#ff0000")
        with Image.open(io.BytesIO(comparison_png(panorama, None, None))) as image:
            self.assertIn((255, 0, 0), {color for _, color in image.getcolors(10000)})

    def test_standalone_command_writes_only_two_explicitly_selected_comparisons(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for name, color in (("one.png", "#f87171"), ("two.png", "#4ade80"),
                                ("unused.png", "#93c5fd")):
                (folder / name).write_bytes(png(Image.new("RGB", (8, 8), color)))
            out = folder / "comparisons"
            completed = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-m", "batch_image.compare",
                 "--item", "one.png", "two.png", "-", str(out / "first.png"),
                 "--item", "two.png", "-", "one.png", str(out / "second.png")],
                capture_output=True, text=True, encoding="utf-8", timeout=12, cwd=folder,
                env=dict(os.environ, PYTHONPATH=str(SCRIPTS)),
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual({path.name for path in out.iterdir()}, {"first.png", "second.png"})
            for path in out.iterdir():
                with Image.open(path) as image:
                    self.assertEqual(image.format, "PNG")
                    image.verify()


if __name__ == "__main__":
    unittest.main()
