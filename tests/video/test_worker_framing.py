"""The Node worker joins a frame once, whatever chunks the pipe delivers.

Runs the real worker.mjs with stub model packages, so no model, ONNX runtime
or network is needed. The stub counts the bytes that Buffer.concat copies.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

import ariadne_mark.videoq

WORKER = Path(ariadne_mark.videoq.__file__).with_name('worker.mjs')
WATERMARK = '''
const {createHash}=require('node:crypto');
let copied=0;const concat=Buffer.concat;
Buffer.concat=(list,size)=>{const out=concat(list,size);copied+=out.length;return out;};
exports.createRuntime=()=>({createSession:async()=>({run:async()=>({})})});
exports.DataLayer=class{decode(){return {valid:false};}encode(){return [];}};
// The first two "logits" carry the byte count, the next 32 the frame digest.
exports.Watermarker={create:async()=>({async decodeFrame(f){
 const row=new Float64Array(100);row[0]=copied;row[1]=f.data.length;copied=0;
 createHash('sha256').update(f.data).digest().forEach((x,i)=>{row[i+2]=x;});return row;}})};
'''


@unittest.skipUnless(shutil.which('node'), 'requires Node.js')
class WorkerFramingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        for name, code in [('@variax-ai/video-watermark', WATERMARK), ('onnxruntime-node', '')]:
            package = root / 'runtime/node_modules' / name
            package.mkdir(parents=True)
            (package / 'index.js').write_text(code)
        (root / 'runtime/package.json').write_text('{}')
        (root / 'models').mkdir()
        for name in ('encoder_Q.onnx', 'decoder_Q.onnx'):
            (root / 'models' / name).write_bytes(b'stub')
        self.process = subprocess.Popen(['node', str(WORKER), str(root / 'runtime'), str(root / 'models'), '1'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        self.assertEqual(self.receive()['ready'], True)

    def stop(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)
        self.process.stdout.close()

    def receive(self):
        size = struct.unpack('>I', self.process.stdout.read(4))[0]
        return json.loads(self.process.stdout.read(size))

    def message(self, width, height, body):
        head = json.dumps({'op': 'decode', 'width': width, 'height': height, 'n': len(body)}).encode()
        return struct.pack('>I', len(head)) + head + body

    def check(self, body, row):
        self.assertEqual(row[1], len(body))
        self.assertEqual(bytes(int(x) for x in row[2:34]), hashlib.sha256(body).digest())

    def test_a_1080p_frame_is_copied_once(self):
        body = os.urandom(1920 * 1080 * 4)
        for _ in range(3):
            self.process.stdin.write(self.message(1920, 1080, body))
            self.process.stdin.flush()
            row = self.receive()['logits']
            self.check(body, row)
            self.assertLess(row[0] / len(body), 1.1, 'frame bytes were copied again for later pipe chunks')

    def test_requests_split_and_joined_at_any_boundary_stay_intact(self):
        bodies = [os.urandom(256 * 256 * 4) for _ in range(3)]
        data = b''.join(self.message(256, 256, body) for body in bodies)
        # Header bytes one by one, then uneven pieces that straddle requests.
        pieces, start = [data[i:i + 1] for i in range(12)], 12
        for size in (70001, 200000, 65536, 262144, len(data)):
            pieces.append(data[start:start + size])
            start += size
        for piece in pieces:
            self.process.stdin.write(piece)
            self.process.stdin.flush()
        for body in bodies:
            self.check(body, self.receive()['logits'])


if __name__ == '__main__':
    unittest.main()
