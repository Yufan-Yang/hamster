import hashlib
import io
import json
import subprocess
import unittest
from PIL import Image
import playback_cache as fixtures
from shiguang import board, core, video_preview


class PreviewTests(unittest.TestCase):
    client=fixtures.PlaybackCacheTests.client
    job=fixtures.PlaybackCacheTests.job
    collection=fixtures.PlaybackCacheTests.collection
    setUpClass=classmethod(fixtures.PlaybackCacheTests.setUpClass.__func__)

    def setUp(self):
        fixtures.PlaybackCacheTests.setUp(self)
        cmd=['ffmpeg','-nostdin','-v','error','-y']
        for color in ('red','lime','blue'):
            cmd+=['-f','lavfi','-i',f'color={color}:size=160x90:rate=10:duration=2']
        subprocess.run(cmd+['-filter_complex','[0:v][1:v][2:v]concat=n=3:v=1:a=0','-c:v','libx264',
                            '-threads','1',str(self.source)],check=True,timeout=30)
        self.before=hashlib.sha256(self.source.read_bytes()).hexdigest()
        item=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        self.url=item['src'].replace('?','/preview?')
        self.guest=core.app.test_client()

    def claim(self):
        for _ in range(2):
            self.assertEqual(self.guest.post(self.url).json['state'],'queued')
        task=board.claim_task('qa-preview',['video_preview'])
        self.assertIsNone(board.claim_task('qa-other',['video_preview']))
        return task

    def test_sample_timing_and_revoke(self):
        task=self.claim()
        board.run_claimed(task,'qa-preview')
        index=self.guest.get(self.url).json
        self.assertEqual(index['times'],list(range(6)))
        with self.guest.get(self.url+'&image=1') as r:
            self.assertEqual(r.mimetype,'image/jpeg')
            image=Image.open(io.BytesIO(r.data))
            for i,t in enumerate(index['times']):
                rgb=image.getpixel((i*160+80,45))
                self.assertGreater(rgb[t//2],230)
                self.assertLess(sum(rgb)-rgb[t//2],25)
        self.assertEqual(self.before,hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(self.guest.get(self.url.split('?')[0]+'?image=1').status_code,404)
        core.q("UPDATE jobs SET status='cancelled' WHERE id=?",(self.jid,))
        for suffix in ('','&image=1'):
            self.assertEqual(self.guest.get(self.url+suffix).status_code,404)

    def test_cancel_does_not_publish(self):
        task=self.claim()
        with self.assertRaises(board.LostLease):
            video_preview.build(task,lambda *_:False)
        self.assertFalse(list(video_preview.root().iterdir()))
        self.assertEqual(self.guest.get(self.url+'&image=1').status_code,404)

if __name__=='__main__':unittest.main(verbosity=2)
