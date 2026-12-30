"""CPU video presets. Cadence is an engineering setting, not a legal threshold."""
import hashlib
from fractions import Fraction

DEFAULT_PROFILE = "economy_2s_8f"
PROFILES = ("economy_5s", "economy_2s", "economy_2s_8f", "social_2s", "resilient")
# Sparse presets: the export gate reads every scheduled window.
ECONOMY_PROFILES = ("economy_5s", "economy_2s", "economy_2s_8f", "social_2s")
LEGACY_PROFILES = ("fast",)
WINDOW = Fraction(1, 8)
# Frames per window where a preset counts frames instead of the 125 ms duration.
WINDOW_FRAMES = {"economy_2s_8f": 8, "social_2s": 8}
# Of those, how many come first with the mark on the whole frame; the rest
# carry one complete mark in each of three 9:16 columns.
WHOLE_FRAMES = {"social_2s": 4}
COLUMN_NAMES = ("column_left", "column_center", "column_right")


def validate_profile(profile):
    if not isinstance(profile, str) or profile not in PROFILES + LEGACY_PROFILES:
        raise ValueError("video_profile must be economy_5s, economy_2s, economy_2s_8f, social_2s or resilient (fast is legacy)")
    return profile


def period_for(profile):
    validate_profile(profile)
    return {"economy_5s": 5, "economy_2s": 2, "economy_2s_8f": 2, "social_2s": 2}.get(profile)


def column_boxes(profile, width, height):
    """``(x, y, width, height)`` of the 9:16 columns at the left, centre and right, or None.

    Measured on 16:9 only. The columns must not overlap and each must hold the
    256 px the model needs; otherwise the whole window is marked frame-wide,
    as in economy_2s_8f. ``width`` and ``height`` are those of the upright frame.
    """
    if profile not in WHOLE_FRAMES:
        return None
    column = height * 9 // 16 // 2 * 2
    if column < 256 or 3 * column > width:
        return None
    return tuple((x, 0, column, height) for x in (0, (width - column) // 2 // 2 * 2, (width - column) // 2 * 2))


class WindowSelector:
    """Select 125ms PTS windows, relative to the first presented frame.

    economy_2s_8f and social_2s take the first eight presented frames of each
    period; ``in_columns`` tells which of them social_2s marks in columns.

    Always include the first observed frame in each occupied period: VFR/low
    FPS can otherwise step completely over a nominal 125ms window. No frames
    or timestamps are inserted, and gaps with no frames are not invented.
    """

    def __init__(self, profile):
        self.profile = profile
        self.period = period_for(profile)
        self.frames = WINDOW_FRAMES.get(profile)
        self.origin = None
        self.last_window = None
        self.count = 0

    def select(self, timestamp):
        timestamp = Fraction(timestamp)
        if self.origin is None:
            self.origin = timestamp
        relative = timestamp - self.origin
        if relative < 0:
            raise ValueError("Video timeline precedes its first frame")
        if self.period is None:
            return True, None
        window = int(relative // self.period)
        if window != self.last_window:
            self.count = 0
        self.count += 1
        if self.frames is not None:
            selected = self.count <= self.frames
        else:
            selected = self.count == 1 or relative % self.period < WINDOW
        self.last_window = window
        return selected, window

    def in_columns(self):
        """Whether the frame just selected belongs to the column part of its window."""
        whole = WHOLE_FRAMES.get(self.profile)
        return whole is not None and whole < self.count <= self.frames


class ResearchSchedule:
    """Research branch only: a configurable cadence. Not a public mode.

    ``window`` is a duration in seconds, ``frames`` a frame count; give one.
    ``phase``: "fixed" (released behaviour), "file" (one random shift per file)
    or "window" (every window at its own random place inside its period).
    With period 2, window 1/8 and phase "fixed" the selection is identical to
    economy_2s.
    """

    def __init__(self, period, *, window=None, frames=None, phase="fixed", seed=""):
        if (window is None) == (frames is None) or phase not in ("fixed", "file", "window"):
            raise ValueError("Give window or frames, and phase fixed, file or window")
        self.period = Fraction(period)
        self.window = None if window is None else Fraction(window)
        self.frames = frames
        self.phase = phase
        self.seed = seed
        if self.period <= 0 or (self.window is not None and not 0 < self.window <= self.period) or (frames is not None and frames < 1):
            raise ValueError("Invalid research schedule")

    def _draw(self, name):
        value = int.from_bytes(hashlib.sha256(f"{self.seed}|{name}".encode()).digest()[:8], "big")
        return Fraction(value, 2 ** 64)

    def start(self, index):
        """Start of window ``index`` relative to the first frame, in seconds."""
        if self.phase == "file":
            return (index + self._draw("file")) * self.period
        if self.phase == "window":
            # A frame-count window needs about frames/24 s of room at 24 fps.
            room = self.period - (self.window if self.window is not None else Fraction(self.frames, 24))
            return index * self.period + self._draw(index) * max(room, 0)
        return index * self.period

    def selector(self):
        return ResearchSelector(self)


class ResearchSelector:
    def __init__(self, schedule):
        self.schedule = schedule
        self.period = schedule.period
        self.origin = None
        self.current = None
        self.count = 0

    def select(self, timestamp):
        timestamp = Fraction(timestamp)
        if self.origin is None:
            self.origin = timestamp
        relative = timestamp - self.origin
        if relative < 0:
            raise ValueError("Video timeline precedes its first frame")
        index = int(relative // self.period)
        # The latest window that has already started; a shifted file has none at first.
        while index >= 0 and self.schedule.start(index) > relative:
            index -= 1
        if index < 0:
            return False, -1
        if index != self.current:
            self.current, self.count = index, 0
        first = self.count == 0
        self.count += 1
        if self.schedule.frames is not None:
            return self.count <= self.schedule.frames, index
        return first or relative < self.schedule.start(index) + self.schedule.window, index
