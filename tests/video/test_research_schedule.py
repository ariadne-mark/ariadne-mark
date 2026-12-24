"""Research branch: configurable cadence and the optional 0.5 s search period."""
import unittest
from fractions import Fraction

from ariadne_mark.video.detection import phase_groups
from ariadne_mark.video.policy import ResearchSchedule, WindowSelector

RATES = [24, 25, 30, 60, Fraction(24000, 1001), Fraction(30000, 1001)]


def marked(selector, times):
    return [i for i, t in enumerate(times) if selector.select(t)[0]]


class ResearchScheduleTests(unittest.TestCase):
    def test_fixed_125ms_matches_the_released_presets(self):
        for fps in RATES:
            times = [Fraction(7, 3) + Fraction(i) / fps for i in range(int(12 * fps))]
            for period, profile in [(2, "economy_2s"), (5, "economy_5s")]:
                self.assertEqual(marked(ResearchSchedule(period, window=Fraction(1, 8)).selector(), times),
                                 marked(WindowSelector(profile), times))
        vfr = [Fraction(t) for t in ["9", "9.2", "14.3", "14.4", "25.8"]]
        self.assertEqual(marked(ResearchSchedule(5, window=Fraction(1, 8)).selector(), vfr), marked(WindowSelector("economy_5s"), vfr))

    def test_frame_windows_mark_exactly_n_frames_per_period(self):
        for fps in RATES:
            times = [Fraction(i) / fps for i in range(int(10 * fps))]
            for period in [Fraction(1, 2), 1, 2, 5]:
                for n in [2, 4, 8]:
                    schedule = ResearchSchedule(period, frames=n)
                    selector = schedule.selector()
                    windows = {}
                    for t in times:
                        hit, index = selector.select(t)
                        windows[index] = windows.get(index, 0) + hit
                    self.assertEqual(set(windows.values()), {n}, (fps, period, n))

    def test_random_phases_are_reproducible_and_keep_their_rate(self):
        times = [Fraction(i, 30) for i in range(600)]
        for phase in ["file", "window"]:
            a, b, c = (marked(ResearchSchedule(2, window=Fraction(1, 8), phase=phase, seed=s).selector(), times) for s in ["x", "x", "y"])
            self.assertEqual(a, b)
            self.assertNotEqual(a, c)
            self.assertTrue(27 <= len(a) <= 40, len(a))
        shifted = marked(ResearchSchedule(2, window=Fraction(1, 8), phase="file", seed="x").selector(), times)
        starts = [i for i in shifted if i - 1 not in shifted]
        self.assertTrue(all(59 <= y - x <= 61 for x, y in zip(starts, starts[1:])))

    def test_extra_period_never_displaces_the_released_bank(self):
        for fps in RATES + [120]:
            times = [float(Fraction(i) / fps) for i in range(int(10 * fps))]
            base = list(phase_groups(times))
            wide = list(phase_groups(times, extra_periods=(.5,)))
            self.assertEqual(wide[:len(base)], base)
            self.assertNotIn(None, wide)
            self.assertLessEqual(len(wide), 512)
        wide = list(phase_groups([i / 30 for i in range(90)], extra_periods=(.5,)))
        self.assertTrue(any(g[0] == .5 for g in wide))
