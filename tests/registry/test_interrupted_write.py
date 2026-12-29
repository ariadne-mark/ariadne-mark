"""A killed export must not keep a read-only verifier from starting."""
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from ariadne_mark.registry import Registry
from tests.provenance.test_records import example_record

OLD, NEW = '014d000000000001', '014d000000000002'
# The real connection of a writer, killed after it changed the database file
# and before its commit. A small page cache makes that moment certain.
WRITER = '''
import sys, time
from pathlib import Path
from ariadne_mark.registry import Registry
with Registry(Path(sys.argv[1])).connect() as db:
    db.execute('PRAGMA cache_size=5')
    db.execute("UPDATE assets SET receipt=?", ('x' * 100000,))
    db.execute("INSERT INTO assets VALUES (?,?,?,?,?)", (sys.argv[2], 'other', '{}', '0' * 64, 'y' * 3000000))
    print('written', flush=True)
    time.sleep(60)
'''


@unittest.skipUnless(os.name == 'posix', 'uses SIGKILL')
class InterruptedWriteTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / 'registry.sqlite'
        self.record = example_record()
        Registry(self.path).add(OLD, self.record, '1' * 64, {'kept': True})

    def interrupt(self):
        process = subprocess.Popen([sys.executable, '-c', WRITER, str(self.path), NEW], stdout=subprocess.PIPE)
        self.assertEqual(process.stdout.readline(), b'written\n')
        process.send_signal(signal.SIGKILL); process.wait(); process.stdout.close()

    def files(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.iterdir()}

    def test_a_read_only_registry_opens_and_shows_only_committed_rows(self):
        self.interrupt()
        before = self.files()
        self.assertEqual(len(before), 2)  # the database and its journal
        registry = Registry(self.path, read_only=True)
        self.assertEqual(registry.get(OLD), {'record': self.record.to_dict(), 'sha256': '1' * 64})
        self.assertIsNone(registry.get(NEW))
        self.assertEqual(self.files(), before)  # a reader changes nothing

    def test_a_running_reader_follows_the_next_export(self):
        reader = Registry(self.path, read_only=True)
        self.interrupt()
        self.assertTrue(reader.contains(OLD))
        Registry(self.path).add(NEW, example_record(), '2' * 64, {})
        self.assertEqual(reader.get(NEW)['sha256'], '2' * 64)

    def test_a_read_only_registry_still_needs_a_database(self):
        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            Registry(self.folder / 'missing.sqlite', read_only=True)


if __name__ == '__main__':
    unittest.main()
