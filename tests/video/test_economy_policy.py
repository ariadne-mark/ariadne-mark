import importlib.util
import unittest
from fractions import Fraction

from ariadne_mark.video.policy import ResearchSchedule, WindowSelector
from ariadne_mark.videoq import VideoWatermarker
from ariadne_mark.pipeline import SDK
from ariadne_mark.profiles import template, validate, evaluate


class EconomyPolicyTests(unittest.TestCase):
    def test_nonzero_timebase_and_window_boundaries(self):
        for profile, expected in [('economy_5s', 6), ('economy_2s', 15), ('economy_2s_8f', 40), ('social_2s', 40), ('resilient', 240)]:
            selector = WindowSelector(profile)
            rows = [selector.select(Fraction(700, 3) + Fraction(i, 24)) for i in range(240)]
            self.assertEqual(sum(selected for selected, _ in rows), expected)
            self.assertEqual(rows[3][0], profile in ('resilient', 'economy_2s_8f', 'social_2s'))

    def test_vfr_gap_does_not_skip_an_occupied_period(self):
        selector = WindowSelector('economy_5s')
        rows = [selector.select(Fraction(t)) for t in ['9', '9.2', '14.3', '14.4', '25.8']]
        self.assertEqual(rows, [(True, 0), (False, 0), (True, 1), (False, 1), (True, 3)])

    def test_eight_frame_windows_match_the_measured_schedule(self):
        for fps in [24, 25, 30, 60, Fraction(30000, 1001)]:
            times = [Fraction(5, 3) + Fraction(i) / fps for i in range(int(9 * fps))]
            product, measured = WindowSelector('economy_2s_8f'), ResearchSchedule(2, frames=8).selector()
            self.assertEqual([product.select(t) for t in times], [measured.select(t) for t in times])
        # A gap: the first presented frame of every occupied period is marked, nothing is invented.
        selector = WindowSelector('economy_2s_8f')
        self.assertEqual([selector.select(Fraction(t)) for t in ['9', '10.9', '15.5']], [(True, 0), (True, 0), (True, 3)])

    def test_social_columns_follow_the_measured_layout(self):
        from ariadne_mark.video.policy import column_boxes
        self.assertEqual(column_boxes('social_2s', 1920, 1080), ((0, 0, 606, 1080), (656, 0, 606, 1080), (1314, 0, 606, 1080)))
        self.assertEqual(column_boxes('social_2s', 1280, 720), ((0, 0, 404, 720), (438, 0, 404, 720), (876, 0, 404, 720)))
        # Upright, square and 4:3 pictures, and columns below 256 px, stay frame-wide.
        for size in [(1080, 1920), (1080, 1080), (1440, 1080), (640, 360)]:
            self.assertIsNone(column_boxes('social_2s', *size))
        self.assertIsNone(column_boxes('economy_2s_8f', 1920, 1080))
        for fps in [24, 30, 60]:
            selector, plain, rows = WindowSelector('social_2s'), WindowSelector('economy_2s_8f'), []
            for i in range(4 * fps):
                chosen = selector.select(Fraction(i, fps))
                self.assertEqual(chosen, plain.select(Fraction(i, fps)))
                self.assertFalse(plain.in_columns())
                rows.append(selector.in_columns())
            self.assertEqual([i for i, x in enumerate(rows) if x], [4, 5, 6, 7, *(2 * fps + k for k in (4, 5, 6, 7))])

    @unittest.skipUnless(importlib.util.find_spec('PIL'), 'requires Pillow')
    def test_columns_are_marked_one_by_one_and_leave_the_rest_alone(self):
        from PIL import Image
        from ariadne_mark.errors import AriadneError
        from ariadne_mark.video import mark_columns
        from ariadne_mark.video.policy import column_boxes
        class Marker:
            def encode_frames(self, images, token):
                self.seen = getattr(self, 'seen', []) + [(i.size, i.getextrema()) for i in images]
                return [Image.new('RGB', i.size, (len(self.seen), 0, 0)) for i in images]
        source = Image.new('RGB', (1920, 1080), (9, 9, 9)); marker = Marker()
        out = mark_columns(marker, source, column_boxes('social_2s', 1920, 1080), 'x')
        self.assertEqual(marker.seen, [((606, 1080), ((9, 9),) * 3)] * 3)
        self.assertEqual([out.getpixel((x, 500))[0] for x in (0, 605, 606, 655, 656, 1261, 1262, 1313, 1314, 1919)], [1, 1, 9, 9, 2, 2, 9, 9, 3, 3])
        self.assertEqual(source.getextrema(), ((9, 9),) * 3)
        marker.encode_frames = lambda images, token: []
        with self.assertRaises(AriadneError):
            mark_columns(marker, source, column_boxes('social_2s', 1920, 1080), 'x')

    def test_old_config_never_becomes_the_new_default(self):
        config = template()
        self.assertEqual(config['sdk']['video_profile'], 'economy_2s_8f')
        config['sdk']['video_profile'] = 'economy_5s'
        self.assertEqual(evaluate(validate(config))['sdk_options']['video_profile'], 'economy_5s')
        del config['sdk']['video_profile']
        self.assertIsNone(validate(config)['sdk']['video_profile'])

    def test_lazy_default_and_per_export_worker_selection(self):
        with SDK() as sdk:
            self.assertEqual(sdk.video_marker.profile, 'economy_2s_8f')
            self.assertEqual(sdk.video_marker.profile_id, 'economy-2s-8frames-cpu-v1')
            self.assertIsNone(sdk.video_marker._process)
            two = sdk._select_video_marker('economy_2s')
            self.assertIs(two, sdk._select_video_marker('economy_2s'))
            self.assertEqual(two.profile, 'economy_2s')
            self.assertIsNone(two._process)
            self.assertEqual(sdk._select_video_marker('resilient').profile, 'resilient')
        for bad in ['economy_1s', 'compliant', 5, None]:
            with self.assertRaises(ValueError):
                VideoWatermarker(profile=bad)

    def test_old_config_defaults_without_mutating_input_and_new_config_is_fingerprinted(self):
        config = template()
        del config['sdk']['video_profile']
        default = validate(config)
        self.assertIsNone(default['sdk']['video_profile'])
        self.assertFalse(evaluate(default)['export_supported'])
        self.assertNotIn('video_profile', config['sdk'])
        base_hash = evaluate(default)['configuration_sha256']
        default['sdk']['video_profile'] = 'economy_2s'
        self.assertNotEqual(evaluate(default)['configuration_sha256'], base_hash)
        self.assertEqual(evaluate(default)['sdk_options']['video_profile'], 'economy_2s')
        default['sdk']['video_profile'] = 'economy_1s'
        with self.assertRaises(ValueError):
            validate(default)
