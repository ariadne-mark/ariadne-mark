"""Second-chance regions: geometry, two-frame rule, shared budget, unchanged first pass."""
import sys
import types
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from ariadne_mark.video.detection import Borders, extra_regions, scan_video

try:
    from PIL import Image
except ImportError:
    Image = None

A = '014d123456789abc'
B = '014d000000000001'


def barred(size, box, shade=128):
    image = Image.new('RGB', size, (3, 3, 3))
    image.paste((shade, shade, shade), box)
    return image


def scan(images, decode, **limits):
    """``decode(size, call)`` stands for the network: it sees pixels only."""
    calls = []

    class Frame:
        def __init__(self, i):
            self.pts, self.time_base, self.picture = i, Fraction(1, 24), images[i]

    class Container:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def decode(self, **kwargs): return iter(Frame(i) for i in range(len(images)))

    class Marker:
        def decode_logits(self, image):
            calls.append(image.size)
            return decode(image.size, len(calls) - 1), [1.0] * 100

        def aggregate_logits(self, rows): return None
    with patch.dict('sys.modules', av=types.SimpleNamespace(open=lambda *a, **k: Container())), \
         patch('ariadne_mark.video.probe', return_value={'rotation': 0}), \
         patch('ariadne_mark.video.validate_decoder_streams'), \
         patch('ariadne_mark.video.color.frame_image', side_effect=lambda f: f.picture):
        return scan_video(Path('fixture.mp4'), Marker(), **limits), calls


class GeometryTests(unittest.TestCase):
    def test_regions_by_shape(self):
        self.assertEqual(extra_regions((720, 1280)), [('center_16x9', (0, 437, 720, 842))])
        self.assertEqual(extra_regions((1920, 1080)), [('center_9x16', (656, 0, 1264, 1080))])
        self.assertEqual([name for name, _ in extra_regions((1080, 1350))], ['center_16x9', 'center_9x16'])
        self.assertEqual(extra_regions((320, 568)), [])  # below the decoder minimum

    def test_bars_that_equal_the_central_band_are_read_once(self):
        self.assertEqual([n for n, _ in extra_regions((720, 1280), (0, 436, 720, 844))], ['content_without_bars'])

    @unittest.skipUnless(Image, 'requires Pillow')
    def test_only_bars_stable_in_every_frame_count(self):
        borders = Borders()
        for _ in range(3):
            borders.add(barred((720, 1280), (0, 440, 720, 840)))
        self.assertEqual(borders.box(), (0, 440, 720, 840))
        borders.add(barred((720, 1280), (0, 0, 720, 1280)))
        self.assertIsNone(borders.box())
        dark = Borders()
        for _ in range(5):
            dark.add(Image.new('RGB', (720, 1280)))
        self.assertIsNone(dark.box())
        self.assertIsNone(Borders().box())

    @unittest.skipUnless(Image, 'requires Pillow')
    def test_bars_are_found_without_numpy(self):
        # `ariadne setup video` installs Pillow but no NumPy.
        borders = Borders()
        with patch.dict(sys.modules, {'numpy': None}):
            for _ in range(3):
                borders.add(barred((1280, 720), (160, 0, 1120, 720)))
            self.assertEqual(borders.box(), (160, 0, 1120, 720))


@unittest.skipUnless(Image, 'requires Pillow')
class ScanTests(unittest.TestCase):
    PLAIN = [Image.new('RGB', (720, 1280), (128, 128, 128))] * 6 if Image else []

    def test_a_readable_full_frame_never_opens_a_region(self):
        result, calls = scan(self.PLAIN, lambda size, n: A)
        self.assertEqual((result['status'], len(calls)), ('recovered_claim', 2))
        self.assertNotIn('extra_regions', result['search'])

    def test_two_reads_of_one_region_confirm(self):
        result, calls = scan(self.PLAIN, lambda size, n: A if size == (720, 405) else None)
        self.assertEqual((result['status'], result['token'], result['search']['reason']), ('recovered_claim', A, 'two_concordant_ids_in_region'))
        self.assertEqual([r['region'] for r in result['samples'] if r['token']], ['center_16x9'] * 2)
        self.assertEqual((result['search']['frames_decoded'], len(calls)), (6, 8))

    def test_one_read_of_a_region_is_not_an_id(self):
        result, _ = scan(self.PLAIN, lambda size, n: A if size == (720, 405) and n == 7 else None)
        self.assertEqual((result['status'], result['token']), ('not_found', None))
        self.assertEqual(result['search']['extra_regions']['observed_ids'], [A])
        self.assertFalse([r for r in result['samples'] if r['token']])

    def test_conflicting_region_reads_choose_nothing(self):
        result, _ = scan(self.PLAIN, lambda size, n: {6: B, 7: A, 8: A}.get(n))
        self.assertEqual((result['status'], result['token'], result['search']['observed_ids']), ('multiple_ids', None, sorted([A, B])))
        self.assertEqual({r['token'] for r in result['samples'] if r['token']}, {A, B})

    def test_frame_budget_is_shared_and_the_shortfall_is_stated(self):
        result, calls = scan(self.PLAIN, lambda size, n: None, max_frames=8)
        self.assertEqual((result['status'], len(calls)), ('not_found', 8))
        self.assertEqual((result['search']['extra_regions']['complete'], result['search']['extra_regions']['reason']), (False, 'frame_or_time_budget'))

    def test_regions_can_be_switched_off(self):
        result, calls = scan(self.PLAIN, lambda size, n: None, regions=False)
        self.assertEqual(len(calls), 6)
        self.assertNotIn('extra_regions', result['search'])

    def test_report_names_the_region(self):
        from ariadne_mark.verification.media import summarize_watermarks
        result, _ = scan(self.PLAIN, lambda size, n: A if size == (720, 405) else None)
        summary = summarize_watermarks([{**r, 'algorithm': 'q'} for r in result['samples']], [], video=True)
        self.assertEqual((summary['status'], summary['ids'][0]['regions']), ('recovered_claim', ['center_16x9']))


if __name__ == '__main__':
    unittest.main()
