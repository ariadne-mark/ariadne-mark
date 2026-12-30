"""Bounded blind video search with one CNN pass and cached-logit recovery.

No expected ID, signed profile, known schedule or registry is used by search.
The small benchmark is not a calibration of this multiple-hypothesis detector.
"""
import math
import time
from collections import Counter
from fractions import Fraction

from ariadne_mark.errors import UnsupportedMedia

# BCH-5 corrects up to 5 bits. A sum of frames is one of up to 512 hypotheses,
# so its ID confirms only with a smaller correction (A3, 3 bits). A single
# frame keeps the full capacity: it never confirms an ID on its own.
MAX_SUMMED_CORRECTED_BITS = 3


def sum_confirms(corrected_bits):
    """An unknown number of corrected bits never confirms an ID."""
    return type(corrected_bits) is int and 0 <= corrected_bits <= MAX_SUMMED_CORRECTED_BITS


def phase_groups(times, *, max_hypotheses=512, extra_periods=()):
    """Bounded unknown-phase bank, independent of timestamp denominators.

    Up to 64 observed phase representatives per second (15.625 ms bins) for
    periods 1/2/5s: at most 512 candidates. Fractional FPS no longer creates
    thousands of almost identical hypotheses. This is a discrete search bank,
    not exhaustive coverage of continuous phase or a population FPR guarantee.
    Recovery windows are 93.75ms inside the encoder's 125ms windows, leaving
    room for the phase quantization instead of averaging adjacent clean frames.
    """
    if not times:
        return
    relative = [t - times[0] for t in times]
    seen = set()
    yielded = 0
    # Research branch: extra periods are tried last and only inside the same
    # total budget, so the released bank and its completeness do not change.
    for period in (1, 2, 5, *extra_periods):
        bins = {}
        for timestamp in relative:
            phase = timestamp % period
            bucket = min(int(phase * 64), int(period * 64) - 1)
            # Choose an observed phase nearest the bin center, deterministically.
            rank = (abs(phase - (bucket + .5) / 64), phase)
            if bucket not in bins or rank < bins[bucket][0]:
                bins[bucket] = (rank, phase)
        for _, phase in sorted(bins.values(), key=lambda item: item[1]):
            indices = tuple(i for i, t in enumerate(relative) if (t - phase + 1e-6) % period < .09375)
            if len(indices) < 2:
                continue
            if len(indices) > 20:
                indices = tuple(indices[round((len(indices) - 1) * i / 19)] for i in range(20))
            if indices in seen:
                continue
            seen.add(indices)
            if yielded >= max_hypotheses:
                if period not in extra_periods:
                    yield None
                return
            yielded += 1
            yield period, phase, indices


def coverage_limit(info, *, max_frames, max_seconds, examined_until):
    """How much of this video the search budget can cover, for the report.

    Descriptive only: it never enters the verdict. ``max_seconds`` is wall
    time, so the seconds of video it covers depend on the host. Unknown rate
    or duration stays None instead of being guessed.
    """
    streams = info.get("source", {}).get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    try:
        rate = Fraction(video.get("avg_frame_rate") or 0)
    except (ValueError, ZeroDivisionError):
        rate = 0
    duration = info.get("duration")
    covers = float(max_frames / rate) if rate > 0 else None
    return {"video_duration_s": round(duration, 3) if duration else None,
            "examined_until_s": round(examined_until, 3),
            "max_frames_cover_s": round(covers, 3) if covers else None,
            "max_seconds": max_seconds,
            "video_fits_max_frames": covers >= duration if covers and duration else None}


class Borders:
    """Black bars that stay black in every frame read by the first pass."""
    LEVEL = 24          # of 255, after 4x averaging: compressed black, not dark content
    MIN_FRAMES = 3
    MIN_SHARE = .02     # a bar thinner than 2 % of the side is not worth another pass

    def __init__(self):
        self.frames, self.size, self.rows, self.columns = 0, None, None, None

    def add(self, image):
        import numpy as np
        luma = np.asarray(image.convert("L").reduce(4))
        rows, columns = luma.max(axis=1), luma.max(axis=0)
        if self.size not in (None, image.size):
            self.frames, self.rows = 0, None    # a changing frame size has no stable bars
        self.size, self.frames = image.size, self.frames + 1
        self.rows = rows if self.rows is None else np.maximum(self.rows, rows)
        self.columns = columns if self.rows is rows else np.maximum(self.columns, columns)

    def box(self):
        """Content box in pixels, or None when there are no stable bars."""
        if self.frames < self.MIN_FRAMES:
            return None
        width, height = self.size
        edges = []
        for lit, side in ((self.columns > self.LEVEL, width), (self.rows > self.LEVEL, height)):
            where = lit.nonzero()[0]
            if not len(where):
                return None
            edges.append((min(int(where[0]) * 4, side), min((int(where[-1]) + 1) * 4, side)))
        (x0, x1), (y0, y1) = edges
        if max((width - x1 + x0) / width, (height - y1 + y0) / height) < self.MIN_SHARE:
            return None
        return x0, y0, x1, y1


