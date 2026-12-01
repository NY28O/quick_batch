import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))

from batch_image.capabilities import (Gateway, check_parameters, load_probe, save_probe)


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.TemporaryDirectory()
        self.addCleanup(self.cwd.cleanup)
        self.data = {
            'data': [
                {'id': 'm', 'capabilities': {
                    'operations': ['edit'], 'size': ['auto', '1024x1024'], 'quality': ['high'],
                    'n': {'min': 1, 'max': 2}, 'output_format': ['png', 'jpeg'],
                    'background': ['auto', 'transparent'], 'transparent_formats': ['png'],
                    'restrictions': [{'when': {'size': 'auto'}, 'allow': {'quality': ['high']}}],
                }},
                {'id': 'only-name'}, {'id': 'text-only', 'capabilities': {'operations': ['chat']}},
                {'id': 'only-name'}, {'id': ''},
            ], 'max_concurrency': 7,
        }
        self.calls = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, payload):
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def do_GET(self):
                owner.calls.append((self.path, self.headers.get('Authorization')))
                if owner.data is None and self.path == '/v1/models':
                    self.send_response(302)
                    self.send_header('Location', '/other/models')
                    self.end_headers()
                    return
                self._send(owner.data)

            def do_POST(self):
                owner.calls.append((self.path, self.headers.get('Authorization')))
                self.rfile.read(int(self.headers['Content-Length']))
                buffer = io.BytesIO()
                Image.new('RGBA', (4, 4), (1, 2, 3, 0)).save(buffer, format='PNG')
                self._send({'data': [{'b64_json': base64.b64encode(buffer.getvalue()).decode()}]})

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.gateway = Gateway(f'http://127.0.0.1:{server.server_port}/v1', 'test-key')

    def test_discovers_declared_models_only_and_gateway_limit(self):
        catalog = self.gateway.discover()
        self.assertEqual(set(catalog.models), {'m', 'only-name'})
        self.assertEqual(catalog.max_concurrency, 7)
        self.assertEqual(self.calls, [('/v1/models', 'Bearer test-key')])
        self.data = {'data': []}
        self.assertEqual(self.gateway.discover().models, {})
        self.data = {'message': 'not a model list'}
        with self.assertRaisesRegex(ValueError, '模型列表'):
            self.gateway.discover()

    def test_checks_known_values_and_defaults_without_assuming_missing_fields(self):
        catalog = self.gateway.discover()
        base = {'size': 'auto', 'quality': 'high', 'output_format': 'png', 'background': 'transparent'}
        known = {row['field']: row['state'] for row in check_parameters(catalog, 'm', 'edit', base)}
        for field in ('operation', 'size', 'quality', 'n', 'output_format', 'background', 'transparent_format'):
            self.assertEqual(known[field], 'supported')
        bad = {**base, 'size': 'auto', 'quality': 'low', 'output_format': 'jpeg', 'n': 3}
        conflicts = [row['field'] for row in check_parameters(catalog, 'm', 'generate', bad)
                     if row['state'] == 'conflict']
        for field in ('operation', 'quality', 'n', 'transparent_format', 'restriction'):
            self.assertIn(field, conflicts)
        self.assertEqual({row['state'] for row in check_parameters(catalog, 'only-name', 'edit', base)}, {'unknown'})
        self.assertEqual({row['state'] for row in check_parameters(catalog, 'missing', 'edit', base)}, {'conflict'})

    def test_transparency_probe_is_persisted_and_bound_to_effective_request(self):
        task = {'id': 'test', 'operation': 'generate', 'files': [],
                'params': {'model': 'only-name', 'prompt': 'test', 'quality': 'high', 'background': 'transparent'}}
        record = self.gateway.probe(task)
        self.assertEqual(record['outcome'], 'transparent')
        self.assertEqual(self.calls, [('/v1/images/generations', 'Bearer test-key')])
        batch = Path(self.cwd.name)
        save_probe(batch, record)
        self.assertEqual(load_probe(batch, self.gateway.endpoint, task), record)
        for changed in ({**task['params'], 'quality': 'low'}, {**task['params'], 'model': 'm'},
                        {**task['params'], 'background': 'opaque'}):
            self.assertIsNone(load_probe(batch, self.gateway.endpoint, {**task, 'params': changed}))
        self.assertIsNone(load_probe(batch, self.gateway.endpoint + '/other', task))
        for file in (batch / 'probes').glob('*.json'):
            self.assertNotIn('test-key', file.read_text(encoding='utf-8'))
        used = {**task, 'id': 'other', 'params': {**task['params'], 'prompt': 'other'}}
        second = self.gateway.probe(used)
        save_probe(batch, second)
        self.assertEqual(load_probe(batch, self.gateway.endpoint, task), record)
        self.assertEqual(load_probe(batch, self.gateway.endpoint, used), second)

    def test_model_list_is_not_carried_across_redirect(self):
        self.data = None
        with self.assertRaisesRegex(ValueError, '模型列表'):
            self.gateway.discover()
        self.assertEqual(self.calls, [('/v1/models', 'Bearer test-key')])


if __name__ == '__main__':
    unittest.main()
