"""Internal failures are 503 and visible to the operator without request data."""
import contextlib
import http.client
import io
from importlib.resources import files
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from ariadne_mark.errors import UnsupportedMedia
from ariadne_mark.isolated_verifier import IsolatedVerifier
from ariadne_mark.server import make_server

PRIVATE_TEXT = 'alice@example.org'
FIELDS = {'kind', 'at', 'status', 'stage', 'error', 'seconds'}
READY = '''
import os,sys
from pathlib import Path
from ariadne_mark.verifier_worker import read_message,send_message
read_message(sys.stdin.buffer);send_message(sys.stdout.buffer,{'ready':True})
while True:
 command=read_message(sys.stdin.buffer);body=Path(command['path']).read_bytes()
'''


class OperatorLogTests(unittest.TestCase):
    def ask(self, sdk, body=b'fixture', path='/verify?format=png', method='POST', **options):
        """Return status, answer and the operator log lines of one request."""
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            server = make_server(sdk, port=0, **options)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            try:
                connection = http.client.HTTPConnection(*server.server_address, timeout=8)
                connection.request(method, path, body=body)
                response = connection.getresponse()
                status, answer = response.status, response.read()
                connection.close()
            finally:
                server.shutdown(); server.server_close(); thread.join()
        text = log.getvalue()
        self.assertNotIn(PRIVATE_TEXT, text)
        self.assertNotIn('127.0.0.1', text)
        self.assertNotIn('upload.', text)
        self.assertNotIn(PRIVATE_TEXT.encode(), answer)
        return status, json.loads(answer), [json.loads(line) for line in text.splitlines()]

    def sdk(self, error):
        def verify(self, path):
            raise error
        return type('SDK', (), {'verify': verify})()

    def test_an_internal_failure_is_503_with_stage_class_and_duration(self):
        status, answer, log = self.ask(self.sdk(RuntimeError(PRIVATE_TEXT)))
        self.assertEqual((status, answer), (503, {'error': 'verifier_internal_error', 'status': 'not_checked'}))
        self.assertEqual(len(log), 1)
        self.assertEqual(set(log[0]), FIELDS)
        self.assertEqual({k: log[0][k] for k in ('kind', 'status', 'stage', 'error')},
                         {'kind': 'verifier_failure', 'status': 503, 'stage': 'inference', 'error': 'RuntimeError'})
        self.assertGreaterEqual(log[0]['seconds'], 0)

    def test_a_timeout_inside_the_service_is_not_blamed_on_the_upload(self):
        status, answer, log = self.ask(self.sdk(TimeoutError(PRIVATE_TEXT)))
        self.assertEqual((status, answer['error'], log[0]['error']), (503, 'verifier_internal_error', 'TimeoutError'))

    def test_an_unsupported_file_stays_422_and_is_not_logged(self):
        status, answer, log = self.ask(self.sdk(UnsupportedMedia(PRIVATE_TEXT)))
        self.assertEqual((status, answer['error'], log), (422, 'verification_failed', []))

    def test_a_registry_failure_is_logged_by_class_only(self):
        class Registry:
            def get(self, token): raise OSError(PRIVATE_TEXT)
        sdk = self.sdk(None); type(sdk).registry = Registry()
        status, _, log = self.ask(sdk, body=None, path='/records/014d123456789abc', method='GET')
        self.assertEqual((status, log[0]['stage'], log[0]['error']), (503, 'registry', 'OSError'))

    def test_a_check_without_the_registry_is_answered_and_logged_once(self):
        for recovery, reason in (({'status': 'registry_unavailable', 'reason': 'registry_busy'}, 'registry_busy'),
                                 ({'status': 'per_id', 'per_id': [{'status': 'registry_unavailable', 'reason': 'another_code'},
                                                                 {'status': 'registry_unavailable', 'reason': 'not_retried'}]}, 'unknown'),
                                 ({'status': 'not_attempted'}, None)):
            with self.subTest(reason):
                report = {'label': 'x', 'c2pa': {'status': 'not_found'}, 'watermark': {'status': 'not_found'}, 'recovery': recovery}
                sdk = type('SDK', (), {'verify': lambda self, path: report})()
                status, _, log = self.ask(sdk)
                self.assertEqual((status, [(r['status'], r['stage'], r['error']) for r in log]),
                                 (200, [(200, 'registry', reason)] if reason else []))

    def test_a_failed_manifest_lookup_after_a_content_check_is_logged(self):
        class Registry:
            def get_manifest(self, **query): raise OSError(PRIVATE_TEXT)
        report = {'watermark': {'status': 'recovered_claim', 'token': '014d123456789abc'}}
        sdk = type('SDK', (), {'verify': lambda self, path: report, 'registry': Registry()})()
        status, answer, log = self.ask(sdk, path='/matches/byContent?format=png', public_manifests=True)
        self.assertEqual((status, answer), (503, {'error': 'manifest_store_unavailable'}))
        self.assertEqual([(r['stage'], r['error']) for r in log], [('registry', 'OSError')])

    @unittest.skipUnless(os.name == 'posix', 'qualified worker isolation is POSIX')
    def test_worker_failures_name_their_stage(self):
        cases = {
            'handled': (READY + " send_message(sys.stdout.buffer,{'id':command['id'],'error':'verification_failed','error_class':'OperationalError'})", 503, 'worker', 'OperationalError', None),
            'unsupported': (READY + " send_message(sys.stdout.buffer,{'id':command['id'],'error':'unsupported_media'})", 422, None, None, None),
            'forged class': (READY + f" send_message(sys.stdout.buffer,{{'id':command['id'],'error':'verification_failed','error_class':'{PRIVATE_TEXT}'}})", 503, 'worker', 'unknown', None),
            'raised': (READY + f" raise KeyError('{PRIVATE_TEXT}')", 503, 'worker_channel', 'KeyError', 1),
            'killed': (READY + " os.kill(os.getpid(),9)", 503, 'worker_channel', 'unknown', -9),
            'startup': (f"raise ImportError('{PRIVATE_TEXT}\\nalice: second line')", 503, 'worker_start', 'ImportError', 1),
        }
        for name, (code, expected, stage, error, code_out) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                script = Path(folder) / 'worker.py'; script.write_text(code)
                verifier = IsolatedVerifier(timeout=5, _command=[sys.executable, str(script)])
                verifier.check_runtime = lambda: None
                try:
                    status, answer, log = self.ask(verifier)
                finally:
                    verifier.close()
                self.assertEqual(status, expected)
                self.assertEqual(answer['status'], 'not_checked')
                if stage is None:
                    self.assertEqual(log, [])
                    continue
                self.assertEqual((log[0]['stage'], log[0]['error'], log[0].get('worker_exit')), (stage, error, code_out))

    @unittest.skipUnless(os.name == 'posix', 'qualified worker isolation is POSIX')
    def test_a_deadline_is_logged_as_504(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'worker.py'; script.write_text(READY + " import time;time.sleep(30)")
            verifier = IsolatedVerifier(timeout=1, _command=[sys.executable, str(script)])
            verifier.check_runtime = lambda: None
            try:
                status, _, log = self.ask(verifier)
            finally:
                verifier.close()
        self.assertEqual((status, log[0]['status'], log[0]['error']), (504, 504, 'VerificationTimeout'))

    def test_edge_logs_only_failed_requests_without_request_data(self):
        nginx = files('ariadne_mark').joinpath('kit_assets', 'nginx.conf').read_text()
        line = next(l for l in nginx.splitlines() if 'log_format edge_failure' in l)
        for variable in ('remote_addr', 'request ', 'request_uri', 'uri', 'args', 'http_', 'host'):
            self.assertNotIn('$' + variable, line)
        self.assertIn('access_log /dev/stdout edge_failure if=$edge_failed;', nginx)


if __name__ == '__main__':
    unittest.main()
