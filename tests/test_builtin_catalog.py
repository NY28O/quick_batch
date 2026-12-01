import sys
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))
from batch_image.builtin_catalog import builtin_models, merge_model_metadata

class BuiltinCatalogTests(unittest.TestCase):
    def test_has_ten_entries_and_required_provenance(self):
        models = builtin_models()
        self.assertEqual(len(models), 10)
        for model_id, row in models.items():
            self.assertEqual(row['model'], model_id)
            self.assertTrue(row['provider'])
            self.assertTrue(row['interface'])
            self.assertTrue(row['official_source'].startswith('https://'))
            self.assertRegex(row['checked_on'], r'^2026-12-01$')
            self.assertIn(row['verification'], {'official_verified', 'official_unverified', 'official_and_gateway_unverified'})

    def test_flare_tokenhub_alias_rejects_transparent(self):
        row = builtin_models()['gpt-image-2.6-flare']
        aliases = {item['name']: item for item in row['aliases']}
        self.assertEqual(aliases['gpt-image-2.6-flare-tokenhub']['status'], 'route_rejects_transparent')

    def test_merge_keeps_gateway_capabilities_as_live_authority(self):
        merged = merge_model_metadata('gpt-image-2.6-flare', {'id': 'gpt-image-2.6-flare', 'capabilities': {}})
        self.assertEqual(merged['gateway']['capabilities'], {})
        self.assertEqual(merged['gateway_status'], 'unknown')
        self.assertEqual(merged['model'], 'gpt-image-2.6-flare')

if __name__ == '__main__': unittest.main()
