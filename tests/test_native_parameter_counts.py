import base64
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))

from batch_image.capabilities import Catalog, Gateway, check_parameters
from batch_image.provider import Response
from batch_image.runner import Batch, process_response


def image_response(count, *, size=(4, 4), model=None):
    stream = io.BytesIO()
    Image.new('RGBA', size, (1, 2, 3, 0)).save(stream, format='PNG', compress_level=0)
    image = {'b64_json': base64.b64encode(stream.getvalue()).decode('ascii')}
    return Response(200, json.dumps({'model': model, 'data': [image] * count}).encode(), None, None)


class NativeParameterTests(unittest.TestCase):
    def test_capabilities_check_actual_requested_wire_fields(self):
        model = 'minimax-h3-image'
        catalog = Catalog({model: {'capabilities': {'operations': ['edit'], 'area': ['2K'],
                                                    'aspect_ratio': ['1:1'], 'num_images': [2],
                                                    'n': [2], 'image_size': ['2048x2048']}}})
        rows = check_parameters(catalog, model, 'edit', {'area': '2K', 'aspect_ratio': '16:9',
                                                         'num_images': 2, 'image_size': '2048x2048'})
        by_field = {r['field']: r for r in rows}
        self.assertEqual({r['field'] for r in rows if r['state'] == 'conflict'}, {'aspect_ratio'})
        for field in ('area', 'image_size', 'num_images'):
            self.assertEqual(by_field[field]['state'], 'supported')

    def test_probe_does_not_accept_partial_count_for_legacy_gateway(self):
        gateway = Gateway('https://gateway.example.test/v1', 'test-key')
        task = {'id': 'native-count', 'operation': 'generate', 'files': [],
                'params': {'model': 'minimax-h3-image', 'prompt': 'fixture', 'num_images': 2}}
        with patch('batch_image.provider.send', side_effect=[image_response(1), image_response(2)]):
            self.assertEqual(gateway.probe(task)['outcome'], 'unknown')
            record = gateway.probe(task)
        self.assertEqual(record['outcome'], 'transparent')
        self.assertEqual(record['images_checked'], 2)

    def test_probe_reports_actual_model_on_large_successful_image_response(self):
        gateway = Gateway('https://gateway.example.test/v1', 'test-key')
        task = {'id': 'actual-model', 'operation': 'generate', 'files': [],
                'params': {'model': 'image-alias', 'prompt': 'fixture'}}
        response = image_response(1, size=(144, 144), model='upstream-model')
        with patch('batch_image.provider.send', return_value=response):
            record = gateway.probe(task)
        self.assertEqual(record['outcome'], 'transparent')
        self.assertEqual(record.get('actual_model'), 'upstream-model')

    def test_runner_marks_legacy_gateway_response_complete_only_at_requested_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batch = Batch(root / 'run')
            tasks = [{'id': name, 'params': {'num_images': 2}} for name in ('partial', 'complete')]
            batch.init({'requests': tasks})

            partial, details, _ = process_response(batch, tasks[0], image_response(1), 'test-key')
            self.assertEqual((partial, details['expected_images'], details['saved_images']), ('uncertain', 2, 1))
            complete, details, _ = process_response(batch, tasks[1], image_response(2), 'test-key')
            self.assertEqual((complete, details['expected_images'], details['saved_images']), ('done', 2, 2))
            self.assertTrue((batch.images / 'complete' / '002.png').is_file())
