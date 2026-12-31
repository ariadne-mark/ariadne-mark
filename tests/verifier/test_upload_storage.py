"""Temporary space follows the upload limit; a shortage is a clear 503."""
import contextlib
import errno
import http.client
import io
from importlib.resources import files
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ariadne_mark import kit
from ariadne_mark.server import make_server, temporary_space_mb

MB = 1024 * 1024


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        outer = self
        class SDK:
            def verify(self, path):
                outer.calls.append(path)
                return {'label': 'ok'}
        self.log = io.StringIO()
        redirect = contextlib.redirect_stderr(self.log); redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.server = make_server(SDK(), port=0, max_upload_mb=2)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True); thread.start()
        self.addCleanup(thread.join); self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)

    def post(self, size):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request('POST', '/verify?format=png', body=b'x' * size)
            response = connection.getresponse()
            return response.status, response.getheader('Retry-After'), json.loads(response.read())
        finally:
            connection.close()

    def test_a_shortage_is_reported_before_the_body_is_read(self):
        with patch('shutil.disk_usage', return_value=SimpleNamespace(free=MB)):
            status, retry, answer = self.post(1000 * 1000)
        self.assertEqual((status, answer), (503, {'error': 'temporary_storage_full', 'status': 'not_checked'}))
        self.assertGreater(int(retry), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(json.loads(self.log.getvalue())['stage'], 'storage')
        self.assertEqual(self.post(1000)[0], 200)  # the slot was released

    def test_a_disk_that_fills_during_the_upload_is_the_same_answer(self):
        with patch('ariadne_mark.server.tempfile.TemporaryDirectory', side_effect=OSError(errno.ENOSPC, 'private path')):
            status, _, answer = self.post(1000)
        self.assertEqual((status, answer['error']), (503, 'temporary_storage_full'))
        self.assertNotIn('private path', self.log.getvalue())

    def test_space_promised_to_other_uploads_is_not_promised_twice(self):
        import socket, time
        free = SimpleNamespace(free=kitless_reserve() + 2 * MB)
        with patch('shutil.disk_usage', return_value=free):
            slow = socket.create_connection(self.server.server_address, timeout=5)
            slow.sendall(b'POST /verify?format=png HTTP/1.0\r\nContent-Length: %d\r\n\r\nx' % (3 * MB // 2))
            time.sleep(.2)
            self.assertEqual(self.post(MB)[0], 503)
            slow.close(); time.sleep(.3)
            self.assertEqual(self.post(MB)[0], 200)


def kitless_reserve():
    from ariadne_mark.server import TEMPORARY_RESERVE
    return TEMPORARY_RESERVE


class SizingTests(unittest.TestCase):
    def test_all_slots_can_hold_a_file_of_the_largest_allowed_size(self):
        for limit in (1, 128, 512):
            self.assertGreater(temporary_space_mb(limit), limit * 4)

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'requires reports extra')
    def test_kit_derives_the_verifier_tmpfs_and_memory_from_the_limit(self):
        compose = files('ariadne_mark').joinpath('kit_assets', 'compose.yaml').read_text()
        self.assertIn('size=${KIT_TMP_MB:?', compose)
        self.assertIn('mem_limit: ${KIT_VERIFIER_MEMORY_MB:?', compose)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'kit'
            kit.initialize(root, publisher='Fixture', system='Fixture', system_version='1', development=True)
            def env():
                return dict(l.split('=', 1) for l in (root / '.env').read_text().splitlines())
            first = env()
            self.assertEqual(int(first['KIT_TMP_MB']), temporary_space_mb(128))
            config = json.loads((root / 'config/kit.json').read_text())
            config['max_upload_mb'] = 512
            (root / 'config/kit.json').write_text(json.dumps(config))
            self.assertTrue(any(w['code'] == 'temporary_space_too_small' for w in kit.check(root)['warnings']))
            kit.render(root)
            second = env()
            self.assertEqual(int(second['KIT_TMP_MB']), temporary_space_mb(512))
            # tmpfs pages count towards the container's memory limit.
            self.assertEqual(int(second['KIT_VERIFIER_MEMORY_MB']) - int(first['KIT_VERIFIER_MEMORY_MB']),
                             temporary_space_mb(512) - temporary_space_mb(128))
            self.assertEqual({k: v for k, v in first.items() if k not in ('KIT_TMP_MB', 'KIT_VERIFIER_MEMORY_MB')},
                             {k: v for k, v in second.items() if k not in ('KIT_TMP_MB', 'KIT_VERIFIER_MEMORY_MB')})
            self.assertFalse(any(w['code'] == 'temporary_space_too_small' for w in kit.check(root)['warnings']))


if __name__ == '__main__':
    unittest.main()
