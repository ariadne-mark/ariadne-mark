"""Many different uploads through one verifier: does its memory keep growing?

Starts the HTTP service with its isolated worker and sends unmarked images of
many sizes, short videos and broken files. Records the memory of the server and
of the worker's process tree. Linux only. Needs provisioned models.
"""
import argparse
import http.client
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time

import numpy as np
from PIL import Image


def tree(pid):
    found, queue = [], [pid]
    while queue:
        pid = queue.pop()
        found.append(pid)
        try:
            queue += map(int, Path(f'/proc/{pid}/task/{pid}/children').read_text().split())
        except (OSError, ValueError):
            pass
    return found


def memory_mb(pids):
    """Proportional set size: shared pages are not counted twice."""
    total = 0
    for pid in pids:
        try:
            total += sum(int(line.split()[1]) for line in Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines() if line.startswith('Pss:'))
        except OSError:
            pass
    return round(total / 1024, 1)


def picture(rng, index):
    size = [int(rng.integers(256, side)) for side in ((640, 480), (1280, 720), (1920, 1080), (4000, 3000))[index % 4]]
    small = rng.integers(0, 256, (max(2, size[1] // 24), max(2, size[0] // 24), 3), dtype='uint8')
    return Image.fromarray(small).resize(size, Image.Resampling.BICUBIC)


def clip(rng, folder):
    import av
    path = folder / 'clip.mp4'
    width, height = [(320, 256), (640, 360), (1280, 720)][int(rng.integers(3))]
    with av.open(str(path), 'w') as output:
        stream = output.add_stream('libx264', rate=int(rng.integers(8, 30)))
        stream.width, stream.height, stream.pix_fmt, stream.options = width, height, 'yuv420p', {'preset': 'ultrafast'}
        base = np.asarray(Image.fromarray(rng.integers(0, 256, (20, 30, 3), dtype='uint8')).resize((width, height)))
        for shift in range(int(rng.integers(6, 14))):
            for packet in stream.encode(av.VideoFrame.from_ndarray(np.roll(base, shift * 4, 1), format='rgb24')):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    return path.read_bytes()


def upload(rng, index, folder):
    """(format, body): 1 of 10 is broken, 1 of 5 is a video."""
    if index % 10 == 9:
        return ['png', 'jpg', 'mp4'][index // 10 % 3], rng.bytes(int(rng.integers(100, 200000)))
    if index % 5 == 2:
        return 'mp4', clip(rng, folder)
    data, kind = io.BytesIO(), ['png', 'jpg'][index % 2]
    picture(rng, index).save(data, 'PNG' if kind == 'png' else 'JPEG')
    return kind, data.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('output', type=Path, help='new JSONL file')
    parser.add_argument('--uploads', type=int, default=400)
    parser.add_argument('--every', type=int, default=20)
    args = parser.parse_args()
    from ariadne_mark.isolated_verifier import IsolatedVerifier
    from ariadne_mark.server import make_server
    rng, answers = np.random.default_rng(20261229), {}
    with args.output.open('x') as report, tempfile.TemporaryDirectory() as folder, IsolatedVerifier(verification_scope='current') as sdk:
        server = make_server(sdk, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started, workers = time.monotonic(), []
        for index in range(args.uploads):
            kind, body = upload(rng, index, Path(folder))
            connection = http.client.HTTPConnection(*server.server_address, timeout=200)
            connection.request('POST', '/verify?format=' + kind, body=body)
            response = connection.getresponse()
            answer = json.loads(response.read())
            connection.close()
            outcome = f"{kind} {response.status} {answer.get('watermark', {}).get('status', answer.get('error'))}"
            answers[outcome] = answers.get(outcome, 0) + 1
            pid = sdk._process.pid if sdk._process else None
            if pid not in workers:
                workers.append(pid)
            if (index + 1) % args.every == 0:
                row = {'uploads': index + 1, 'seconds': round(time.monotonic() - started), 'server_mb': memory_mb([os.getpid()]),
                       'worker_mb': memory_mb(tree(pid)) if pid else None, 'worker_processes': len(tree(pid)) if pid else 0,
                       'worker_starts': len(workers), 'temporary_files': len(list(Path(tempfile.gettempdir()).glob('ariadne-upload-*')))}
                print(json.dumps(row), flush=True)
                report.write(json.dumps(row) + '\n')
        report.write(json.dumps({'answers': answers}) + '\n')
        print(json.dumps({'answers': answers}))
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
