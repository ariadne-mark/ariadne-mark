"""An unreadable registry limits recovery only; the ID and C2PA result stay visible."""
import contextlib
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from ariadne_mark.public_verifier import public_report
from ariadne_mark.registry import Registry
from tests.verification.test_evidence_contract import A, B, QScanner, SIGNED_A, SampledDecoder, UNSIGNED, ids, run


def record():
    from datetime import datetime, timezone
    from ariadne_mark.provenance import Action, GenerativeSystem, MediaKind, ProvenanceRecord
    return ProvenanceRecord.create(publisher='Test publisher', system=GenerativeSystem('Test system', '1'), media_kind=MediaKind.VIDEO,
                                   action=Action.CREATED, created_at=datetime(2026, 12, 1, tzinfo=timezone.utc))


def broken(folder, case):
    """The failure cases of the 23 December experiment E4, on real SQLite files."""
    path = Path(folder) / 'registry.sqlite3'
    if case == 'garbage_file':
        path.write_bytes(b'not a database' * 100)
    elif case == 'no_tables':
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE other (x)')
            db.commit()
    elif case == 'damaged_after_open':
        Registry(path).add(A, record(), '0' * 64, {})
        data = bytearray(path.read_bytes())
        data[4096:] = b'\xff' * (len(data) - 4096)
        path.write_bytes(data)
    return path


CASES = ('file_missing', 'garbage_file', 'no_tables', 'damaged_after_open')


