"""Video cases that shift, thin out or blank the marked windows.

Copies: frame-rate changes, time trims at several offsets, 360p at a low bit
rate, moved keyframes. Exports: a black start and a fade-in, where the first
marked window falls on frames that may not hold an ID.
Procedural scene, one export per case: evidence of behaviour, not a rate.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time

import av
import numpy as np
from PIL import Image

RATE = 24


def scene(path, *, size=(1280, 720), seconds=12, rate=RATE, black=0., fade=0., seed=20261229, crf=16):
    """A drifting multi-scale texture with a moving disc and light grain."""
    rng, (width, height) = np.random.default_rng(seed), size
    canvas = np.zeros((height + 200, width + 400, 3), 'float32')
    for cells, gain in ((6, 70), (24, 40), (90, 22), (300, 12)):
        noise = Image.fromarray(rng.integers(0, 256, (cells, cells * 2, 3), dtype='uint8'))
        canvas += (np.asarray(noise.resize((width + 400, height + 200), Image.Resampling.BICUBIC), 'float32') / 255 - .5) * gain * 2
    grain = [rng.normal(0, 3, (height, width, 1)).astype('float32') for _ in range(5)]
    yy, xx = np.mgrid[:height, :width]
    with av.open(str(path), 'w') as output:
        stream = output.add_stream('libx264', rate=rate)
        stream.width, stream.height, stream.pix_fmt = width, height, 'yuv420p'
        stream.options = {'crf': str(crf), 'preset': 'veryfast'}
        stream.codec_context.thread_count = 2
        for index in range(round(seconds * rate)):
            t = index / rate
            dx, dy = int(200 + 190 * np.sin(t / 3)), int(100 + 90 * np.cos(t / 4))
            frame = canvas[dy:dy + height, dx:dx + width] + 125 + grain[index % 5]
            disc = (xx - width * (.5 + .3 * np.sin(t))) ** 2 + (yy - height * .5) ** 2 < (height / 6) ** 2
            frame = np.where(disc[..., None], np.array([205, 120, 80], 'float32'), frame)
            level = 0. if t < black else 1. if not fade else min(1., (t - black) / fade)
            for packet in stream.encode(av.VideoFrame.from_ndarray(np.clip(frame * level, 0, 255).astype('uint8'), format='rgb24')):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)


X264 = ('-c:v', 'libx264', '-preset', 'veryfast', '-threads', '2')
LOW = ('-vf', 'scale=640:360')


def rate_limit(kbit):
    return ('-b:v', f'{kbit}k', '-maxrate', f'{kbit}k', '-bufsize', f'{2 * kbit}k')


def copies():
    """name -> (options before the input, options after it)"""
    result = {'reencode_crf23': ((), (*X264, '-crf', '23'))}
    for rate in (15, 25, 30, 60):
        result[f'rate_24_to_{rate}'] = ((), (*X264, '-crf', '23', '-r', str(rate)))
    for offset in (.1, .5, 1.3, 2.6, 4.1):
        result[f'trim_start_{offset}s'] = (('-ss', str(offset)), (*X264, '-crf', '23'))
    result['cut_without_reencoding_2.6s'] = (('-ss', '2.6'), ('-c', 'copy'))
    for kbit in (400, 200):
        result[f'360p_{kbit}kbit'] = ((), (*LOW, *X264, *rate_limit(kbit)))
    result['keyframe_every_7'] = ((), (*X264, '-crf', '23', '-g', '7'))
    result['keyframes_moved_by_0.31s'] = ((), (*X264, '-crf', '28', '-g', '600', '-sc_threshold', '0', '-force_key_frames', 'expr:gte(t,n_forced*2.5+0.31)'))
    result['one_keyframe_crf28'] = ((), (*X264, '-crf', '28', '-g', '600', '-sc_threshold', '0'))
    result['rate_30_trim_1.3s_360p_400kbit'] = (('-ss', '1.3'), (*LOW, *X264, *rate_limit(400), '-r', '30'))
    return result


STARTS = [('plain', 0, 0), *[(f'black_{s}s', s, 0) for s in (.05, .125, .5, 1, 2)],
          *[(f'fade_in_{s}s', 0, s) for s in (.5, 1, 2, 3)], ('black_0.5s_then_fade_1s', .5, 1)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('output', type=Path, help='new directory')
    parser.add_argument('--profiles', nargs='+', default=['economy_5s', 'economy_2s', 'resilient'])
    parser.add_argument('--parts', nargs='+', choices=['copies', 'starts'], default=['copies', 'starts'])
    args = parser.parse_args()
    from ariadne_mark.errors import AriadneError
    from ariadne_mark.pipeline import SDK
    from ariadne_mark.provenance import Action, GenerativeSystem, MediaKind, ProvenanceRecord
    from ariadne_mark.signing import SigningIdentity, create_development_identity
    from ariadne_mark.watermark import LazyWatermarker
    root = args.output
    root.mkdir(parents=True)
    create_development_identity(root / 'identity')
    identity = SigningIdentity.from_directory(root / 'identity', allow_dev=True)

    def save(**row):
        print(json.dumps(row), flush=True)
        with (root / 'report.jsonl').open('a') as file:
            file.write(json.dumps(row) + '\n')

    def export(sdk, source, target):
        record = ProvenanceRecord.create(publisher='Ariadne benchmark', system=GenerativeSystem('Procedural scene', '1'),
            media_kind=MediaKind.VIDEO, action=Action.CREATED, created_at=datetime.now(timezone.utc))
        return sdk.mark(source, target, record, audio_kind='none')

    for profile in args.profiles:
        with SDK(LazyWatermarker(), identity, video_profile=profile, verification_scope='current') as sdk:
            if 'copies' in args.parts:
                source, marked = root / 'scene.mp4', root / f'{profile}.mp4'
                if not source.exists():
                    scene(source)
                receipt = export(sdk, source, marked)
                save(part='export', profile=profile, seconds=receipt['seconds'], marked_frames=receipt['video']['marked_frames'])
                for name, (before, after) in copies().items():
                    target = root / 'copy.mp4'
                    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', *before, '-i', str(marked), '-map', '0:v', '-map_metadata', '-1', *after, str(target)], check=True)
                    started = time.monotonic()
                    mark = sdk.verify(target)['watermark']
                    ids = {e['token'] for e in mark.get('ids', [])} | {mark.get('token')} - {None}
                    save(part='copy', profile=profile, case=name, status=mark['status'], correct=mark.get('token') == receipt['token'],
                         other_id=bool(ids - {receipt['token']}), checked_frames=mark.get('checked_frames'),
                         bytes=target.stat().st_size, check_seconds=round(time.monotonic() - started, 1))
                    target.unlink()
            if 'starts' in args.parts:
                for name, black, fade in STARTS:
                    # Every frame is marked by "resilient": keep that run short.
                    source, target = root / 'start.mp4', root / 'start-marked.mp4'
                    scene(source, seconds=3.5 if profile == 'resilient' else 6, black=black, fade=fade)
                    started, error = time.monotonic(), None
                    try:
                        export(sdk, source, target)
                    except AriadneError as exc:
                        error = str(exc)
                    save(part='start', profile=profile, case=name, exported=error is None, error=error, seconds=round(time.monotonic() - started, 1))
                    for path in (source, target, target.with_name(target.name + '.receipt.json')):
                        path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
