import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))

from batch_image.capabilities import (Gateway, check_parameters, load_codex_gateway_config, load_probe, save_probe)
from batch_image.provider import Response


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

    def test_discovers_models_declaring_operations_as_enum(self):
        self.data = {'models': [
            {'id': 'edit-model', 'capabilities': {'operations': {'enum': ['edit']}}},
            {'id': 'chat-model', 'capabilities': {'operations': {'enum': ['chat']}}},
            {'id': 'disabled-model', 'capabilities': {'operations': False}},
        ]}
        catalog = self.gateway.discover()
        self.assertEqual(set(catalog.models), {'edit-model'})
        operation = check_parameters(catalog, 'edit-model', 'edit', {})[0]
        self.assertEqual(operation['state'], 'supported')

    def test_local_codex_uses_enabled_image_routes_separately_from_chat_catalog(self):
        self.data = {'data': [{'id': 'chat-main'}, {'id': 'gpt-image-listed', 'capabilities': {
            'operations': ['edit'], 'background': ['transparent'],
        }}, {'id': 'minimax-h3-image-excluded'}, {'id': 'gpt-image-chat-only', 'capabilities': {
            'operations': ['chat'],
        }}], 'max_concurrency': 7}
        self.write_codex_routes()
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            catalog = self.codex_gateway().discover()
        self.assertEqual(list(catalog.models), ['gpt-image-2.5-sunburst', 'mai-image-2.7', 'gpt-image-listed'])
        self.assertEqual(catalog.source, 'codex_plus_plus')
        self.assertEqual(catalog.max_concurrency, 7)
        status = check_parameters(catalog, 'gpt-image-listed', 'edit', {'background': 'transparent'})
        self.assertEqual(next(row['state'] for row in status if row['field'] == 'background'), 'supported')
        status = check_parameters(catalog, 'mai-image-2.7', 'edit', {'background': 'transparent'})
        self.assertEqual({row['state'] for row in status}, {'unknown'})
        self.assertEqual(self.calls, [('/gw/codex/v1/models', 'Bearer test-key')])

    def test_codex_image_selection_uses_the_exact_enabled_supplier(self):
        self.data = {'data': [{'id': 'gpt-image-listed'}]}
        self.write_codex_routes(provider_list='gpt-image-listed')
        path = Path(self.cwd.name) / '.codex-session-delete' / 'gateway.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        config['providers'][0]['relay']['name'] = 'Main'
        config['providers'][1]['relay'].update(name='Official', modelList='gpt-image-listed')
        config['bindings']['codex']['poolExclude'] = []
        config['imageModels'] = {'codex': 'excluded/gpt-image-listed'}
        path.write_text(json.dumps(config), encoding='utf-8')
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            official = self.codex_gateway().discover()
            self.assertEqual(official.image_selection, ('excluded', 'Official', 'gpt-image-listed'))
            config['bindings']['codex']['poolExclude'] = ['excluded']
            path.write_text(json.dumps(config), encoding='utf-8')
            hidden = self.codex_gateway().discover()
            self.assertEqual(hidden.image_selection, ('excluded', 'Official', 'gpt-image-listed'))
            self.assertIn('gpt-image-listed', hidden.models)
            config['bindings']['codex']['poolExclude'] = []
            config['imageModels']['codex'] = 'main/gpt-image-listed'
            path.write_text(json.dumps(config), encoding='utf-8')
            main = self.codex_gateway().discover()
            self.assertEqual(main.image_selection, ('main', 'Main', 'gpt-image-listed'))
            self.assertEqual(official.route_config_identity, main.route_config_identity)

    def test_explicit_codex_image_model_does_not_depend_on_pool_or_advertised_capabilities(self):
        self.data = {'data': [{'id': 'gpt-image-listed'}]}
        self.write_codex_routes(provider_list='gpt-image-listed')
        path = Path(self.cwd.name) / '.codex-session-delete' / 'gateway.json'
        config = json.loads(path.read_text(encoding='utf-8'))
        relay = config['providers'][1]['relay']
        relay.update(id='fixture:relay/with-slash', name='冰川GPT', modelList='nano-banana-2.1 nano-banana-2.0')
        config['bindings']['codex']['poolExclude'] = [relay['id']]
        config['imageModels'] = {'codex': f"{relay['id']}/nano-banana-2.1"}
        path.write_text(json.dumps(config), encoding='utf-8')

        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            catalog = self.codex_gateway().discover()
            self.assertEqual(catalog.image_selection, (relay['id'], '冰川GPT', 'nano-banana-2.1'))
            self.assertEqual(set(catalog.models), {'nano-banana-2.1', 'gpt-image-listed'})
            checks = check_parameters(catalog, 'nano-banana-2.1', 'edit', {})
            self.assertEqual(next(row['state'] for row in checks if row['field'] == 'operation'), 'unknown')

            self.data['data'].append({'id': 'nano-banana-2.1', 'capabilities': {'operations': ['edit']}})
            catalog = self.codex_gateway().discover()
            self.assertEqual(next(row['state'] for row in
                                  check_parameters(catalog, 'nano-banana-2.1', 'edit', {})
                                  if row['field'] == 'operation'), 'supported')

            config['providers'][1]['enabled'] = False
            path.write_text(json.dumps(config), encoding='utf-8')
            catalog = self.codex_gateway().discover()
            self.assertIsNone(catalog.image_selection)
            self.assertNotIn('nano-banana-2.1', catalog.models)

    def test_local_codex_route_changes_invalidate_probes_without_gateway_route_identity(self):
        self.data = {'data': [{'id': 'gpt-image-listed'}]}
        self.write_codex_routes(provider_list='gpt-image-listed', relay_token='relay-test-key')
        gateway = self.codex_gateway()
        batch = Path(self.cwd.name)
        task = {'id': 'codex-route', 'operation': 'generate', 'files': [],
                'params': {'model': 'gpt-image-listed', 'prompt': 'fixture'}}
        with patch('pathlib.Path.home', return_value=batch):
            first = gateway.discover()
            record = gateway.probe(task)
            self.assertEqual(record['outcome'], 'transparent')
            save_probe(batch, record)
            self.assertEqual(load_probe(batch, gateway.endpoint, task,
                                        route_config_identity=first.route_config_identity), record)
            self.assertEqual(gateway.discover().route_config_identity, first.route_config_identity)

            self.write_codex_routes(provider_list='gpt-image-listed', relay_id='alternate',
                                    relay_token='relay-next-key')
            second = gateway.discover()

        self.assertEqual(first.models, second.models)
        self.assertNotEqual(first.route_config_identity, second.route_config_identity)
        self.assertIsNone(load_probe(batch, gateway.endpoint, task,
                                     route_config_identity=second.route_config_identity))
        probe_file, = (batch / 'probes').glob('*.json')
        saved = probe_file.read_text(encoding='utf-8')
        self.assertNotIn('test-key', saved)
        self.assertNotIn('relay-test-key', saved)

    def test_local_codex_prefers_route_identity_returned_by_gateway(self):
        self.data = {'data': [{'id': 'gpt-image-listed'}], 'route_config_identity': 'reported'}
        self.write_codex_routes(provider_list='gpt-image-listed')
        gateway = self.codex_gateway()
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            self.assertEqual(gateway.discover().route_config_identity, 'reported')
            self.data.pop('route_config_identity')
            self.assertNotEqual(gateway.discover().route_config_identity, 'reported')

    def test_codex_routes_never_fall_back_to_chat_or_another_binding(self):
        self.data = {'data': [{'id': 'chat-main'}]}
        self.write_codex_routes(binding_token='other-key')
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            with self.assertRaisesRegex(ValueError, '桌面配置.*密钥'):
                self.codex_gateway().discover()
            self.write_codex_routes(provider_list='chat-only')
            catalog = self.codex_gateway().discover()
        self.assertEqual(catalog.source, 'codex_plus_plus')
        self.assertEqual(catalog.models, {})

    def test_normal_gateways_never_read_codex_routes(self):
        with patch('pathlib.Path.home', side_effect=AssertionError('普通网关不应读取 Codex++ 配置')):
            self.assertIn('only-name', self.gateway.discover().models)

    def test_load_codex_gateway_config_reads_applied_port_and_token(self):
        self.write_codex_routes()
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            endpoint, token = load_codex_gateway_config()
        self.assertEqual(endpoint, 'http://127.0.0.1:57321/gw/codex/v1')
        self.assertEqual(token, 'test-key')

    def test_load_codex_gateway_config_rejects_missing_or_invalid_binding(self):
        config = Path(self.cwd.name) / '.codex-session-delete' / 'gateway.json'
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({'bindings': {'codex': {'enabled': False}}}), encoding='utf-8')
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            with self.assertRaisesRegex(ValueError, '未启用网关模式'):
                load_codex_gateway_config()

        config.write_text(json.dumps({'bindings': {'codex': {'enabled': True, 'token': 'test-key',
                                                               'restore': {'appliedPort': 0}}}}),
                          encoding='utf-8')
        with patch('pathlib.Path.home', return_value=Path(self.cwd.name)):
            with self.assertRaisesRegex(ValueError, '端口'):
                load_codex_gateway_config()

    def codex_gateway(self):
        return Gateway(self.gateway.endpoint.removesuffix('/v1') + '/gw/codex/v1', 'test-key')

    def write_codex_routes(self, *, binding_token='test-key', provider_list=None, relay_id='main',
                           relay_token='relay-fixture'):
        def supplier(relay_id, enabled, names):
            return {'enabled': enabled, 'relay': {'id': relay_id, 'modelList': names}}

        config = Path(self.cwd.name) / '.codex-session-delete' / 'gateway.json'
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({
            'bindings': {'codex': {'enabled': True, 'token': binding_token, 'poolExclude': ['excluded'],
                                   'restore': {'appliedPort': 57321}}},
            'providers': [{**supplier(relay_id, True, provider_list if provider_list is not None else
                                    'chat-main\ngpt-image-2.5-sunburst\nmai-image-2.7\ngpt-image-listed\nmai-image-2.7\ngpt-image-chat-only'),
                           'apiKey': relay_token},
                          supplier('excluded', True, 'minimax-h3-image-excluded'),
                          supplier('disabled', False, 'doubao-seedream-5-5-261028')],
        }), encoding='utf-8')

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
        unknown_rows = check_parameters(catalog, 'only-name', 'edit', base)
        self.assertEqual({row['state'] for row in unknown_rows}, {'unknown'})
        self.assertEqual({row['field']: row.get('value') for row in unknown_rows},
                         {'operation': 'edit', 'size': 'auto', 'quality': 'high', 'n': 1,
                          'output_format': 'png', 'background': 'transparent',
                          'transparent_format': 'png', 'restriction': None})
        self.assertEqual({row['state'] for row in check_parameters(catalog, 'missing', 'edit', base)}, {'conflict'})

    def test_form_options_follow_model_and_transparent_format_declarations(self):
        from batch_image.capabilities import parameter_options

        catalog = self.gateway.discover()
        self.assertEqual(parameter_options(catalog, 'm', {'background': 'transparent'}), {
            'size': ['auto', '1024x1024'], 'quality': ['high'], 'n': [1, 2],
            'output_format': ['png'], 'background': ['transparent'],
        })
        self.assertEqual(parameter_options(catalog, 'only-name'),
                         dict.fromkeys(('size', 'quality', 'n', 'output_format', 'background')))
        restricted = catalog.models['m']['capabilities']
        restricted['background'] = ['auto']
        restricted['quality'] = ['low', 'high']
        options = parameter_options(catalog, 'm', {'size': 'auto'})
        self.assertEqual(options['background'], [])
        self.assertEqual(options['quality'], ['high'])

    def test_known_jpeg_cannot_be_confirmed_as_transparent_even_without_declarations(self):
        checks = check_parameters(self.gateway.discover(), 'only-name', 'edit',
                                  {'background': 'transparent', 'output_format': 'jpeg'})
        self.assertIn(('transparent_format', 'conflict'), [(row['field'], row['state']) for row in checks])

    def test_transparency_is_unavailable_when_declared_formats_cannot_carry_alpha(self):
        from batch_image.capabilities import parameter_options

        catalog = self.gateway.discover()
        cap = catalog.models['m']['capabilities']
        cap['output_format'] = ['jpeg']
        self.assertEqual(parameter_options(catalog, 'm')['background'], [])
        checks = check_parameters(catalog, 'm', 'edit', {'background': 'transparent'})
        self.assertIn(('transparent_format', 'conflict'), [(row['field'], row['state']) for row in checks])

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

    def test_probe_is_invalidated_when_route_changes_and_records_actual_model(self):
        gateway = Gateway(self.gateway.endpoint, 'test-key', route_alias='route-a',
                          route_config_identity='config-a')
        task = {'id': 'route-test', 'operation': 'generate', 'files': [],
                'params': {'model': 'only-name', 'prompt': 'test', 'n': 1}}
        response = Response(200, b'{"model":"upstream-model","data":[]}', None, None)
        with patch('batch_image.provider.send', return_value=response):
            record = gateway.probe(task)
        self.assertEqual(record['actual_model'], 'upstream-model')
        self.assertEqual(record['route_alias'], 'route-a')
        self.assertEqual(record['route_config_identity'], 'config-a')
        batch = Path(self.cwd.name)
        save_probe(batch, record)
        self.assertEqual(load_probe(batch, gateway.endpoint, task,
                                    route_alias='route-a', route_config_identity='config-a'), record)
        self.assertIsNone(load_probe(batch, gateway.endpoint, task,
                                     route_alias='route-b', route_config_identity='config-a'))


if __name__ == '__main__':
    unittest.main()