class VerificationTests(unittest.TestCase):
    def test_every_failure_keeps_id_and_signature(self):
        for case in CASES:
            with self.subTest(case), tempfile.TemporaryDirectory() as folder:
                registry = Registry(broken(folder, case), read_only=True, probe=False)
                report = run(SIGNED_A, QScanner([A, A] + [None] * 238), registry=registry)
                self.assertEqual((report['watermark']['status'], report['watermark']['token']), ('recovered_claim', A))
                self.assertEqual(report['c2pa']['status'], 'verified_claim')
                self.assertEqual((report['recovery']['status'], report['recovery']['reason']), ('registry_unavailable', 'registry_error'))
                self.assertNotIn(folder, json.dumps(report))
                self.assertTrue(report['label'].endswith('; registry unavailable'))

    def test_locked_registry_waits_three_seconds_not_thirty(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'registry.sqlite3'
            Registry(path).add(A, record(), '0' * 64, {})
            with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as holder:
                holder.execute('BEGIN EXCLUSIVE')
                started = time.monotonic()
                report = run(UNSIGNED, QScanner([A, A] + [None] * 238), registry=Registry(path, read_only=True, probe=False))
                waited = time.monotonic() - started
            self.assertEqual((report['recovery']['status'], report['recovery']['reason']), ('registry_unavailable', 'registry_busy'))
            self.assertEqual(report['watermark']['token'], A)
            self.assertTrue(2 < waited < 8, waited)

    def test_unknown_unconfigured_and_unavailable_differ(self):
        scan = lambda: QScanner([A, A] + [None] * 238)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'registry.sqlite3'
            Registry(path)
            unknown = run(UNSIGNED, scan(), registry=Registry(path, read_only=True))['recovery']
            missing = run(UNSIGNED, scan(), registry=Registry(Path(folder) / 'none.sqlite3', read_only=True, probe=False))['recovery']
        absent = run(UNSIGNED, scan())['recovery']
        no_mark = run(UNSIGNED, QScanner([None] * 240), registry=object())
        self.assertEqual([unknown['status'], missing['status'], absent['status'], absent['reason']],
                         ['unknown_id', 'registry_unavailable', 'not_attempted', 'registry_not_configured'])
        self.assertEqual((no_mark['watermark']['status'], no_mark['recovery']), ('not_found', {'status': 'not_attempted'}))

    def test_several_ids_share_one_failed_lookup(self):
        calls = []

        class Down:
            def get(self, token):
                calls.append(token)
                raise sqlite3.OperationalError('database is locked')
        report = run(UNSIGNED, QScanner([A, A] + [None] * 238), SampledDecoder({180: B, 239: B}), registry=Down())
        self.assertEqual(set(ids(report)), {A, B})
        self.assertEqual([row['reason'] for row in report['recovery']['per_id']], ['registry_busy', 'not_retried'])
        self.assertEqual(len(calls), 1)
        public = public_report(report)['recovery']['per_id']
        self.assertEqual({row['status'] for row in public}, {'registry_unavailable'})

    def test_manifest_store_failure_keeps_the_record(self):
        class Half:
            def get(self, token): return {'record': {'action': 'created'}, 'sha256': '0' * 64}
            def get_manifest(self, *, token): raise self.error
        for error, reason in ((sqlite3.DatabaseError('/secret/path'), 'registry_error'), (ValueError('hash'), 'manifest_integrity_failed')):
            with self.subTest(reason):
                registry = Half()
                registry.error = error
                recovery = run(UNSIGNED, QScanner([A, A] + [None] * 238), registry=registry)['recovery']
                self.assertEqual(recovery['status'], 'found')
                self.assertEqual(recovery['manifest'], {'status': 'not_checked', 'reason': reason})

    def test_registry_that_returns_is_used_again(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'registry.sqlite3'
            registry = Registry(path, read_only=True, probe=False)
            scan = lambda: run(UNSIGNED, QScanner([A, A] + [None] * 238), registry=registry)['recovery']['status']
            self.assertEqual(scan(), 'registry_unavailable')
            Registry(path).add(A, record(), '0' * 64, {})
            self.assertEqual(scan(), 'found')


class RegistryTests(unittest.TestCase):
    def test_only_a_reader_can_skip_the_opening_check(self):
        with self.assertRaises(ValueError):
            Registry(Path('unused.sqlite3'), probe=False)
        for case in CASES[:3]:
            with self.subTest(case), tempfile.TemporaryDirectory() as folder, self.assertRaises(sqlite3.Error):
                Registry(broken(folder, case), read_only=True)

    def test_a_failed_read_closes_its_connection(self):
        opened, original = [], Registry._open

        def tracked(path, mode):
            opened.append(original(path, mode))
            return opened[-1]
        for case in CASES[1:]:
            with self.subTest(case), tempfile.TemporaryDirectory() as folder:
                registry = Registry(broken(folder, case), read_only=True, probe=False)
                opened.clear()
                with patch.object(Registry, '_open', staticmethod(tracked)), self.assertRaises(sqlite3.Error):
                    registry.get(A)
                self.assertTrue(opened)
                for db in opened:
                    with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed'):
                        db.execute('SELECT 1')


class CliTests(unittest.TestCase):
    def call(self, *arguments, report=None):
        from ariadne_mark import cli
        out, err = io.StringIO(), io.StringIO()
        with patch('ariadne_mark.pipeline.SDK.check_runtime'), patch('ariadne_mark.pipeline.SDK.verify', return_value=report), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main([str(a) for a in arguments]), out.getvalue(), err.getvalue()

    def test_verify_prints_the_report_and_exits_2(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Registry(broken(folder, 'file_missing'), read_only=True, probe=False)
            report = run(UNSIGNED, QScanner([A, A] + [None] * 238), registry=registry)
            code, out, err = self.call('verify', Path(folder) / 'x.mp4', '--registry', registry.path, report=report)
            self.assertEqual((code, err), (2, ''))
            self.assertEqual(json.loads(out)['watermark']['token'], A)

    def test_recover_and_mark_stop_without_a_traceback(self):
        for case in CASES[:3]:
            with self.subTest(case), tempfile.TemporaryDirectory() as folder:
                path = broken(folder, case)
                code, out, err = self.call('recover', Path(folder) / 'x.mp4', Path(folder) / 'x.c2pa', '--registry', path)
                self.assertEqual((code, out, json.loads(err)['error']), (2, '', 'RegistryUnavailable'))
                self.assertNotIn(folder, err)


class ServerTests(unittest.TestCase):
    def get(self, registry):
        from ariadne_mark.server import make_server

        class Stub:
            trust_anchors = None
        Stub.registry = registry
        server = make_server(Stub(), port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{server.server_address[1]}/records/{A}', timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)
        finally:
            server.shutdown()
            server.server_close()

    def test_records_separates_the_three_cases(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'registry.sqlite3'
            self.assertEqual(self.get(Registry(path, read_only=True, probe=False)), (503, {'status': 'not_checked', 'error': 'registry_unavailable'}))
            Registry(path)
            self.assertEqual(self.get(Registry(path, read_only=True)), (404, {'status': 'unknown_id'}))
        self.assertEqual(self.get(None), (503, {'status': 'not_checked', 'error': 'registry_not_configured'}))


if __name__ == '__main__':
    unittest.main()
