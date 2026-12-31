"""The page names the watermark search limit when a video is chosen, before the upload."""
from importlib.resources import files
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
SEARCH = {'max_frames': 2000, 'max_seconds': 120, 'measured_frames': {'cpu_cores': 2, '720p': 1050, '1080p': 750}}
SCRIPT = r"""
const fs=require('fs'), vm=require('vm'), elements=new Map();
const [app,health,...files]=process.argv.slice(1);
function element() {return {textContent:'',children:[],on:{},append(){},replaceChildren(){},focus(){},addEventListener(n,f){this.on[n]=f}}}
const document={getElementById(id){if(!elements.has(id))elements.set(id,element());return elements.get(id)},createElement:element,querySelectorAll(){return []}};
let requests=[];
const fetch=async url=>{requests.push(url);return health==='down'?{ok:false}:{ok:true,json:async()=>JSON.parse(health)}};
const context=vm.createContext({document,fetch,DataView,String,Number});
vm.runInContext(fs.readFileSync(app,'utf8'),context);
(async()=>{
  const shown=[]; await new Promise(r=>setTimeout(r,20));
  for(const name of files){
    const blob=new Blob([fs.readFileSync(name)]); blob.name=name;
    document.getElementById('file').files=[blob];
    if(document.getElementById('file').on.change) await document.getElementById('file').on.change();
    await new Promise(r=>setTimeout(r,20));
    shown.push(document.getElementById('video-limit').textContent);
  }
  console.log(JSON.stringify({shown,requests}));
})();
"""


def box(kind, body, *, large=False):
    if large:
        return struct.pack('>I4sQ', 1, kind, len(body) + 16) + body
    return struct.pack('>I4s', len(body) + 8, kind) + body


def track(handler, runs, timescale, size=(0, 0), *, version=0):
    times = struct.pack('>QQIQ', 0, 0, timescale, 0) if version else struct.pack('>IIII', 0, 0, timescale, 0)
    stts = struct.pack('>II', 0, len(runs)) + b''.join(struct.pack('>II', *run) for run in runs)
    return box(b'trak', box(b'tkhd', bytes(76) + struct.pack('>II', size[0] << 16, size[1] << 16)) + box(b'mdia',
        box(b'mdhd', bytes([version, 0, 0, 0]) + times + bytes(4)) + box(b'hdlr', bytes(8) + handler + bytes(13))
        + box(b'minf', box(b'stbl', box(b'stts', stts)))))


def movie(seconds, fps, size, *, first=b'', large=False, version=0):
    sound = track(b'soun', [(seconds * 48, 1000)], 48000, version=version)
    video = track(b'vide', [(seconds * fps - 1, 512), (1, 512)], fps * 512, size, version=version)
    return box(b'ftyp', b'isom' + bytes(4)) + first + box(b'moov', box(b'mvhd', bytes(100)) + sound + video, large=large)


@unittest.skipUnless(shutil.which('node'), 'requires Node.js UI functional probe')
class VideoLimitNoticeTests(unittest.TestCase):
    def choose(self, *files, health=None):
        with tempfile.TemporaryDirectory() as folder:
            paths = []
            for index, (name, data) in enumerate(files):
                paths.append(str(Path(folder) / f'{index}-{name}'))
                Path(paths[-1]).write_bytes(data)
            health = health or json.dumps({'max_upload_bytes': 1 << 20, 'video_search': SEARCH})
            result = subprocess.run(['node', '-e', SCRIPT, str(ROOT / 'src/ariadne_mark/verifier_assets/app.js'), health, *paths],
                                    text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        answer = json.loads(result.stdout)
        # The notice is computed in the browser: choosing a file sends nothing.
        self.assertEqual(answer['requests'], ['/health'])
        return answer['shown']

    def test_long_video_is_announced_with_its_covered_part(self):
        hd, full, fast = self.choose(('a.mp4', movie(75, 30, (1280, 720))), ('b.mp4', movie(75, 30, (1080, 1920))),
                                     ('c.mp4', movie(30, 60, (1280, 720))))
        self.assertIn('This video is 75 s long', hd)
        self.assertIn('about its first 35 s', hd)
        self.assertIn('about its first 25 s', full)
        self.assertIn('This video is 30 s long', fast)
        self.assertIn('about its first 18 s', fast)
        for text in (hd, full, fast):
            self.assertIn('120 s', text)
            self.assertIn('2000 frames', text)
            self.assertIn('Check incomplete or unavailable', text)

    def test_video_within_the_limit_and_images_show_nothing(self):
        self.assertEqual(self.choose(('a.mp4', movie(10, 30, (1920, 1080))), ('b.mp4', movie(35, 30, (1280, 720))),
                                     ('c.png', b'\x89PNG')), ['', '', ''])

    def test_notice_disappears_when_a_short_video_is_chosen_next(self):
        long, short = self.choose(('a.mp4', movie(75, 30, (1280, 720))), ('b.mp4', movie(5, 30, (1280, 720))))
        self.assertTrue(long)
        self.assertEqual(short, '')

    def test_layouts_of_the_header(self):
        shown = self.choose(('a.mp4', movie(75, 30, (1280, 720), first=box(b'mdat', bytes(5000)))),
                            ('b.mp4', movie(75, 30, (1280, 720), first=box(b'mdat', bytes(50), large=True), large=True)),
                            ('c.mp4', movie(75, 30, (1280, 720), version=1)))
        for text in shown:
            self.assertIn('about its first 35 s', text)

    def test_unreadable_header_gives_the_general_limit(self):
        fragmented = box(b'ftyp', bytes(8)) + box(b'moov', track(b'vide', [], 15360, (1280, 720)))
        cut = movie(75, 30, (1280, 720))
        for data in (b'', b'broken', bytes(4096), fragmented, cut[:len(cut) // 2], box(b'moov', b'\xff' * 64)):
            with self.subTest(size=len(data)):
                text, = self.choose(('a.mp4', data))
                self.assertIn('A long video may be checked only in part', text)
                self.assertIn('2000 frames', text)

    def test_unknown_limits_are_not_invented(self):
        video = ('a.mp4', movie(75, 30, (1280, 720)))
        self.assertEqual(self.choose(video, health='down'), [''])
        self.assertEqual(self.choose(video, health=json.dumps({'max_upload_bytes': 1 << 20})), [''])


class VideoLimitHealthTests(unittest.TestCase):
    def test_health_states_the_real_budget_and_what_was_measured(self):
        import inspect
        from ariadne_mark.server import make_server
        from ariadne_mark.video.detection import scan_video
        server = make_server(object(), port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen('http://%s:%d/health' % server.server_address, timeout=5) as response:
                search = json.load(response)['video_search']
        finally:
            server.shutdown()
            server.server_close()
        defaults = inspect.signature(scan_video).parameters
        self.assertEqual((search['max_frames'], search['max_seconds']),
                         (defaults['max_frames'].default, defaults['max_seconds'].default))
        self.assertEqual(search, SEARCH)

    def test_page_has_a_place_for_the_notice(self):
        page = files('ariadne_mark').joinpath('verifier_assets', 'index.html').read_text()
        self.assertIn('id="video-limit" role="status"', page)


if __name__ == '__main__':
    unittest.main()
