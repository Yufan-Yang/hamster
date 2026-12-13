"""Rich stream fields, immutable cache reads and managed-file version boundaries."""
import hashlib,os,sqlite3,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang import media_metadata as metadata

class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='media-metadata-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'managed';self.root.mkdir();self.path=self.root/'synthetic.mp4';self.path.write_bytes(b'synthetic original media bytes')
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);metadata.install(self.db)
    def probe(self):return {'format':{'format_name':'mov,mp4,m4a','duration':'12.5','bit_rate':'4000000'},'streams':[
        {'index':0,'codec_type':'video','codec_name':'h264','codec_tag_string':'avc1','profile':'High','width':1920,'height':1080,'pix_fmt':'yuv420p','avg_frame_rate':'30000/1001','side_data_list':[{'rotation':-90}]},
        {'index':1,'codec_type':'audio','codec_name':'aac','profile':'LC','sample_rate':'48000','channels':2,'channel_layout':'stereo','tags':{'language':'zh','title':'普通话'},'disposition':{'default':1}},
        {'index':2,'codec_type':'audio','codec_name':'dts','sample_rate':'48000','channels':6,'channel_layout':'5.1','tags':{'language':'en'}},
        {'index':3,'codec_type':'subtitle','codec_name':'ass','tags':{'language':'zh','title':'中文字幕'},'disposition':{'forced':1}}]}
    def version(self):
        with metadata.source_file(self.path,self.root) as source:return source['version']
    def test_normalizes_container_codecs_tracks_resolution_rates_and_rotation(self):
        value=metadata.normalize_probe(self.probe(),123)
        self.assertEqual(value['containers'],['mov','mp4','m4a']);self.assertEqual(value['size'],123);self.assertEqual(value['duration'],12.5)
        self.assertEqual(value['video'][0]['codec'],'h264');self.assertEqual(value['video'][0]['codec_tag'],'avc1');self.assertEqual(value['video'][0]['rotation'],270)
        self.assertAlmostEqual(value['video'][0]['frame_rate'],29.97002997);self.assertEqual(len(value['audio']),2)
        self.assertEqual(value['audio'][0]['sample_rate'],48000);self.assertEqual(value['audio'][1]['channels'],6);self.assertEqual(value['subtitles'][0]['language'],'zh')
    def test_unknown_and_actual_zero_and_invalid_numbers_remain_distinct(self):
        probe=self.probe();probe['format']['duration']='0';probe['streams'][0]['avg_frame_rate']='0/0'
        value=metadata.normalize_probe(probe,0);self.assertEqual(value['duration'],0);self.assertEqual(value['size'],0);self.assertIsNone(value['video'][0]['frame_rate'])
        probe['format'].pop('duration');value=metadata.normalize_probe(probe,10);self.assertIsNone(value['duration'])
        for value in ['nan','inf','-1',True,None]:self.assertIsNone(metadata.number(value))
        self.assertIsNone(metadata.frame_rate('1/2/3'))
    def test_attached_cover_is_not_mistaken_for_playable_video(self):
        probe={'streams':[{'index':0,'codec_type':'video','codec_name':'mjpeg','disposition':{'attached_pic':1}},{'index':1,'codec_type':'audio','codec_name':'mp3'}]}
        value=metadata.normalize_probe(probe,20);self.assertEqual(value['video'],[]);self.assertTrue(value['cover_art']);self.assertEqual(value['audio'][0]['codec'],'mp3')
        with self.assertRaises(metadata.MediaMetadataError):metadata.normalize_probe({'streams':[]},20)
    def test_duplicate_or_unbounded_tracks_are_rejected(self):
        probe=self.probe();probe['streams'][1]['index']=0
        with self.assertRaisesRegex(metadata.MediaMetadataError,'invalid_track_index'):metadata.normalize_probe(probe,20)
        with self.assertRaisesRegex(metadata.MediaMetadataError,'too_many_tracks'):metadata.normalize_probe({'streams':[{}]*129},20)
    def test_cache_keeps_original_hash_and_rejects_same_mtime_rewrite(self):
        original=hashlib.sha256(self.path.read_bytes()).hexdigest();version=self.version();metadata.publish(self.db,self.path,version,self.probe(),self.root)
        value=metadata.cached(self.db,self.path,self.root);self.assertEqual(value['file_version'],version);self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),original)
        before=self.path.stat();self.path.write_bytes(b'x'*before.st_size);os.utime(self.path,ns=(before.st_atime_ns,before.st_mtime_ns))
        self.assertNotEqual(self.version(),version);self.assertIsNone(metadata.cached(self.db,self.path,self.root))
        with self.assertRaisesRegex(metadata.MediaMetadataError,'source_changed'):metadata.publish(self.db,self.path,version,self.probe(),self.root)
    def test_changed_during_normalization_is_not_published(self):
        version=self.version();original=metadata.normalize_probe
        def change(*args):
            value=original(*args);self.path.write_bytes(b'new contents');return value
        with patch.object(metadata,'normalize_probe',change):
            with self.assertRaisesRegex(metadata.MediaMetadataError,'source_changed'):metadata.publish(self.db,self.path,version,self.probe(),self.root)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM media_metadata_cache').fetchone()[0],0)
    def test_symlink_escape_and_replaced_directory_are_denied(self):
        outside=Path(self.temp.name)/'outside';outside.mkdir();(outside/'private.mp4').write_bytes(b'not authorized')
        link=self.root/'link.mp4';link.symlink_to(outside/'private.mp4')
        with self.assertRaisesRegex(metadata.MediaMetadataError,'outside_managed_media|symlink_not_allowed'):
            with metadata.source_file(link,self.root):self.fail('must not open outside')
        nested=self.root/'nested';nested.mkdir();(nested/'private.mp4').write_bytes(b'authorized')
        original=os.open;swapped=False
        def swap(path,flags,*args,**kwargs):
            nonlocal swapped
            if path=='nested' and not swapped:
                swapped=True;nested.rename(self.root/'previous');nested.symlink_to(outside,target_is_directory=True)
            return original(path,flags,*args,**kwargs)
        with patch.object(metadata.os,'open',swap):
            with self.assertRaises(metadata.MediaMetadataError):
                with metadata.source_file(nested/'private.mp4',self.root):self.fail('directory replacement must fail closed')
    def test_file_descriptor_closes_and_cache_read_never_invokes_probe(self):
        with metadata.source_file(self.path,self.root) as source:fd=source['fd'];os.fstat(fd)
        with self.assertRaises(OSError):os.fstat(fd)
        version=self.version();metadata.publish(self.db,self.path,version,self.probe(),self.root)
        with patch.object(metadata,'normalize_probe',side_effect=AssertionError('foreground probing')):self.assertEqual(metadata.cached(self.db,self.path,self.root)['schema'],1)

    def test_symlinks_inside_managed_root_cannot_redirect_to_another_file(self):
        link=self.root/'another.mp4';link.symlink_to(self.path)
        with self.assertRaises(metadata.MediaMetadataError):
            with metadata.source_file(link,self.root):self.fail('must not follow internal link')
        directory=self.root/'linked-dir';directory.symlink_to(self.root,target_is_directory=True)
        with self.assertRaises(metadata.MediaMetadataError):
            with metadata.source_file(directory/self.path.name,self.root):self.fail('must not follow linked directory')

    def test_configured_root_alias_remains_supported_without_following_child_links(self):
        alias=Path(self.temp.name)/'configured';alias.symlink_to(self.root,target_is_directory=True)
        with metadata.source_file(alias/self.path.name,alias) as source:
            self.assertEqual(source['path'],str(self.path.resolve()));self.assertEqual(source['version'],self.version())

if __name__=='__main__':unittest.main(verbosity=2)
