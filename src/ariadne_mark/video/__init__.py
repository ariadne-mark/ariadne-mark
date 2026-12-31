"""CPU H.264 export with timestamp-preserving frame processing and audio remux."""

from contextlib import nullcontext
from fractions import Fraction
import json
from pathlib import Path
import subprocess

from ariadne_mark.errors import AriadneError, UnsupportedMedia


# Reading a file back accepts what a platform may have added or enlarged.
# The exporter's input rules do not change.
MAX_SIDE, MAX_READING_SIDE = 1920, 4096


def probe(path: Path, *, reading=False) -> dict:
    try:
        process = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                                  "-f", "mov", "-codec_whitelist", "h264,hevc,aac", "-show_streams", "-show_format", "-of", "json", str(path)],
                                 capture_output=True, text=True, timeout=30, check=True)
        data = json.loads(process.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise UnsupportedMedia("Cannot inspect video; FFmpeg/ffprobe and a readable MP4 are required") from exc
    videos = [s for s in data.get("streams", []) if s["codec_type"] == "video"]
    audios = [s for s in data.get("streams", []) if s["codec_type"] == "audio"]
    others = len(data.get("streams", [])) - len(videos) - len(audios)
    if len(videos) != 1 or len(audios) > 1 or others and not reading:
        raise UnsupportedMedia("Support is limited to one video stream and at most one audio stream")
    video = videos[0]
    if video.get("codec_name") not in {"h264", "hevc"}:
        raise UnsupportedMedia("MP4 input video codec must be H.264 or HEVC")
    duration = float(data.get("format", {}).get("duration", 0))
    width, height = video.get("width", 0), video.get("height", 0)
    if not 0 < duration <= 300 or min(width, height) < 256 or max(width, height) > (MAX_READING_SIDE if reading else MAX_SIDE):
        raise UnsupportedMedia(f"Video must be at most 5 minutes and 256–{MAX_READING_SIDE if reading else MAX_SIDE} pixels per dimension")
    if width % 2 or height % 2:
        raise UnsupportedMedia("H.264 export requires even frame dimensions")
    if video.get("sample_aspect_ratio", "1:1") not in {"1:1", "0:1", "N/A"}:
        raise UnsupportedMedia("Anamorphic pixels require explicit square-pixel conversion")
    if video.get("field_order", "progressive") not in {"progressive", "unknown"}:
        raise UnsupportedMedia("Interlaced video requires explicit deinterlacing")
    # Inspect the actual format descriptor: substring checks miss 12/16-bit SDR.
    import av
    try:
        bits = {component.bits for component in av.VideoFormat(video.get('pix_fmt', '')).components}
    except (ValueError, TypeError) as exc:
        raise UnsupportedMedia('Unknown video pixel format') from exc
    if video.get("color_transfer") in {"smpte2084", "arib-std-b67"} or bits != {8}:
        raise UnsupportedMedia("HDR / high-bit-depth video is not supported; explicit SDR conversion is required")
    if audios and audios[0].get("codec_name") != "aac":
        raise UnsupportedMedia("Only AAC audio can be preserved in this MP4 exporter")
    rotation = int(next((s.get("rotation", 0) for s in video.get("side_data_list", []) if "rotation" in s), video.get("tags", {}).get("rotate", 0)))
    if rotation % 90:
        raise UnsupportedMedia("Only multiples of 90-degree rotation are supported")
    return {"width": width, "height": height, "duration": duration, "rotation": rotation,
            "audio": bool(audios), "source": data,
            "normalization": ["frames_reduced_to_1920"] * (max(width, height) > MAX_SIDE)
                             + ["other_streams_ignored"] * bool(others)}


def reading_image(image, info):
    """The picture a detector sees: upright and within the exporter's size."""
    image = _orient(image, info["rotation"])
    if "frames_reduced_to_1920" in info.get("normalization", ()):
        from PIL import Image
        scale = MAX_SIDE / max(image.size)
        image = image.resize([max(1, round(side * scale)) for side in image.size], Image.Resampling.BICUBIC, reducing_gap=2)
    return image


def validate_decoder_streams(container, *, reading=False):
    """Check the actual PyAV decoder contexts before the first frame decode.

    The ffprobe preflight is separate; format/codec options alone are not
    relied on to constrain PyAV's bundled FFmpeg.
    """
    videos = list(container.streams.video)
    audios = list(container.streams.audio)
    if len(videos) != 1 or len(audios) > 1 or not reading and len(container.streams) != len(videos) + len(audios):
        raise UnsupportedMedia('Unexpected streams in PyAV decoder')
    if videos[0].codec_context.name not in {'h264', 'hevc'}:
        raise UnsupportedMedia('PyAV video decoder must be H.264 or HEVC')
    pixel_format = videos[0].codec_context.format
    if pixel_format is not None and {c.bits for c in pixel_format.components} != {8}:
        raise UnsupportedMedia('PyAV video decoder requires 8-bit SDR input')
    if audios and audios[0].codec_context.name != 'aac':
        raise UnsupportedMedia('PyAV audio decoder must be AAC')


def _orient(image, rotation: int):
    # ffprobe reports display-matrix counter-clockwise rotation.
    return image.rotate(rotation, expand=True) if rotation % 360 else image


def mark_columns(marker, image, boxes, token):
    """One complete mark inside each box; the picture between the boxes stays as it is."""
    result = image.convert("RGB")
    pieces = [result.crop((x, y, x + w, y + h)) for x, y, w, h in boxes]
    for (x, y, _, _), piece in zip(boxes, pieces):
        marked = marker.encode_frames([piece], token)
        if len(marked) != 1 or marked[0].size != piece.size:
            raise AriadneError("Watermarker returned an incomplete column")
        result.paste(marked[0], (x, y))
    return result


def encode_video(source: Path, destination: Path, marker, token: str, *, visible=False, altered=False) -> dict:
    import av
    from ariadne_mark.disclosure import apply_label
    from ariadne_mark.video.color import ColorPolicy, ColorConverter

    info = probe(source)
    silent = destination.with_name("frames.mp4")
    frames = 0
    marked_frames = 0
    windows = {}
    from ariadne_mark.video.policy import WHOLE_FRAMES, WINDOW_FRAMES, WindowSelector, column_boxes, period_for
    profile = getattr(marker, "profile", "resilient")
    research = getattr(marker, "research_schedule", None)
    selector = research.selector() if research is not None else WindowSelector(profile)
    upright = (info["height"], info["width"]) if info["rotation"] % 180 else (info["width"], info["height"])
    boxes = None if research is not None else column_boxes(profile, *upright)
    column_windows = {}
    last_pts = None
    decoded_end = Fraction(0)
    with (marker.encoding_session(token) if hasattr(marker, "encoding_session") else nullcontext()) as watermark_session, av.open(str(source), format="mp4", options={"protocol_whitelist": "file", "codec_whitelist": "h264,hevc,aac", "enable_drefs": "0"}) as incoming, av.open(str(silent), "w") as outgoing:
        validate_decoder_streams(incoming)
        stream = incoming.streams.video[0]
        # PyAV decodes one frame at a time by default; frame threads give the
        # same frames in the same order and use the idle core during marking.
        stream.thread_type = "AUTO"
        rate = stream.average_rate or Fraction(24, 1)
        encoded = outgoing.add_stream("libx264", rate=rate)
        encoded.width, encoded.height = (info["height"], info["width"]) if info["rotation"] % 180 else (info["width"], info["height"])
        encoded.pix_fmt = "yuv420p"
        encoded.time_base = stream.time_base
        encoded.codec_context.time_base = stream.time_base
        encoded.codec_context.thread_count = 2
        encoded.options = {"crf": "18", "preset": "fast", "bf": "0"}
        converter = None
        pending = []
        durations = {}
        def mux(packet):
            if packet.pts is not None and packet.time_base is not None:
                duration = durations.pop(packet.pts * packet.time_base, None)
                if duration:
                    packet.duration = round(duration / packet.time_base)
            outgoing.mux(packet)
        def flush():
            images = [row[0] for row in pending]
            if pending[0][3]:  # a column frame is always alone, see below
                marked = [mark_columns(marker, images[0], boxes, token)]
            elif hasattr(marker, "encode_frames"):
                marked = marker.encode_frames(images, token)
            else:
                marked = [marker.encode(image, token, strength=1.5) for image in images]
            if len(marked) != len(pending):
                raise AriadneError("Watermarker returned an incomplete frame batch")
            for image, (_, pts, time_base, _) in zip(marked, pending):
                output = converter.frame(image)
                output.pts, output.time_base = pts, time_base
                for packet in encoded.encode(output):
                    mux(packet)
            pending.clear()
        for frame in incoming.decode(stream):
            if frame.pts is None or frame.time_base is None:
                raise UnsupportedMedia("Video frames require timestamps")
            if last_pts is not None and frame.pts <= last_pts:
                raise UnsupportedMedia("Non-monotonic video timestamps")
            last_pts = frame.pts
            if frames >= 18000:
                raise UnsupportedMedia("Video exceeds 18000-frame limit")
            if converter is None:
                policy = ColorPolicy.from_frame(frame)
                converter = ColorConverter(policy)
                encoded.codec_context.colorspace, encoded.codec_context.color_range = policy.tags
                encoded.codec_context.color_primaries = stream.codec_context.color_primaries
                encoded.codec_context.color_trc = stream.codec_context.color_trc
            converter.policy.check(frame)
            selected, window = selector.select(frame.pts * frame.time_base)
            duration = frame.duration * frame.time_base
            decoded_end = max(decoded_end, frame.pts * frame.time_base + duration)
            durations[frame.pts * frame.time_base] = duration
            if selected:
                image = _orient(converter.image(frame), info["rotation"])
                if visible:
                    image = apply_label(image, altered=altered)
                in_columns = bool(boxes) and selector.in_columns()
                if in_columns:
                    if pending:
                        flush()
                    column_windows[window] = column_windows.get(window, 0) + 1
                pending.append((image, frame.pts, frame.time_base, in_columns))
                if in_columns:
                    flush()
                marked_frames += 1
                if window is not None:
                    windows[window] = windows.get(window, 0) + 1
            else:
                if pending:
                    flush()
                # Bypass PIL/RGBA/Node for unmarked frames; visible disclosure
                # and display rotation still apply to the complete export.
                if visible or info["rotation"] % 360:
                    image = _orient(converter.image(frame), info["rotation"])
                    if visible:
                        image = apply_label(image, altered=altered)
                    output = converter.frame(image)
                    output.pts, output.time_base = frame.pts, frame.time_base
                else:
                    output = converter.encoder_frame(frame)
                for packet in encoded.encode(output):
                    mux(packet)
            frames += 1
            if len(pending) == getattr(marker, "batch_size", 1):
                flush()
        if pending:
            flush()
        for packet in encoded.encode():
            mux(packet)
    if not frames:
        raise UnsupportedMedia("Video contains no decodable frames")
    # Preserve packet timing and AAC bytes; avoid shortening either stream silently.
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-copyts", "-protocol_whitelist", "file", "-f", "mov", "-i", str(silent)]
    if info["audio"]:
        command += ["-protocol_whitelist", "file", "-f", "mov", "-i", str(source), "-map", "0:v:0", "-map", "1:a:0"]
    else:
        command += ["-map", "0:v:0"]
    command += ["-c", "copy", "-map_metadata", "-1", "-metadata:s:v:0", "rotate=0", "-movflags", "+faststart", str(destination)]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError) as exc:
        raise AriadneError("Video audio/container remux failed") from exc
    final = probe(destination)
    # Some VFR/B-frame MP4 headers under-report the final presentation end.
    # Preserve decoded frames instead of rejecting a correct, longer timeline.
    expected_duration = max(info["duration"], float(decoded_end))
    if abs(final["duration"] - expected_duration) > max(.15, 1 / float(rate)):
        raise AriadneError("Output duration differs from input beyond tolerance")
    if final["audio"] != info["audio"]:
        raise AriadneError("Output audio preservation failed")
    return {"frames_encoded": frames, "duration": final["duration"], "audio": "preserved_aac" if info["audio"] else "none",
            "rotation_normalized": info["rotation"], "width": final["width"], "height": final["height"],
            "watermark_algorithm": getattr(marker, "algorithm", "custom"),
            "batch_size": getattr(marker, "batch_size", 1), "h264_crf": 18,
            "color_pipeline": {"matrix": converter.policy.matrix, "range": converter.policy.range,
                               "declared": {"matrix": converter.policy.tags[0] != 2, "range": converter.policy.tags[1] != 0},
                               "rounding": "accurate_full_chroma", "version": 2,
                               "bypass": "explicit_encoder_format_preserve_code_values"},
            "profile": getattr(marker, "profile", "legacy"),
            "marked_frames": marked_frames,
            "watermark_period_s": period_for(profile) if research is None else float(research.period),
            "watermark_window_ms": (125 if selector.period and not selector.frames else None) if research is None else None,
            **({"watermark_window_frames": WINDOW_FRAMES[profile]} if research is None and profile in WINDOW_FRAMES else {}),
            **({"watermark_columns": {
                "boxes": [list(box) for box in boxes or ()], "whole_frames": WHOLE_FRAMES[profile],
                "windows": [{"index": i, "marked_frames": n} for i, n in column_windows.items()],
                "reason": None if boxes else "no_room_for_three_columns"}}
               if research is None and profile in WHOLE_FRAMES else {}),
            **({} if research is None else {"research_schedule": {"period_s": str(research.period), "window_s": None if research.window is None else str(research.window), "frames": research.frames, "phase": research.phase, "seed": research.seed}}),
            "watermark_windows": [{"index": i, "marked_frames": n} for i, n in windows.items()],
            "watermark_stats": getattr(watermark_session, "stats", {})}


