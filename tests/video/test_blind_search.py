"""Search boundaries and verdicts independent of a real neural decoder."""
import types
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from ariadne_mark.video.detection import scan_video

A = '014d123456789abc'  # a summed ID is given as an ID (0 corrected bits) or as (ID, bits)
B = '014d000000000001'


class BlindSearchTests(unittest.TestCase):
    def run_scan(self, tokens, aggregates=(), info=None, **limits):
        calls = []
        aggregates = iter(aggregates)
        class Frame:
            def __init__(self, i):
                self.pts, self.time_base = i, Fraction(1, 24)
            def to_image(self): return object()
        class Container:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def decode(self, **kwargs): return iter(Frame(i) for i in range(len(tokens)))
        class Marker:
            def decode_logits(self, image):
                index = len(calls)
                calls.append(index)
                return tokens[index], [float(index + 1)] * 100
            def aggregate_logits(self, rows):
                self_test.assertTrue(all(len(r) == 100 for r in rows))
                value = next(aggregates, None)
                token, self.last_corrected_bits = value if isinstance(value, tuple) else (value, 0)
                return token
        self_test = self
        with patch.dict('sys.modules', av=types.SimpleNamespace(open=lambda *a, **k: Container())), \
             patch('ariadne_mark.video.probe', return_value={'rotation': 0, **(info or {})}), \
             patch('ariadne_mark.video.validate_decoder_streams'), \
             patch('ariadne_mark.video.color.frame_image', side_effect=lambda f: f.to_image()):
            result = scan_video(Path('fixture.mp4'), Marker(), **limits)
        return result, calls

    def test_full_negative_and_single_observation_are_distinct(self):
        result, calls = self.run_scan([None] * 10)
        self.assertEqual(result['status'], 'not_found')
        self.assertTrue(result['search']['file_exhausted'])
        self.assertEqual(len(calls), 10)
        result, _ = self.run_scan([A] + [None] * 9)
        self.assertEqual(result['status'], 'single_observation')
        self.assertIsNone(result['token'])

    def test_cached_aggregation_does_not_run_a_second_cnn_pass(self):
        result, calls = self.run_scan([None] * 10, [A])
        self.assertEqual(result['status'], 'recovered_claim')
        self.assertEqual(result['token'], A)
        self.assertEqual(len(calls), 10)
        self.assertEqual(result['search']['cnn_passes'], 1)
        self.assertFalse(result['search']['expected_id_supplied'])

    def test_conflicting_aggregate_never_chooses_a_preferred_id(self):
        # B06: several IDs are several observed claims (multiple_ids), not
        # invalid evidence. The protection kept from the former 'invalid'
        # verdict: no ID is preferred and both remain visible.
        result, _ = self.run_scan([None] * 10, [A, B])
        self.assertEqual(result['status'], 'multiple_ids')
        self.assertIsNone(result['token'])
        self.assertEqual(result['search']['observed_ids'], sorted([A, B]))
        result, calls = self.run_scan([A, B] + [None] * 8)
        self.assertEqual(result['status'], 'multiple_ids')
        self.assertIsNone(result['token'])
        self.assertEqual([row['token'] for row in result['samples']], [A, B])
        self.assertEqual(len(calls), 2)  # unchanged stopping rule
        self.assertFalse(result['search']['file_exhausted'])

    def test_scan_rows_carry_integer_pts_identity(self):
        result, _ = self.run_scan([None, A, A])
        self.assertEqual(result['samples'][1]['frame'], {'stream': 0, 'pts': 1, 'time_base': '1/24'})
        self.assertEqual(result['search']['selection'], 'sequential_from_start')
        self.assertEqual(result['search']['time_range_s'], [0.0, 2 / 24])

    def test_corrected_bits_of_a_single_frame_are_reported_and_never_decide(self):
        plain, _ = self.run_scan([None, A] + [None] * 8)
        with patch('ariadne_mark.video.detection._corrected', side_effect=lambda marker, token: {'corrected_bits': 4} if token else {}):
            result, _ = self.run_scan([None, A] + [None] * 8)
            pair, _ = self.run_scan([A, A] + [None] * 8)
        self.assertEqual([row.get('corrected_bits') for row in result['samples'][:3]], [None, 4, None])
        self.assertEqual((pair['status'], pair['token']), ('recovered_claim', A))  # two frames agree, whatever the count
        self.assertEqual((result['status'], result['token']), (plain['status'], plain['token']))
        self.assertNotIn('corrected_bits', plain['samples'][1])  # a decoder without the count reports nothing

    def test_a_sum_confirms_with_at_most_three_corrected_bits(self):
        for bits in range(6):
            with self.subTest(bits=bits):
                result, _ = self.run_scan([None] * 10, [(A, bits)])
                strong = bits <= 3
                self.assertEqual((result['status'], result['token']), ('recovered_claim', A) if strong else ('single_observation', None))
                self.assertEqual(result['aggregates'], [{'token': A}] if strong else [{'token': A, 'confirms': False}])
                self.assertEqual(result['search']['unconfirmed_summed_ids'], [] if strong else [A])
                self.assertEqual(result['search']['aggregate_attempts'][0]['corrected_bits'], bits)
                self.assertEqual(result['search']['observed_ids'], [A])

    def test_an_unknown_number_of_corrected_bits_never_confirms(self):
        from ariadne_mark.video.detection import sum_confirms
        for bits in (None, True, 2.0, '1', -1):
            self.assertFalse(sum_confirms(bits))
            result, _ = self.run_scan([None] * 10, [(A, bits)])
            self.assertEqual((result['status'], result['token']), ('single_observation', None))

    def test_an_over_corrected_sum_never_conflicts_with_another_id(self):
        result, _ = self.run_scan([None] * 10, [(B, 5), (A, 3)])
        self.assertEqual((result['status'], result['token']), ('recovered_claim', A))
        self.assertEqual(result['aggregates'], [{'token': A}])
        self.assertEqual(result['search']['unconfirmed_summed_ids'], [B])
        for summed in (A, B):  # neither confirms the single frame nor contradicts it
            result, _ = self.run_scan([A] + [None] * 9, [(summed, 4)])
            self.assertEqual((result['status'], result['token'], result['aggregates']), ('single_observation', None, []))
            self.assertEqual(result['search']['observed_ids'], [A])
            self.assertEqual(result['search']['unconfirmed_summed_ids'], [summed])

    def test_several_over_corrected_sums_are_all_shown(self):
        result, _ = self.run_scan([None] * 10, [(A, 4), (B, 5)])
        self.assertEqual((result['status'], result['token']), ('multiple_ids', None))
        self.assertEqual(result['aggregates'], [{'token': t, 'confirms': False} for t in sorted([A, B])])

    def test_the_same_id_with_a_small_correction_elsewhere_is_confirmed(self):
        result, _ = self.run_scan([None] * 10, [(A, 5), (A, 2)])
        self.assertEqual((result['status'], result['token']), ('recovered_claim', A))
        self.assertEqual(result['search']['unconfirmed_summed_ids'], [])

    def test_an_over_corrected_sum_does_not_complete_a_partial_search(self):
        result, _ = self.run_scan([None] * 20, [(A, 5)], max_hypotheses=1)
        self.assertEqual((result['status'], result['token']), ('not_checked', None))

    def test_corrected_bits_come_from_the_read_that_gave_the_id(self):
        from ariadne_mark.video.detection import _corrected
        marker = types.SimpleNamespace(last_corrected_bits=0)
        self.assertEqual(_corrected(marker, A), {'corrected_bits': 0})
        self.assertEqual(_corrected(marker, None), {})
        self.assertEqual(_corrected(object(), A), {})

    def test_budgets_cannot_turn_a_partial_search_into_absence(self):
        result, calls = self.run_scan([None] * 20, max_frames=5)
        self.assertEqual(len(calls), 5)
        self.assertEqual(result['status'], 'not_checked')
        self.assertFalse(result['search']['file_exhausted'])
        result, _ = self.run_scan([None] * 20, [A], max_hypotheses=1)
        self.assertEqual(result['status'], 'not_checked')
        self.assertFalse(result['search']['hypotheses_complete'])

    def test_report_states_how_much_of_the_video_the_budget_covers(self):
        info = {'duration': 100 / 24, 'source': {'streams': [{'codec_type': 'audio'}, {'codec_type': 'video', 'avg_frame_rate': '24/1'}]}}
        result, _ = self.run_scan([None] * 100, max_frames=48, info=info)
        self.assertEqual(result['status'], 'not_checked')
        self.assertEqual(result['search']['coverage_limit'], {
            'video_duration_s': 4.167, 'examined_until_s': 1.958, 'max_frames_cover_s': 2.0,
            'max_seconds': 120, 'video_fits_max_frames': False})
        result, _ = self.run_scan([None] * 100, info=info)
        self.assertEqual(result['status'], 'not_found')  # verdict rule unchanged
        self.assertTrue(result['search']['coverage_limit']['video_fits_max_frames'])

    def test_unknown_rate_or_duration_is_reported_as_unknown(self):
        for rate in ('0/0', 'N/A', None):
            info = {'source': {'streams': [{'codec_type': 'video', 'avg_frame_rate': rate}]}}
            limit = self.run_scan([None] * 5, info=info)[0]['search']['coverage_limit']
            self.assertIsNone(limit['max_frames_cover_s'])
            self.assertIsNone(limit['video_fits_max_frames'])
            self.assertIsNone(limit['video_duration_s'])

    def test_public_report_and_page_show_the_limit(self):
        from ariadne_mark.public_verifier import public_report
        limit = {'video_duration_s': 75.0, 'examined_until_s': 36.2}
        report = public_report({'watermark': {'status': 'not_checked', 'attempts': [
            {'search': {'reason': 'frame_or_time_budget', 'coverage_limit': limit}}]}})
        self.assertEqual(report['watermark']['search']['coverage_limit'], limit)

    def test_direct_early_stop_does_not_claim_complete_video_coverage(self):
        result, calls = self.run_scan([A, A] + [None] * 18)
        self.assertEqual(result['status'], 'recovered_claim')
        self.assertEqual(len(calls), 2)
        self.assertFalse(result['search']['file_exhausted'])
        self.assertEqual(result['search']['whole_video_coverage'], 'not_established')
