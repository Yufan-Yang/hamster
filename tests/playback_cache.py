"""Real source-bound HLS/remux artifacts, cancellation and publication boundaries."""
import hashlib,importlib.util,json,os,shutil,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('hls_fixtures',Path(__file__).with_name('crawl_home_search.py'))
fixtures=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixtures)
from shiguang import core,library,playback_cache as cache,media_metadata,board

@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires real ffmpeg and ffprobe')
class PlaybackCacheTests(unittest.TestCase):
    client=fixtures.HomeSearchTests.client
    collection=fixtures.HomeSearchTests.collection
    job=fixtures.HomeSearchTests.job
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(prefix='hls-seed-');cls.addClassCleanup(cls.temp.cleanup);cls.video=Path(cls.temp.name)/'sample.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12','-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','2','-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-c:a','aac','-movflags','+faststart',str(cls.video)],check=True,capture_output=True,timeout=60)
    def setUp(self):
        fixtures.HomeSearchTests.setUp(self);self.media=self.path/'media';self.media.mkdir()
        for obj,name,value in [(core,'MEDIA',self.media),(core,'WAKE_DIR',self.path/'wake'),(library,'STATE',self.path),(library,'PLAY_CACHE',self.media/'.cache'/'play')]:
            p=patch.object(obj,name,value);p.start();self.addCleanup(p.stop)
        self.source=self.media/'sample.mp4';shutil.copy2(self.video,self.source);self.original=hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.jid=self.job('user:alice','Real HLS sample');core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(self.source)]),self.jid))
    def test_real_hls_build_has_complete_source_bound_assets_and_preserves_original(self):
        key=cache.signature(self.source);self.assertEqual(cache.build(self.source,key),key);self.assertEqual(cache.ready(self.source),key)
        root=cache.cache_root()/key
        self.assertEqual({p.name for p in root.iterdir()},{'media.mp4','index.m3u8','source.json'})
        self.assertIn('#EXT-X-ENDLIST',(root/'index.m3u8').read_text());self.assertIn('#EXT-X-MAP:',(root/'index.m3u8').read_text())
        probe=subprocess.run(['ffprobe','-v','error','-show_streams','-of','json',str(root/'media.mp4')],check=True,capture_output=True,text=True,timeout=30)
        codecs={s['codec_type']:s['codec_name'] for s in json.loads(probe.stdout)['streams']};self.assertEqual(codecs['video'],'h264');self.assertEqual(codecs['audio'],'aac')
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.original)
    def test_ready_artifact_is_reused_without_second_probe_or_encoder(self):
        key=cache.signature(self.source);cache.build(self.source,key)
        with patch.object(media_metadata,'inspect_file',side_effect=AssertionError('duplicate probe')),patch.object(cache.subprocess,'Popen',side_effect=AssertionError('duplicate encoder')):
            self.assertEqual(cache.build(self.source,key),key)
    def test_cancellation_does_not_publish_and_cleans_partial_directory(self):
        key=cache.signature(self.source)
        with self.assertRaises(board.LostLease):cache.build(self.source,key,lambda *_:False)
        self.assertFalse((cache.cache_root()/key).exists());self.assertFalse(list(cache.cache_root().glob('.building-*')))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.original)
    def test_source_rewrite_during_packaging_does_not_publish_old_artifact(self):
        key=cache.signature(self.source);original=cache.subprocess.Popen
        def process(command,*args,**kwargs):
            p=original(command,*args,**kwargs)
            if 'ffmpeg' in command:self.source.write_bytes(self.source.read_bytes())
            return p
        with patch.object(cache.subprocess,'Popen',side_effect=process):
            with self.assertRaises(ValueError):cache.build(self.source,key)
        self.assertFalse((cache.cache_root()/key).exists());self.assertFalse(list(cache.cache_root().glob('.building-*')))
    def test_internal_symlink_is_rejected_before_probe_or_encoder(self):
        key=cache.signature(self.source);alias=self.media/'alias.mp4';alias.symlink_to(self.source)
        with patch.object(cache.subprocess,'Popen',side_effect=AssertionError('must not read linked media')):
            with self.assertRaises(media_metadata.MediaMetadataError):cache.build(alias,key)
    def test_output_over_budget_is_rejected_before_publication(self):
        key=cache.signature(self.source);original=cache.subprocess.Popen
        def process(command,*args,**kwargs):
            p=original(command,*args,**kwargs)
            if 'ffmpeg' in command:cache.MAX_CACHE=1
            return p
        with patch.object(cache,'MAX_CACHE',cache.MAX_CACHE),patch.object(cache.subprocess,'Popen',side_effect=process):
            with self.assertRaisesRegex(ValueError,'容量'):cache.build(self.source,key)
        self.assertFalse((cache.cache_root()/key).exists());self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),self.original)
    def test_mkv_remux_reads_bound_descriptor_and_preserves_original_bytes(self):
        mkv=self.media/'sample.mkv';subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(self.source),'-c','copy',str(mkv)],check=True,capture_output=True,timeout=30)
        before=hashlib.sha256(mkv.read_bytes()).hexdigest();core.q('UPDATE jobs SET files=? WHERE id=?',(json.dumps([str(mkv)]),self.jid))
        item=self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        self.assertTrue(item['needs_remux'])
        with patch('subprocess.Popen',side_effect=AssertionError('encoder in request')):
            for method in ('head','head','get'):
                response=getattr(core.app.test_client(),method)(item['src'])
                self.assertEqual(response.status_code,202)
                self.assertEqual(response.headers['Retry-After'],'2')
        rows=core.q("SELECT * FROM tasks WHERE kind='browser_remux'")
        self.assertEqual(len(rows),1)
        task=board.task_dict(rows[0])
        with self.assertRaises(board.LostLease):
            cache.prepare_remux(task,lambda *_:False)
        self.assertFalse(list(library.PLAY_CACHE.glob('*.mp4')))
        claimed=board.claim_task('qa-remux',['browser_remux'])
        self.assertEqual(claimed['id'],task['id'])
        board.run_claimed(claimed,'qa-remux')
        self.assertEqual(core.q('SELECT state FROM tasks WHERE id=?',(task['id'],),one=True)['state'],'done')
        self.assertEqual(core.app.test_client().head(item['src']).status_code,200)
        response=core.app.test_client().get(item['src']);self.assertEqual(response.status_code,200)
        output=self.media/'verified-response.mp4';output.write_bytes(response.data);response.close()
        probe=subprocess.run(['ffprobe','-v','error','-show_streams','-of','json',str(output)],check=True,capture_output=True,text=True,timeout=30)
        self.assertEqual({s['codec_name'] for s in json.loads(probe.stdout)['streams']},{'h264','aac'})
        self.assertEqual(hashlib.sha256(mkv.read_bytes()).hexdigest(),before)
    def test_uncached_aac_listening_copies_audio_packets_without_reencoding(self):
        with patch.object(media_metadata, 'read_cached', return_value=None):
            output = library.remux_for_browser(self.source, listen=True)
        def packets(path):
            args = ['ffprobe','-v','error','-select_streams','a:0','-show_packets',
                    '-show_data_hash','sha256','-show_entries','packet=data_hash','-of','json',str(path)]
            result = subprocess.run(args,capture_output=True,text=True,check=True,timeout=15)
            return [packet['data_hash'] for packet in json.loads(result.stdout)['packets']]
        original = packets(self.source)
        self.assertTrue(original)
        self.assertEqual(packets(output), original)

    def test_audio_mode_uses_a_separate_guarded_seekable_track(self):
        item = self.alice.get('/api/jobs',query_string={'only':1,'ids':self.jid}).json['jobs'][0]['media'][0]
        url = item['src'] + '&listen=1'
        guest = core.app.test_client()
        self.assertEqual(guest.head(f'/play/{self.jid}/0?listen=1').status_code,404)
        for _ in range(2):
            self.assertEqual(guest.head(url).status_code,202)
        tasks = core.q("SELECT * FROM tasks WHERE kind='browser_remux'")
        self.assertEqual(len(tasks),1)
        task = board.claim_task('listen-qa',['browser_remux'])
        self.assertTrue(task['payload']['listen'])
        board.run_claimed(task,'listen-qa')
        response = guest.get(url)
        self.assertEqual((response.status_code,response.mimetype),(200,'audio/mp4'))
        output = self.media / 'verified-audio.m4a'
        output.write_bytes(response.data)
        response.close()
        info = subprocess.run(['ffprobe','-v','error','-show_streams','-of','json',str(output)],
                              capture_output=True,text=True,check=True,timeout=20)
        streams = json.loads(info.stdout)['streams']
        self.assertEqual([s['codec_type'] for s in streams],['audio'])
        self.assertEqual(streams[0]['codec_name'],'aac')
        partial = guest.get(url,headers={'Range':'bytes=0-19'})
        self.assertEqual((partial.status_code,partial.data),(206,output.read_bytes()[:20]))
        partial.close()
        video = guest.get(item['src'])
        self.assertEqual(video.data, self.source.read_bytes())
        self.assertEqual(hashlib.sha256(video.data).hexdigest(), self.original)
        video.close()
        self.source.write_bytes(b'new revision')
        self.assertEqual(guest.head(url).status_code,404)

    def test_task_handler_is_registered_in_fresh_task_process_import(self):
        result=subprocess.run([sys.executable,'-c',"from shiguang import main,board;assert 'prepare_playback' in board.TASK_KINDS"],cwd=Path(__file__).resolve().parents[1],env={**os.environ,'STATE_DIR':str(self.path/'child-state'),'DB_PATH':str(self.path/'child.db'),'MEDIA_ROOT':str(self.media),'COMPUTE_TOKEN':'qa-only'},capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)

if __name__=='__main__':unittest.main(verbosity=2)
