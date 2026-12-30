"""The verifier reads files that the exporter refuses, and says what it changed.

A platform may attach a colour profile, upscale a clip or add a subtitle track.
Export rules stay as they are; a checking-only path normalizes these inputs.
"""
from fractions import Fraction
import io
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ariadne_mark.errors import UnsupportedMedia
from ariadne_mark.verification.media import open_image, verify_file

try:
    from PIL import Image, ImageCms
except ImportError:
    Image = None


def rgb_profile(primaries, gamma=2.2):
    """A minimal ICC v2 matrix profile: D50 XYZ of R, G and B, and one gamma."""
    s15 = lambda x: struct.pack('>i', round(x * 65536))
    xyz = lambda v: b'XYZ \0\0\0\0' + b''.join(map(s15, v))
    curve = b'curv\0\0\0\0' + struct.pack('>IHxx', 1, round(gamma * 256))
    desc = b'desc\0\0\0\0' + struct.pack('>I', 8) + b'fixture\0' + b'\0' * 78
    tags = [(b'desc', desc + b'\0' * (-len(desc) % 4)), (b'wtpt', xyz((.9642, 1, .8249)))]
    tags += [(n, xyz(v)) for n, v in zip((b'rXYZ', b'gXYZ', b'bXYZ'), primaries)]
    tags += [(n, curve) for n in (b'rTRC', b'gTRC', b'bTRC')]
    offset, table, body = 128 + 4 + 12 * len(tags), b'', b''
    for name, data in tags:
        table += name + struct.pack('>II', offset + len(body), len(data)); body += data
    head = struct.pack('>I4sI4s4s4s', offset + len(body), b'lcms', 0x02100000, b'mntr', b'RGB ', b'XYZ ')
    head += struct.pack('>6H', 2026, 1, 1, 0, 0, 0) + b'acsp' + b'\0' * 28 + b''.join(map(s15, (.9642, 1, .8249)))
    return head.ljust(128, b'\0') + struct.pack('>I', len(tags)) + table + body


# Display P3, chromatically adapted to D50.
P3 = rgb_profile(((.5151, .2412, -.0011), (.2919, .6922, .0419), (.1572, .0666, .7841)))


