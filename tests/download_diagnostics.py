"""Credential removal at both error-card and persistent-log boundaries."""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shiguang import diagnostics,download,pipeline

class DiagnosticsTests(unittest.TestCase):
    def test_internal_downloader_logger_redacts_before_writing(self):
        logger=diagnostics.DownloadLogger()
        with self.assertLogs('shiguang.download',level='WARNING') as logs:
            logger.warning('HTTP 503 /a.m3u8?auth_key=SECRET_A')
            logger.error('HTTP 403 socks5h://u:SECRET_B@proxy.test:1080')
        self.assertNotIn('SECRET_',str(logs.output))
        self.assertIn('503',str(logs.output))

    def test_fragment_cap_applies_even_when_download_options_request_more(self):
        for cap in (2,4,8):
            with patch.dict(os.environ,DOWNLOAD_FRAGMENT_LIMIT=str(cap)):
                options=download.ytdlp_opts(1,Path('/tmp/unused'),{'concurrent_fragment_downloads':100})
                self.assertEqual(options['concurrent_fragment_downloads'],cap)
                self.assertIsInstance(options['logger'],diagnostics.DownloadLogger)
                self.assertEqual(download.fragment_limit(2),2)

    def test_partial_full_encoded_and_header_credentials(self):
        cases=[
            'HTTP 503 https://cdn.test/private.m3u8?auth_key=SECRET_A',
            'HTTP 503 /private.m3u8?auth_key=SECRET_A&sign=SECRET_B',
            "HTTP 503 'private.m3u8%3Fauth_key%3DSECRET_A%26token%3DSECRET_B'",
            'HTTP 503 socks5h://bob:SECRET_A@proxy.test:1080',
            'HTTP 503 auth_key=SECRET_A; token=SECRET_B',
            'HTTP 503 {"signature": "SECRET_A", "password": "SECRET_B"}',
            'HTTP 503\nAuthorization: Bearer SECRET_A\nCookie: session=SECRET_B',
            'HTTP 503 magnet:?xt=urn:btih:SECRET_A',
        ]
        for value in cases:
            with self.subTest(value=value):
                for cleaned in (diagnostics.redact(value),download.failure_detail(value)):
                    self.assertNotIn('SECRET_',cleaned)
                    self.assertIn('503',cleaned)

    def test_job_retry_classification_uses_raw_exception_but_persists_sanitized(self):
        error=RuntimeError('HTTP Error 503 /a.m3u8?auth_key=SECRET_A')
        out=io.StringIO()
        with patch.object(pipeline,'process',side_effect=error),patch.object(pipeline,'q',return_value={'attempts':0}), \
             patch.object(pipeline,'_commit_job_failure',return_value=False) as commit, \
             patch.object(pipeline,'finish_links'),patch.object(pipeline,'ring'),patch.object(pipeline.telegram,'notify'), \
             patch.object(pipeline,'LLM_API_KEY',''),patch.object(pipeline.time,'time',return_value=1000), \
             contextlib.redirect_stderr(out),contextlib.redirect_stdout(out):
            pipeline.run_job(1)
        self.assertEqual(commit.call_args.kwargs['retry_at'],1060)
        self.assertIn('503',commit.call_args.kwargs['error'])
        self.assertNotIn('SECRET_A',commit.call_args.kwargs['error'])
        self.assertNotIn('SECRET_A',out.getvalue())
        self.assertIn('RuntimeError',out.getvalue())

if __name__=='__main__':unittest.main()