def extra_regions(size, bars=None):
    """Fixed second-chance regions; no hint about the file is used.

    Black-bar content; the central 16:9 band of a vertical frame; the central
    9:16 column of anything wider. Regions below the decoder minimum of 256
    pixels and near-duplicates are left out.
    """
    width, height = size
    found = [("content_without_bars", bars)] if bars else []
    if width < height:
        band = round(width * 9 / 16)
        found.append(("center_16x9", (0, (height - band) // 2, width, (height - band) // 2 + band)))
    column = round(height * 9 / 16)
    if column < width * .98:
        found.append(("center_9x16", ((width - column) // 2, 0, (width - column) // 2 + column, height)))
    result = []
    for name, box in found:
        if min(box[2] - box[0], box[3] - box[1]) < 256:
            continue
        if any(all(abs(a - b) <= .02 * max(size) for a, b in zip(box, other)) for _, other in result):
            continue
        result.append((name, box))
    return result


def _scan_regions(frames, marker, regions, *, max_passes, deadline):
    """Second pass over the same file. Logits of different regions never mix.

    An ID counts only after two equal reads of one region on different frames.
    """
    reads = {name: [] for name, _ in regions}
    passes, reason = 0, None
    for row, image in frames:
        for name, box in regions:
            if passes >= max_passes or time.monotonic() >= deadline:
                reason = "frame_or_time_budget"
                break
            token, values = marker.decode_logits(image.crop(box))
            if len(values) != 100 or not all(math.isfinite(x) for x in values):
                raise ValueError("Invalid decoder logits")
            passes += 1
            if token:
                reads[name].append({**row, "token": token, "region": name, **_corrected(marker, token)})
                if sum(r["token"] == token for r in reads[name]) >= 2:
                    reason = "two_concordant_ids_in_region"
                    break
        if reason:
            break
    confirmed = [r for name in reads for r in reads[name] if sum(q["token"] == r["token"] for q in reads[name]) >= 2]
    seen = sorted({r["token"] for rows in reads.values() for r in rows})
    if confirmed and len(seen) > 1:
        confirmed = [r for rows in reads.values() for r in rows]  # a conflict keeps every read as evidence
    return confirmed, seen, {"regions": [{"name": name, "box": list(box), "reads_with_id": len(reads[name])} for name, box in regions],
                             "passes": passes, "complete": reason is None, "reason": reason, "observed_ids": seen}


def _corrected(marker, token):
    """How many code bits the last accepted read needed; decides only whether a sum confirms."""
    bits = getattr(marker, "last_corrected_bits", None) if token else None
    return {} if bits is None else {"corrected_bits": bits}


def scan_video(path, marker, *, max_frames=2000, max_seconds=120, max_hypotheses=512, extra_periods=(), regions=True):
    import av
    from ariadne_mark.video import probe, validate_decoder_streams, reading_image, frame_identity
    from ariadne_mark.video.color import frame_image
    if type(max_frames) is not int or not 1 <= max_frames <= 18000:
        raise ValueError("max_frames must be1–18000")
    if not isinstance(max_seconds, (int, float)) or not math.isfinite(max_seconds) or not 0 < max_seconds <= 3600:
        raise ValueError("max_seconds must be finite and between0 and3600")
    if type(max_hypotheses) is not int or not 1 <= max_hypotheses <= 512:
        raise ValueError("max_hypotheses must be1–512")
    info = probe(path, reading=True)
    start = time.monotonic()
    observations, logits, timestamps = [], [], []
    counts = Counter()
    complete = False
    reason = None
    direct = None
    borders, sizes = Borders(), set()
    with av.open(str(path), format="mp4", options={"protocol_whitelist": "file", "codec_whitelist": "h264,hevc,aac", "enable_drefs": "0"}) as container:
        validate_decoder_streams(container, reading=True)
        last = None
        for frame in container.decode(video=0):
            if len(observations) >= max_frames or time.monotonic() - start >= max_seconds:
                reason = "frame_or_time_budget"
                break
            if frame.pts is None or frame.time_base is None:
                raise UnsupportedMedia("Blind video search requires timestamps")
            timestamp = float(frame.pts * frame.time_base)
            if not math.isfinite(timestamp) or last is not None and timestamp <= last:
                raise UnsupportedMedia("Non-monotonic blind-search timestamps")
            last = timestamp
            image = reading_image(frame_image(frame), info)
            token, values = marker.decode_logits(image)
            if regions and hasattr(image, "crop"):
                borders.add(image)
                sizes.add(image.size)
            if len(values) != 100 or not all(math.isfinite(x) for x in values):
                raise ValueError("Invalid decoder logits")
            row = {"time": timestamp, "token": token, **_corrected(marker, token)}
            identity = frame_identity(frame)
            if identity:
                row["frame"] = identity
            observations.append(row)
            timestamps.append(timestamp)
            logits.append(values)
            if token:
                counts[token] += 1
                if len(counts) > 1:
                    reason = "conflicting_individual_ids"
                    break
                if counts[token] >= 2:
                    direct = token
                    reason = "two_concordant_ids"
                    break
        else:
            complete = True
    if not observations:
        raise UnsupportedMedia("No decodable video frames within the search budget")
    aggregates, attempts = [], []
    candidates = set(counts)
    aggregate_candidates, weak = set(), set()
    hypotheses_complete = True
    if not direct and len(candidates) <= 1:
        for group in phase_groups(timestamps, max_hypotheses=max_hypotheses, extra_periods=extra_periods):
            if group is None or time.monotonic() - start >= max_seconds:
                hypotheses_complete = False
                reason = reason or "aggregate_budget"
                break
            period, phase, indices = group
            token = marker.aggregate_logits([logits[i] for i in indices])
            corrected = _corrected(marker, token)
            attempts.append({"period_s": period, "phase_s": phase, "samples": len(indices), "token": token, **corrected})
            if token and sum_confirms(corrected.get("corrected_bits")):
                aggregate_candidates.add(token)
                candidates.add(token)
            elif token:
                weak.add(token)
        aggregates = [{"token": t} for t in sorted(aggregate_candidates)]
        weak -= aggregate_candidates
        if weak and not candidates:
            # Only over-corrected sums: shown as unconfirmed. Next to any other
            # ID they stay in ``search`` and never make a conflict.
            candidates = set(weak)
            aggregates = [{"token": t, "confirms": False} for t in sorted(weak)]
    # A single individual observation is retained, not promoted to confirmation.
    # An exhausted search is only a bounded negative for this one scheme.
    # Several IDs are several observed claims, not invalid evidence; no ID is
    # preferred. search.reason keeps its historical value.
    if len(candidates) > 1:
        status, token = "multiple_ids", None
        reason = "conflicting_ids"
    elif direct or aggregate_candidates and hypotheses_complete:
        status, token = "recovered_claim", next(iter(candidates))
    elif not complete or not hypotheses_complete:
        status, token = "not_checked", None
        reason = reason or "incomplete_search"
    elif candidates:
        status, token = "single_observation", None
    else:
        status, token = "not_found", None
    # The full frame stays the first hypothesis. Only its complete negative
    # opens the fixed extra regions, inside the same frame and time limits.
    extra = None
    boxes = extra_regions(next(iter(sizes)), borders.box()) if status == "not_found" and len(sizes) == 1 else []
    if boxes:
        def frames():
            with av.open(str(path), format="mp4", options={"protocol_whitelist": "file", "codec_whitelist": "h264,hevc,aac", "enable_drefs": "0"}) as again:
                validate_decoder_streams(again, reading=True)
                for row, frame in zip(observations[:], again.decode(video=0)):
                    yield {k: row[k] for k in ("time", "frame") if k in row}, reading_image(frame_image(frame), info)
        confirmed, seen, extra = _scan_regions(frames(), marker, boxes, max_passes=max_frames - len(observations), deadline=start + max_seconds)
        if confirmed:
            observations.extend(confirmed)
            candidates = set(seen)
            if len(seen) > 1:
                status, reason = "multiple_ids", "conflicting_ids"
            else:
                status, token, reason = "recovered_claim", seen[0], extra["reason"]
    return {"status": status, "token": token, "samples": observations, "aggregates": aggregates,
            **({"reason": "multiple_ids_observed"} if status == "multiple_ids" else {}),
            "search": {"reason": reason, "frames_decoded": len(timestamps),
                       "file_exhausted": complete, "hypotheses_complete": hypotheses_complete,
                       "max_frames": max_frames, "max_seconds": max_seconds,
                       "coverage_limit": coverage_limit(info, max_frames=max_frames, max_seconds=max_seconds,
                                                        examined_until=timestamps[-1] - timestamps[0]),
                       "normalization": info.get("normalization", []),
                       "max_hypotheses": max_hypotheses, "aggregate_attempts": attempts,
                       "phase_bank": "observed_bins_v2", "phase_resolution_s": 1 / 64, "aggregate_window_s": .09375,
                       "observed_ids": sorted(candidates), "expected_id_supplied": False,
                       "max_summed_corrected_bits": MAX_SUMMED_CORRECTED_BITS, "unconfirmed_summed_ids": sorted(weak),
                       "signed_profile_or_registry_used": False, "cnn_passes": 1 + len(boxes), **({"extra_regions": extra} if extra else {}),
                       "whole_video_coverage": "not_established",
                       "selection": "sequential_from_start",
                       "time_range_s": [timestamps[0], timestamps[-1]],
                       "detector_calibration": "exploratory_not_population_calibrated"}}
