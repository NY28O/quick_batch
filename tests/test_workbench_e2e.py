import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))


class WorkbenchJourneyTest(unittest.TestCase):
    def test_frozen_images_can_be_submitted_restored_exported_and_cleaned(self):
        from batch_image.capabilities import Gateway
        from batch_image.manifest import read_json
        from batch_image.restore_run import compare_run, detect_batch, list_run_images, restore_run
        from batch_image.submission import execute_run, preview_run, run_status
        from batch_image.workbench import create_candidate_snapshot
        from batch_image.workbench_resources import cleanup_resources, copy_artifacts, list_resources

        def make_image(size, rectangle, color):
            png = BytesIO()
            image = Image.new('RGBA', size)
            ImageDraw.Draw(image).rectangle(rectangle, fill=color)
            image.save(png, 'PNG')
            return png.getvalue()

        returned = make_image((80, 80), (20, 18, 59, 57), '#f38c70')
        opaque = make_image((80, 80), (0, 0, 79, 79), '#272b37')
        payload = json.dumps({'data': [{'b64_json': base64.b64encode(image).decode('ascii')}
                                      for image in (returned, opaque)]}).encode('ascii')
        calls = []

        class MockGateway(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send_json(self, value):
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(value)))
                self.end_headers()
                self.wfile.write(value)

            def do_GET(self):
                calls.append(self.path)
                self.send_json(b'{"data":[{"id":"fixture-model","capabilities":{"operations":["edit"],"n":[2],"background":["transparent"]}}]}')

            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_json(payload)

        with TemporaryDirectory() as folder, ThreadingHTTPServer(('127.0.0.1', 0), MockGateway) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 1)
            try:
                root = Path(folder).resolve()
                gallery = root / 'library'
                workspace = root / 'workspace'
                batch = workspace / 'batches' / 'living-room'
                gallery.mkdir()
                source = gallery / '12-1.png'
                source.write_bytes(make_image((50, 40), (15, 11, 34, 30), '#678cc2'))
                create_candidate_snapshot(gallery, [{'id': '12-1', 'path': source.name}],
                                          {'name': '家居', 'prompt': '保留轮廓', 'params': {'n': 2}}, batch)
                self.assertEqual(calls, [])
                self.assertFalse((batch / 'runs').exists())

                endpoint = f'http://127.0.0.1:{server.server_port}/v1'
                gateway = Gateway(endpoint, 'local-fixture')
                preview = preview_run(batch, ['12-1'], endpoint, gateway.discover(), 'fixture-model', 'transparent', 2)
                self.assertEqual(preview['expected_images'], 2)
                self.assertNotIn('/v1/images/edits', calls)
                events = []
                result = execute_run(batch, preview, gateway, stop_event=Event(), on_event=events.append)
                run = result['run_id']
                self.assertEqual(result['counts'], {'done': 1})
                self.assertTrue(events)
                run_folder = batch / 'runs' / run
                self.assertFalse((run_folder / 'restore').exists())
                self.assertEqual(len(list_run_images(batch, run)), 2)
                detected = detect_batch(batch)
                self.assertEqual({row['detection_status'] for row in detected['rows']}, {'passed', 'anomaly'})
                self.assertFalse((run_folder / 'restore').exists())
                restore_run(batch, run)
                images = list_run_images(batch, run)
                self.assertEqual(sum(row['diagnostics']['passed'] for row in images), 1)
                alert = next(row for row in images if row['detection_status'] == 'anomaly')
                self.assertEqual(alert['diagnostics']['method'], 'contain')
                with Image.open(alert['restored_path']) as recovered:
                    self.assertEqual(recovered.size, (50, 40))
                    self.assertEqual(recovered.getpixel((25, 20)), (39, 43, 55, 255))
                checked = next(row for row in read_json(batch / 'detection-report.json')['rows']
                               if row['id'] == alert['id'])
                self.assertEqual(checked['restored_path'], alert['restored_path'])
                self.assertTrue((run_folder / 'restore-report.json').is_file())
                self.assertFalse((run_folder / 'compare').exists())
                compare_run(batch, run, [images[0]['id']])
                self.assertTrue((run_folder / 'compare').is_dir())

                recorded = list_resources(workspace)['items']
                picks = [row['id'] for row in recorded if row['kind'] == 'restore']
                target = root / 'exports'
                target.mkdir()
                keep = target / 'personal.png'
                keep.write_bytes(b'user file')
                export = copy_artifacts(workspace, picks, target)
                self.assertEqual(export['copied_images'], 2)
                cleaned = cleanup_resources(workspace, [export['files'][0]['id']])
                self.assertEqual(cleaned['deleted'], [export['files'][0]['id']])
                self.assertEqual(keep.read_bytes(), b'user file')
                self.assertTrue(source.is_file())
                self.assertEqual(run_status(batch, run)['counts'], {'done': 1})
                self.assertEqual(calls.count('/v1/images/edits'), 1)
            finally:
                server.shutdown()
