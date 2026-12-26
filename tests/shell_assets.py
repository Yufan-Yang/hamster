"""Real shell routes with a temporary database. No access to the production server."""
import gzip
import re
import unittest
from unittest.mock import patch

import crawl_home_search as fixtures
from shiguang import web


class ShellAssets(unittest.TestCase):
    setUp = fixtures.HomeSearchTests.setUp
    client = fixtures.HomeSearchTests.client
    collection = fixtures.HomeSearchTests.collection

    def test_page_is_unchanged_and_local_styles_preserve_the_cascade(self):
        self.assertEqual(self.alice.get('/').data, (web.HERE / 'index.html').read_bytes())
        root = web.HERE / 'static'
        source = (root / 'sections.css').read_bytes()
        names = re.findall(rb'@import "/static/([\w-]+\.css)\?', source)
        self.assertTrue(names)
        self.assertEqual(len(set(names)), len(names))
        css = self.alice.get('/static/sections.css?v=1').data
        self.assertNotIn(b'@import', css)
        for name in names:
            sheet = (root / name.decode()).read_bytes()
            self.assertIn(sheet, css)
            css = css.split(sheet, 1)[1]

    def test_static_encoding_validators_range_and_head(self):
        for url in ('/static/main_search.js?v=2', '/static/sections.css?v=1', '/static/pdfjs/pdf.min.mjs?v=1'):
            plain = self.alice.get(url, headers={'Accept-Encoding': 'gzip;q=0, identity'})
            self.assertNotIn('Content-Encoding', plain.headers)
            encoded = self.alice.get(url, headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(encoded.headers['Content-Encoding'], 'gzip')
            self.assertIn('Accept-Encoding', encoded.vary)
            self.assertGreater(encoded.cache_control.max_age, 0)
            self.assertLess(len(encoded.data), len(plain.data))
            self.assertEqual(gzip.decompress(encoded.data), plain.data)
            self.assertNotEqual(plain.get_etag(), encoded.get_etag())
            validate = {'Accept-Encoding':'gzip', 'If-None-Match':encoded.headers['ETag']}
            self.assertEqual(self.alice.get(url, headers=validate).status_code, 304)
            head = self.alice.head(url, headers={'Accept-Encoding':'gzip'})
            self.assertEqual(head.content_length, len(encoded.data))
            self.assertFalse(head.data)
            part = self.alice.get(url, headers={'Accept-Encoding':'gzip', 'Range':'bytes=2-9'})
            self.assertEqual(part.status_code, 206)
            self.assertEqual(part.data, plain.data[2:10])
        self.assertEqual(self.alice.get('/static/main_search.js').cache_control.max_age, 0)

    def test_manifest_only_inlines_local_styles_and_tracks_replacements(self):
        root = self.path / 'static'
        root.mkdir()
        local = root / 'example.css'
        local.write_text('body{color:red}')
        (self.path / 'outside.css').write_text('/* outside */')
        manifest = root / 'sections.css'
        entry = '@import "/static/example.css?v=1";'

        def unavailable():
            response = self.alice.get('/static/sections.css?v=1', headers={'Accept-Encoding':'gzip'})
            self.assertEqual(response.status_code, 503)
            self.assertTrue(response.cache_control.no_store)
            self.assertFalse(response.data)

        with patch.object(web, 'HERE', self.path):
            unavailable()
            for invalid in ('', '/* no sheets */', entry + '\n@import "/static/../outside.css?v=1";',
                            '@import url("https://example.invalid/remote.css");', entry + '\n' + entry,
                            '@import "/static/sections.css?v=1";', '@import "/static/missing.css?v=1";'):
                with self.subTest(manifest=invalid):
                    manifest.write_text(invalid)
                    unavailable()
            manifest.write_text(entry)
            first = self.alice.get('/static/sections.css')
            self.assertIn(b'color:red', first.data)
            self.assertNotIn(b'/* outside */', first.data)
            local.write_text('body{color:green}')
            second = self.alice.get('/static/sections.css', headers={'If-None-Match':first.headers['ETag']})
            self.assertIn(b'color:green', second.data)
            local.write_text('@IMPORT "/static/extra.css";')
            unavailable()
            local.write_text('')
            unavailable()
            local.unlink()
            unavailable()
            local.symlink_to(self.path / 'outside.css')
            unavailable()
            self.assertEqual(self.alice.get('/static/example.css').status_code, 404)


if __name__ == '__main__':
    unittest.main()