def selected_window_frames(path: Path, profile):
    """Decode scheduled export positions for read-back; no token is supplied.

    This is an export diagnostic for a known preset, not a blind detector.
    A frame marked in columns carries its boxes as a fifth item.
    """
    import av
    from ariadne_mark.video.policy import WindowSelector, column_boxes
    selector = WindowSelector(profile)
    info = probe(path)
    upright = (info["height"], info["width"]) if info["rotation"] % 180 else (info["width"], info["height"])
    boxes = column_boxes(profile, *upright)
    with av.open(str(path), format="mp4", options={"protocol_whitelist": "file", "codec_whitelist": "h264,hevc,aac", "enable_drefs": "0"}) as container:
        validate_decoder_streams(container)
        last = None
        for index, frame in enumerate(container.decode(video=0)):
            if index >= 18000 or frame.pts is None or frame.time_base is None:
                raise UnsupportedMedia("Invalid or excessive video timeline during read-back")
            timestamp = frame.pts * frame.time_base
            if last is not None and timestamp <= last:
                raise UnsupportedMedia("Non-monotonic read-back timestamps")
            last = timestamp
            selected, window = selector.select(timestamp)
            if selected:
                # Defer the image conversion so callers can skip the rest of a
                # window after one independently decoded ID.
                row = (frame, float(timestamp), window, info["rotation"])
                yield (*row, boxes) if boxes and selector.in_columns() else row


