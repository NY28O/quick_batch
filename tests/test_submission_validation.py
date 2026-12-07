import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/batch-image/scripts"))

from batch_image.capabilities import Catalog
from batch_image.submission import _task, preview_run
from batch_image.workbench import create_candidate_snapshot


class SubmissionValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.source = root / "source"
        self.batch = root / "batch"
        self.source.mkdir()
        image = io.BytesIO()
        Image.new("RGBA", (4, 4), (10, 20, 30, 128)).save(image, "PNG")
        (self.source / "one.png").write_bytes(image.getvalue())
        self.candidate = create_candidate_snapshot(
            self.source,
            [{"id": "one", "path": "one.png"}],
            {"prompt": "测试", "params": {"size": "1024x1024", "quality": "low",
                                          "output_format": "png", "n": 2,
                                          "background": "transparent"}},
            self.batch,
        )

    def test_explicit_empty_run_parameters_remove_frozen_values(self):
        task = _task(self.candidate, self.candidate["selected"][0], "model", "default", {})
        self.assertEqual(task["params"], {"model": "model", "prompt": "测试"})

    def test_shared_task_contains_original_then_reference(self):
        reference = self.source.parent / "reference.png"
        Image.new("RGBA", (5, 6), (1, 2, 3, 255)).save(reference)
        candidate = create_candidate_snapshot(
            self.source,
            [{"id": "shared", "path": "one.png", "reference_path": str(reference),
              "group_id": "shared", "group_kind": "shared", "prompt": "改图"}],
            {"prompt": "测试"},
            self.source.parent / "shared-batch",
        )
        task = _task(candidate, candidate["selected"][0], "model", "default")
        self.assertEqual([item["field"] for item in task["files"]], ["image[]", "image[]"])
        self.assertEqual([Path(item["path"]).name for item in task["files"]], ["one.png", "reference.png"])
        self.assertEqual(task["files"][0]["sha256"], candidate["selected"][0]["sha256"])
        self.assertEqual(task["files"][1]["sha256"], candidate["selected"][0]["reference_sha256"])

    def test_unknown_explicit_parameter_requires_pilot_when_enabled(self):
        catalog = Catalog({"model": {"id": "model"}}, source="gateway")
        preview = preview_run(
            self.batch, ["one"], "https://example.invalid/v1", catalog,
            "model", "default", 1, run_params={"quality": "high"}, require_pilot=True,
        )
        self.assertEqual(preview["probe_required_ids"], ["one"])
        self.assertFalse(preview["pilot_passed"])

    def test_known_explicit_parameter_does_not_require_pilot_for_unselected_unknown_fields(self):
        catalog = Catalog({"model": {"id": "model", "capabilities": {
            "operations": ["edit"], "quality": ["high"]
        }}}, source="gateway")
        preview = preview_run(
            self.batch, ["one"], "https://example.invalid/v1", catalog,
            "model", "default", 1, run_params={"quality": "high"}, require_pilot=True,
        )
        self.assertEqual(preview["probe_required_ids"], [])
        self.assertTrue(preview["pilot_passed"])


if __name__ == "__main__":
    unittest.main()
