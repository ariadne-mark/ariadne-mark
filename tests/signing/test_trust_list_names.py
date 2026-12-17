"""Let the C2PA library identify each list from the actual PEM bytes."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ariadne_mark.signing import context


class TrustListNames(unittest.TestCase):
    def test_native_context_receives_separate_unlabelled_anchors(self):
        native = Mock()
        with tempfile.TemporaryDirectory() as temp, \
                patch("ariadne_mark.c2pa_runtime.require_runtime"), \
                patch.dict(sys.modules, {"c2pa": native}):
            issuer = Path(temp) / "issuer.pem"
            tsa = Path(temp) / "tsa.pem"
            issuer.write_text("signing roots\n")
            tsa.write_text("timestamp roots\n")
            for signing, timestamp in [(issuer, tsa), (issuer, None), (None, tsa), (None, None)]:
                with self.subTest(signing=bool(signing), timestamp=bool(timestamp)):
                    context(signing, tsa_trust_anchors=timestamp)
                    config = native.Context.from_dict.call_args.args[0]
                    expected = []
                    if signing:
                        expected.append({"trust_kind": "manifest", "trust_anchors": "signing roots\n"})
                    if timestamp:
                        expected.append({"trust_kind": "tsa", "trust_anchors": "timestamp roots\n"})
                    self.assertEqual(config.get("trust", {}).get("anchors", []), expected)
                    self.assertTrue(config["verify"]["verify_timestamp_trust"])
                    self.assertTrue(config["verify"]["verify_trust"])