@unittest.skipUnless(Image, 'requires Pillow')
class ImageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)

    def scene(self):
        x = Image.linear_gradient('L').resize((320, 256)); y = x.transpose(Image.Transpose.ROTATE_180)
        return Image.merge('RGB', (x.point(lambda v: 60 + v // 2), y.point(lambda v: 60 + v // 2), x.point(lambda v: 90 + v // 4)))

    def difference(self, a, b):
        from PIL import ImageChops, ImageStat
        return max(ImageStat.Stat(ImageChops.difference(a, b)).mean)

    def test_a_converted_image_is_read_back_in_srgb(self):
        source = self.scene()
        srgb = ImageCms.createProfile('sRGB')
        wide = ImageCms.profileToProfile(source, srgb, ImageCms.ImageCmsProfile(io.BytesIO(P3)), renderingIntent=1)
        self.assertGreater(self.difference(source, wide), 3)
        wide.save(self.path / 'p3.png', icc_profile=P3)
        notes = []
        image = open_image(self.path / 'p3.png', normalized=notes)
        self.assertEqual(notes, ['icc_profile_converted_to_srgb'])
        self.assertLess(self.difference(source, image), 1.5)

    def test_modes_with_a_profile(self):
        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        alpha = self.scene().copy(); alpha.putalpha(Image.linear_gradient('L').resize(alpha.size))
        for name, image, mode in (('rgba', alpha, 'RGBA'), ('p', self.scene().quantize(64), 'RGB')):
            with self.subTest(name):
                image.save(self.path / (name + '.png'), icc_profile=srgb)
                result = open_image(self.path / (name + '.png'), normalized=[])
                self.assertEqual(result.mode, mode)
                self.assertLess(self.difference(result.convert('RGB'), image.convert('RGB')), 1)
                if mode == 'RGBA':
                    self.assertEqual(result.getchannel('A').tobytes(), alpha.getchannel('A').tobytes())

    def test_an_unusable_profile_is_not_guessed(self):
        for name, profile in (('broken', b'not a profile'), ('large', P3 + b'\0' * (5 << 20))):
            self.scene().save(self.path / (name + '.jpg') if name == 'broken' else self.path / (name + '.png'), icc_profile=profile)
        for name in ('broken.jpg', 'large.png'):
            with self.subTest(name), self.assertRaises(UnsupportedMedia):
                open_image(self.path / name, normalized=[])

    def test_export_still_refuses_a_profile(self):
        self.scene().save(self.path / 'p3.png', icc_profile=P3)
        with self.assertRaisesRegex(UnsupportedMedia, 'ICC'):
            open_image(self.path / 'p3.png')

    def test_the_report_names_the_change(self):
        from ariadne_mark.public_verifier import public_report
        class Marker:
            algorithm = 'adobe.trustmark.Q.bch5'
            def decode(self, image): return None
        self.scene().save(self.path / 'p3.png', icc_profile=P3)
        self.scene().save(self.path / 'plain.png')
        with patch('ariadne_mark.verification.media.inspect_c2pa', return_value={'status': 'not_found'}):
            tagged = verify_file(self.path / 'p3.png', marker=Marker())
            plain = verify_file(self.path / 'plain.png', marker=Marker())
        self.assertEqual(tagged['watermark']['status'], 'not_found')
        self.assertEqual(tagged['watermark']['normalization'], ['icc_profile_converted_to_srgb'])
        self.assertEqual(public_report(tagged)['watermark']['normalization'], ['icc_profile_converted_to_srgb'])
        self.assertEqual(plain['watermark']['normalization'], [])


def add_subtitles(source, destination):
    import av
    with av.open(str(source)) as video, av.open(str(destination), 'w') as output:
        text = output.add_stream('mov_text')
        text.codec_context.subtitle_header = (
            b'[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, '
            b'SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, '
            b'Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n'
            b'Style: Default,Arial,16,&Hffffff,&Hffffff,&H0,&H0,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n'
            b'[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n')
        picture = output.add_stream_from_template(video.streams.video[0])
        for packet in video.demux(video=0):
            if packet.dts is not None:
                packet.stream = picture; output.mux(packet)
        packet = av.Packet(struct.pack('>H', 7) + b'fixture')
        packet.stream, packet.pts, packet.dts, packet.duration, packet.time_base = text, 0, 0, 400, Fraction(1, 1000)
        output.mux(packet)


@unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
class VideoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(); cls.addClassCleanup(folder.cleanup)
        cls.path = Path(folder.name)
        def make(name, size, *extra):
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=size={size}:rate=10:duration=0.5', *extra,
                            '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-preset', 'ultrafast', str(cls.path / name)], check=True)
        make('plain.mp4', '320x256')
        make('timecode.mp4', '320x256', '-timecode', '00:00:00:00')
        add_subtitles(cls.path / 'plain.mp4', cls.path / 'subs.mp4')
        make('wide.mp4', '2560x1440')
        add_subtitles(cls.path / 'wide.mp4', cls.path / 'wide-subs.mp4')
        make('huge.mp4', '4200x512')

    def scan(self, name):
        from ariadne_mark.video.detection import scan_video
        sizes = []
        class Marker:
            def decode_logits(self, image): sizes.append(image.size); return None, [0.] * 100
            def aggregate_logits(self, rows): return None
        return scan_video(self.path / name, Marker()), set(sizes)

    def test_added_subtitles_do_not_prevent_a_check(self):
        for name in ('subs.mp4', 'timecode.mp4'):
            with self.subTest(name):
                result, sizes = self.scan(name)
                self.assertEqual((result['status'], sizes), ('not_found', {(320, 256)}))
                self.assertEqual(result['search']['normalization'], ['other_streams_ignored'])

    def test_a_wide_video_is_reduced_to_the_export_limit(self):
        # The second pass over fixed regions reads the same reduced frames and
        # accepts the same added tracks as the first one.
        for name, notes in (('wide.mp4', []), ('wide-subs.mp4', ['other_streams_ignored'])):
            with self.subTest(name):
                result, sizes = self.scan(name)
                self.assertEqual((result['status'], sizes), ('not_found', {(1920, 1080), (608, 1080)}))
                self.assertEqual(result['search']['normalization'], ['frames_reduced_to_1920', *notes])
                self.assertEqual([r['box'] for r in result['search']['extra_regions']['regions']], [[656, 0, 1264, 1080]])
                self.assertTrue(result['search']['extra_regions']['complete'])

    def test_a_supported_video_is_not_changed(self):
        result, sizes = self.scan('plain.mp4')
        self.assertEqual((sizes, result['search']['normalization']), ({(320, 256)}, []))

    def test_limits_remain(self):
        from ariadne_mark.video import probe, sample_frames
        for name in ('subs.mp4', 'wide.mp4'):
            with self.subTest(name), self.assertRaises(UnsupportedMedia):
                probe(self.path / name)  # the exporter's rule is unchanged
            self.assertTrue(list(sample_frames(self.path / name)))
        with self.assertRaises(UnsupportedMedia):
            self.scan('huge.mp4')


if __name__ == '__main__':
    unittest.main()
