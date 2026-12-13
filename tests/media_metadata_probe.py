"""Real local ffprobe execution, cancellation and unsupported input boundaries."""
import hashlib
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang import media_metadata as metadata


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires real ffmpeg and ffprobe')
class ProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='metadata-real-probe-')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root=Path(cls.temp.name)
        cls.video=cls.root/'tiny.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','1','-c:v','libx264',
                        '-threads','1','-pix_fmt','yuv420p','-c:a','aac','-movflags','+faststart',str(cls.video)],check=True,capture_output=True,timeout=30)
        cls.sub=cls.root/'sample.srt';cls.sub.write_text('1\n00:00:00,000 --> 00:00:00,900\nSynthetic subtitle\n')
        cls.mkv=cls.root/'tracks.mkv'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(cls.video),'-f','lavfi','-i','sine=frequency=880:sample_rate=48000',
                        '-i',str(cls.sub),'-map','0:v','-map','0:a','-map','1:a','-map','2:s','-t','1','-c:v','copy',
                        '-c:a:0','copy','-c:a:1','pcm_s16le','-c:s','srt','-metadata:s:a:0','language=zho',
                        '-metadata:s:a:1','language=eng','-metadata:s:s:0','language=zho',str(cls.mkv)],check=True,capture_output=True,timeout=30)

    def test_real_mp4_probe_publish_and_cache_keep_original_bytes(self):
        original=hashlib.sha256(self.video.read_bytes()).hexdigest()
        version,probe=metadata.inspect_file(self.video,root=self.root)
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);metadata.install(db)
        value=metadata.publish(db,self.video,version,probe,self.root)
        self.assertEqual(value['video'][0]['codec'],'h264');self.assertEqual(value['audio'][0]['codec'],'aac')
        self.assertEqual((value['video'][0]['width'],value['video'][0]['height']),(160,90))
        self.assertAlmostEqual(value['duration'],1,delta=.15)
        self.assertEqual(metadata.cached(db,self.video,self.root)['file_version'],version)
        self.assertEqual(hashlib.sha256(self.video.read_bytes()).hexdigest(),original)

    def test_real_matroska_multiple_audio_and_subtitle_metadata(self):
        _,probe=metadata.inspect_file(self.mkv,root=self.root)
        data=metadata.normalize_probe(probe,self.mkv.stat().st_size)
        self.assertIn('matroska',data['containers']);self.assertEqual(len(data['audio']),2)
        self.assertEqual([track['codec'] for track in data['audio']],['aac','pcm_s16le'])
        self.assertEqual([track['language'] for track in data['audio']],['zho','eng'])
        self.assertEqual(len(data['subtitles']),1);self.assertEqual(data['subtitles'][0]['language'],'zho')

    def test_corrupt_and_playlist_inputs_fail_without_rewriting_originals(self):
        for name,contents in [('broken.mp4',b'corrupt media'),('external.m3u8',b'#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:1/private.ts\n#EXT-X-ENDLIST\n')]:
            with self.subTest(name=name):
                path=self.root/name;path.write_bytes(contents)
                with self.assertRaisesRegex(metadata.MediaMetadataError,'probe_failed'):metadata.inspect_file(path,root=self.root)
                self.assertEqual(path.read_bytes(),contents)

    def test_cancel_timeout_and_stale_version_do_not_publish_or_change_source(self):
        original=self.video.read_bytes();stop=threading.Event();stop.set()
        with self.assertRaisesRegex(metadata.MediaMetadataError,'probe_cancelled'):metadata.inspect_file(self.video,root=self.root,stop=stop)
        with self.assertRaisesRegex(metadata.MediaMetadataError,'source_changed'):metadata.inspect_file(self.video,expected_version='stale',root=self.root)
        with self.assertRaisesRegex(metadata.MediaMetadataError,'probe_timeout'):metadata.inspect_file(self.video,root=self.root,timeout=.000001)
        self.assertEqual(self.video.read_bytes(),original)


if __name__=='__main__':unittest.main(verbosity=2)
