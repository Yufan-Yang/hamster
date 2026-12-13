"""Actual yt-dlp cookie saves must be isolated across concurrent download contexts."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from pathlib import Path
import hashlib,os,sys,tempfile,threading,unittest
import yt_dlp
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang.cookie_store import cookie_snapshot

COOKIE='# Netscape HTTP Cookie File\n.example.test\tTRUE\t/\tFALSE\t2147483647\tSESSION\tsynthetic\n'

class CookieStore(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.source=Path(self.temp.name)/'shared.txt';self.source.write_text(COOKIE)
        self.opts={'cookiefile':str(self.source),'quiet':True,'no_warnings':True}

    def test_real_jar_updates_do_not_change_shared_store(self):
        before=self.source.stat().st_mtime_ns
        with cookie_snapshot(self.opts,self.source) as options:
            private=Path(options['cookiefile']);self.assertNotEqual(private,self.source)
            self.assertEqual(os.stat(private).st_mode&0o777,0o600)
            with yt_dlp.YoutubeDL(options) as ydl:
                cookie=copy(next(iter(ydl.cookiejar)));self.assertEqual(cookie.value,'synthetic');cookie.value='updated';ydl.cookiejar.set_cookie(cookie)
            self.assertIn('updated',private.read_text())
        self.assertFalse(private.exists());self.assertEqual(self.source.read_text(),COOKIE)
        self.assertEqual(self.source.stat().st_mtime_ns,before);self.assertEqual(self.opts['cookiefile'],str(self.source))

    def test_four_parallel_writers_each_have_private_paths(self):
        barrier=threading.Barrier(4);before=hashlib.sha256(self.source.read_bytes()).hexdigest()
        def writer(index):
            with cookie_snapshot(self.opts,self.source) as options:
                with yt_dlp.YoutubeDL(options) as ydl:
                    cookie=copy(next(iter(ydl.cookiejar)));barrier.wait(timeout=20)
                    cookie.value='worker-'+str(index);ydl.cookiejar.set_cookie(cookie)
                path=options['cookiefile'];self.assertIn('worker-'+str(index),Path(path).read_text())
                return path
        with ThreadPoolExecutor(max_workers=4) as pool:paths=list(pool.map(writer,range(4)))
        self.assertEqual(len(set(paths)),4);self.assertTrue(all(not Path(p).exists() for p in paths))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(),before)

    def test_new_login_is_not_overwritten_by_old_snapshot(self):
        with cookie_snapshot(self.opts,self.source) as old:
            with yt_dlp.YoutubeDL(old) as ydl:
                self.assertEqual(next(iter(ydl.cookiejar)).value,'synthetic')
                replacement=self.source.with_suffix('.new');replacement.write_text(COOKIE.replace('synthetic','new-login'));os.replace(replacement,self.source)
            with cookie_snapshot(self.opts,self.source) as fresh:
                with yt_dlp.YoutubeDL(fresh) as ydl:self.assertEqual(next(iter(ydl.cookiejar)).value,'new-login')
        self.assertIn('new-login',self.source.read_text())

    def test_cleanup_when_download_raises(self):
        with self.assertRaises(RuntimeError):
            with cookie_snapshot(self.opts,self.source) as options:
                private=Path(options['cookiefile']);raise RuntimeError('synthetic cancellation')
        self.assertFalse(private.exists());self.assertEqual(self.source.read_text(),COOKIE)

    def test_invalid_login_file_has_an_actionable_error(self):
        from shiguang.download import terminal_download_reason
        reason=terminal_download_reason("'/synthetic/cookies.txt' does not look like a Netscape format cookies file")
        self.assertEqual(reason,'登录 Cookie 文件无效，请重新登录后重试。')

    def test_private_browser_context_and_no_cookie_are_unchanged(self):
        browser=Path(self.temp.name)/'browser.txt';browser.write_text(COOKIE)
        opts={'cookiefile':str(browser)}
        with cookie_snapshot(opts,self.source) as result:self.assertIs(result,opts)
        self.assertTrue(browser.exists())
        for opts in ({},{'cookiefile':None}):
            with cookie_snapshot(opts,self.source) as result:self.assertIs(result,opts)

if __name__=='__main__':unittest.main()
