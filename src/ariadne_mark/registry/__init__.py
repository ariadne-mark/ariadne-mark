"""Optional durable SQLite provenance/manifest lookup; IDs are not authentication."""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
from ariadne_mark.provenance import ProvenanceRecord
from ariadne_mark.watermark import valid_token


class Registry:
    def __init__(self, path: Path, *, read_only=False, probe=True):
        """``probe=False`` (read-only) defers every check to the first lookup.

        Verification uses it: an unreadable registry then limits recovery only,
        never the watermark and C2PA results of the same file.
        """
        self.path = Path(path).resolve()
        self.read_only = read_only
        self._lock, self._copy = threading.Lock(), None
        if not probe:
            if not read_only:
                raise ValueError('Only a read-only registry can skip its opening check')
        elif read_only:
            with self.connect() as db:
                db.execute("SELECT token FROM assets LIMIT 0")
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS assets (token TEXT PRIMARY KEY, asset_id TEXT UNIQUE NOT NULL, record TEXT NOT NULL, sha256 TEXT NOT NULL, receipt TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS manifests (token TEXT PRIMARY KEY REFERENCES assets(token), manifest_id TEXT UNIQUE NOT NULL, store BLOB NOT NULL, store_sha256 TEXT NOT NULL, algorithm TEXT NOT NULL, public INTEGER NOT NULL CHECK(public IN (0,1)))")

    @contextmanager
    def connect(self):
        # sqlite3's transaction context does not close a connection by itself.
        with closing(self._reader() if self.read_only else self._open(self.path, 'rwc')) as db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA query_only=ON' if self.read_only else 'PRAGMA synchronous=FULL')
            with db:
                yield db

    @staticmethod
    def _open(path, mode):
        # A reader waits briefly for a busy database; an export keeps the long wait.
        return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=3 if mode == 'ro' else 30)

    def _reader(self):
        db = self._open(self.path, 'ro')
        try:
            db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
            return db
        except sqlite3.Error as exc:  # a damaged file raises DatabaseError
            db.close()
            # A writer was killed during its commit. SQLite must roll its
            # journal back first, and a read-only reader is not allowed to.
            if exc.sqlite_errorcode != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            return self._open(self._rolled_back_copy(), 'ro')

    def _rolled_back_copy(self):
        """Roll back in a private copy until the next writer repairs the file.

        The original is never changed. A copy taken while a writer was active
        is discarded: both files must be the same before and after copying.
        """
        files = self.path, self.path.with_name(self.path.name + '-journal')

        def state():
            return [(s.st_ino, s.st_size, s.st_mtime_ns) for s in map(Path.stat, files)]
        with self._lock:
            before = state()
            if self._copy is None or self._copy[0] != before:
                folder = tempfile.TemporaryDirectory(prefix='ariadne-registry-')
                for file in files:
                    shutil.copyfile(file, Path(folder.name) / file.name)
                if state() != before:
                    raise sqlite3.OperationalError('Registry changed while it was read; try again')
                copy = Path(folder.name) / self.path.name
                with closing(self._open(copy, 'rw')) as db:
                    db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
                self._copy = before, copy, folder
            return self._copy[1]

    def contains(self, token):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM assets WHERE token=?", (token,)).fetchone() is not None

    def contains_asset(self, asset_id):
        """Early answer only; the UNIQUE constraint in ``add`` stays decisive."""
        with self.connect() as db:
            return db.execute("SELECT 1 FROM assets WHERE asset_id=?", (str(asset_id),)).fetchone() is not None

    def add(self, token: str, record: ProvenanceRecord, sha256: str, receipt: dict, manifest=None):
        """Commit the record and optional final binary manifest atomically.

        An identical retry succeeds. A changed record, asset, receipt, manifest
        or publication choice never silently replaces an existing association.
        """
        if self.read_only:
            raise PermissionError('Verification registry is read-only')
        if not valid_token(token):
            raise ValueError('Invalid token')
        bundle = None
        if manifest is not None:
            from ariadne_mark.softbinding import ALGORITHMS, MAX_MANIFEST_BYTES, manifest_id_valid
            if (not isinstance(manifest, dict) or set(manifest) != {'id','bytes','algorithm','public'}
                    or not manifest_id_valid(manifest['id']) or manifest['algorithm'] not in ALGORITHMS.values()
                    or not isinstance(manifest['bytes'], bytes) or not 0 < len(manifest['bytes']) <= MAX_MANIFEST_BYTES
                    or type(manifest['public']) is not bool):
                raise ValueError('Invalid manifest bundle')
            bundle = (manifest['id'], manifest['bytes'], hashlib.sha256(manifest['bytes']).hexdigest(),
                      manifest['algorithm'], int(manifest['public']))
        with self.connect() as db:
            old = db.execute('SELECT asset_id,record,sha256,receipt FROM assets WHERE token=?', (token,)).fetchone()
            if old is not None:
                same = (old[0] == str(record.asset_id) and json.loads(old[1]) == record.to_dict()
                        and old[2] == sha256 and json.loads(old[3]) == receipt)
                previous = db.execute('SELECT manifest_id,store,store_sha256,algorithm,public FROM manifests WHERE token=?', (token,)).fetchone()
                if not same or previous != bundle:
                    raise ValueError('Conflicting immutable registry entry')
                return
            db.execute('INSERT INTO assets VALUES (?,?,?,?,?)', (token, str(record.asset_id), record.to_json(), sha256, json.dumps(receipt)))
            if bundle is not None:
                db.execute('INSERT INTO manifests VALUES (?,?,?,?,?,?)', (token, *bundle))

    def remove(self, token, sha256):
        """Rollback only this export's row and manifest, in one transaction."""
        if self.read_only:
            raise PermissionError('Verification registry is read-only')
        with self.connect() as db:
            db.execute('DELETE FROM manifests WHERE token=? AND EXISTS (SELECT 1 FROM assets WHERE token=? AND sha256=?)', (token, token, sha256))
            db.execute('DELETE FROM assets WHERE token=? AND sha256=?', (token, sha256))

    def get(self, token):
        if not valid_token(token):
            return None
        with self.connect() as db:
            row = db.execute('SELECT record,sha256 FROM assets WHERE token=?', (token,)).fetchone()
        return {'record': json.loads(row[0]), 'sha256': row[1]} if row else None

    def get_manifest(self, *, token=None, manifest_id=None, public_only=False):
        if (token is None) == (manifest_id is None):
            raise ValueError('Supply exactly one manifest identifier or token')
        from ariadne_mark.softbinding import manifest_id_valid
        if token is not None and not valid_token(token) or manifest_id is not None and not manifest_id_valid(manifest_id):
            return None
        with self.connect() as db:
            # Old databases remain readable; their records have no stored manifest.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manifests'").fetchone():
                return None
            field, value = ('token', token) if token is not None else ('manifest_id', manifest_id)
            row = db.execute('SELECT token,manifest_id,store,store_sha256,algorithm,public FROM manifests WHERE '
                             + field + '=?' + (' AND public=1' if public_only else ''), (value,)).fetchone()
        if row is None:
            return None
        if hashlib.sha256(row[2]).hexdigest() != row[3]:
            raise ValueError('Manifest store integrity check failed')
        return dict(zip(('token','id','bytes','sha256','algorithm','public'), row))