class SampledFrame(tuple):
    """An ``(image, time)`` pair that also carries the decoded frame identity.

    Unpacks exactly like the historical 2-tuple. ``identity`` is
    ``{"stream", "pts", "time_base"}`` from the actual decoded frame, so a
    caller can tell repeated decodes of one encoded frame apart from distinct
    frames without relying on float seconds.
    """
    identity, normalization = None, ()

    def __new__(cls, image, time, identity=None, normalization=()):
        item = super().__new__(cls, (image, time))
        item.identity, item.normalization = identity, normalization
        return item


def frame_identity(frame, stream_index=0):
    """Integer PTS + rational time base, or None when the decoder has none.

    ``stream`` is the ordinal among video streams (inputs are limited to one),
    so every pass over one file uses the same key for the same frame.
    """
    pts, time_base = getattr(frame, "pts", None), getattr(frame, "time_base", None)
    if type(pts) is not int or time_base is None:
        return None
    try:
        rational = Fraction(time_base)
    except (TypeError, ValueError):
        return None
    return {"stream": stream_index, "pts": pts,
            "time_base": f"{rational.numerator}/{rational.denominator}"}


def sample_frames(path: Path, *, samples: int = 5):
    """Decode a bounded sample; never claim the sample verifies every frame.

    ``samples`` uniformly spaced positions are requested. Repeated decodes of
    one frame are dropped, so fewer frames may be yielded than requested.
    """
    import av
    from ariadne_mark.video.color import frame_image
    info = probe(path, reading=True)
    with av.open(str(path), format="mp4", options={"protocol_whitelist": "file", "codec_whitelist": "h264,hevc,aac", "enable_drefs": "0"}) as container:
        validate_decoder_streams(container, reading=True)
        stream = container.streams.video[0]
        seen = set()
        start = float((stream.start_time or 0) * stream.time_base)
        for i in range(samples):
            target = start + max(0, info["duration"] - .1) * i / max(samples - 1, 1)
            container.seek(int(target / float(stream.time_base)), stream=stream, backward=True)
            chosen = None
            for count, frame in enumerate(container.decode(stream)):
                chosen = frame
                if frame.time >= target or count >= 600:
                    break
            if chosen is not None and chosen.pts not in seen:
                seen.add(chosen.pts)
                yield SampledFrame(reading_image(frame_image(chosen), info), chosen.time,
                                   frame_identity(chosen), info.get("normalization", ()))
