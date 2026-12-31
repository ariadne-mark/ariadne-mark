"""An asset_id that is already registered is refused before any encoding."""
import shutil
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from ariadne_mark.errors import AriadneError
from ariadne_mark.pipeline import SDK
from ariadne_mark.registry import Registry
from ariadne_mark.signing import SigningIdentity
from tests.provenance.test_records import example_record

OLD, NEW = '014d000000000001', '014d000000000002'


class Image:
    def getbands(self): return ('R', 'G', 'B')
    def save(self, path, *args, **kwargs): Path(path).write_bytes(b'content')


class Marker:
    encoded = 0

    def encode(self, image, token):
        self.encoded += 1
        return image


class EarlyAssetCheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.registry = Registry(self.path / 'registry.sqlite')
        self.record = example_record()
        (self.path / 'in.png').write_bytes(b'source')

    def mark(self, registry):
        marker = Marker()
        checked = {'c2pa': {'status': 'verified_claim', 'token': NEW, 'record': self.record.to_dict()},
                   'watermark': {'status': 'recovered_claim', 'token': NEW, 'samples': [{'token': NEW}]}}
        with patch.object(SDK, 'check_runtime'), patch.object(SDK, '_verify_export', return_value=checked), \
                patch('ariadne_mark.pipeline.inspect_c2pa', return_value={'status': 'not_found'}), \
                patch('ariadne_mark.pipeline.open_image', return_value=Image()), \
                patch('ariadne_mark.pipeline.new_token', return_value=NEW), \
                patch('ariadne_mark.pipeline.sign_file', side_effect=lambda a, b, *x, **k: shutil.copyfile(a, b)):
            sdk = SDK(marker, SigningIdentity(Path('c'), Path('k'), True), registry)
            try:
                sdk.mark(self.path / 'in.png', self.path / 'out.png', self.record)
                return marker.encoded, None
            except Exception as exc:
                return marker.encoded, exc
            finally:
                sdk.close()

    def test_a_registered_asset_is_refused_before_encoding(self):
        self.registry.add(OLD, self.record, '0' * 64, {})
        encoded, error = self.mark(self.registry)
        self.assertIsInstance(error, AriadneError)
        self.assertIn('asset_id', str(error))
        self.assertEqual(encoded, 0)
        self.assertFalse((self.path / 'out.png').exists())
        self.assertEqual(self.registry.get(OLD)['sha256'], '0' * 64)

    def test_a_new_asset_is_exported(self):
        self.assertEqual(self.mark(self.registry), (1, None))

    def test_a_registry_without_the_lookup_still_works(self):
        class Minimal:
            def contains(self, token): return False
            def add(self, *args): pass
        self.assertEqual(self.mark(Minimal()), (1, None))


if __name__ == '__main__':
    unittest.main()
