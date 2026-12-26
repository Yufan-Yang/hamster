"""Player subtitle regressions on synthetic tracks, without reading any media or database."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from flask import g
from werkzeug.exceptions import RequestEntityTooLarge

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shiguang import library, media_access, web  # noqa: E402


class SubtitleTracks(unittest.TestCase):
    def track(self, zh, other=None):
        files = {"demo.zh.srt": zh, "demo.en.vtt": other}
        media = {"path": "demo.mp4", "subs": list(files), "_access": {"share": True}}
        with web.app.test_request_context("/"), patch.object(library, "job_media", return_value=media), \
                patch.object(media_access, "text", side_effect=lambda path, entry: files[path]), \
                patch.object(media_access, "finish", side_effect=lambda response, entry: response) as finish:
            g.user, g.external = None, True
            response = web.subs(1, 0, 0) if other is None else web.subs_bilingual(1, 0)
            finish.assert_called_once_with(response, media["_access"])
            self.assertEqual(response.mimetype, "text/vtt")
            return response.get_data(as_text=True)

    def test_short_srt_clock_carry_and_payload(self):
        text = ("\ufeff1\r\n00:09,5-->00:59,9996 align:start\r\n<i>00:00:10,000</i>\r\n\r\n"
                "2\r\n00:59:59.9999 --> 1:00:01,02\r\n时间 00:00:10,001")
        self.assertEqual(self.track(text),
                         "WEBVTT\n\n1\n00:00:09.500 --> 00:01:00.000 align:start\n<i>00:00:10,000</i>\n\n"
                         "2\n01:00:00.000 --> 01:00:01.020\n时间 00:00:10,001")

    def test_native_vtt_preserves_metadata_and_inline_timing(self):
        vtt = ("WEBVTT track\r\n\r\nNOTE 00:00:10,000\r\n\r\n"
               "id\r\n00:20.000 --> 00:23.500 line:90%\r\n<v 张三>好<00:21.000>的</v>")
        self.assertEqual(self.track(vtt), vtt)
        self.assertEqual(self.track("\ufeff" + vtt), vtt)

    def test_short_cue_inside_long_cue_is_not_early(self):
        text = self.track("1\n00:00:00,000 --> 00:00:10,000\n中文",
                          "WEBVTT\n\n00:07.000 --> 00:08.000\nEnglish")
        self.assertEqual(text, "WEBVTT\n\n00:00:00.000 --> 00:00:07.000\n中文\n\n"
                               "00:00:07.000 --> 00:00:08.000\n中文\nEnglish\n\n"
                               "00:00:08.000 --> 00:00:10.000\n中文\n\n")

    def test_equal_halves_and_other_only_intervals_are_retained(self):
        text = self.track("00:01,0 --> 00:06,0\n甲\n\n00:06,0 --> 00:11,0\n乙",
                          "00:00.0 --> 00:01.0\nBefore\n\n00:01.0 --> 00:11.0\nBoth\n\n"
                          "00:11.0 --> 00:12.0\nAfter")
        self.assertEqual(text, "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nBefore\n\n"
                               "00:00:01.000 --> 00:00:06.000\n甲\nBoth\n\n"
                               "00:00:06.000 --> 00:00:11.000\n乙\nBoth\n\n"
                               "00:00:11.000 --> 00:00:12.000\nAfter\n\n")

    def test_equal_start_unequal_ends_and_silence(self):
        text = self.track("00:01,0 --> 00:02,0\n是\n\n00:15,0 --> 00:16,0\n是",
                          "00:01.0 --> 00:03.0\nYes\n\n00:15.0 --> 00:16.0\nYes")
        self.assertEqual(text, "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n是\nYes\n\n"
                               "00:00:02.000 --> 00:00:03.000\nYes\n\n"
                               "00:00:15.000 --> 00:00:16.000\n是\nYes\n\n")

    def test_boundaries_round_once_and_do_not_create_empty_cues(self):
        text = web._bilingual_webvtt([(59.9996, 60.0004, "too short"), (60.0004, 61, "甲")],
                                     [(59.9997, 61.0004, "A")]).decode()
        self.assertEqual(text, "WEBVTT\n\n00:01:00.000 --> 00:01:01.000\n甲\nA\n\n")

    def test_many_short_lines_and_no_markup_in_generated_track(self):
        other = [(i, i + 1, str(i)) for i in range(8)]
        text = web._bilingual_webvtt([(0, 8, "<b> &amp; -->")], other).decode()
        self.assertEqual(text.count(" --> "), 8)
        for i in range(8):
            self.assertIn(f"\n&lt;b&gt; &amp; --&gt;\n{i}\n\n", text)

    def test_expansion_is_bounded(self):
        with patch.object(web, "_BILINGUAL_MAX_BYTES", 4096), self.assertRaises(RequestEntityTooLarge):
            web._bilingual_webvtt([(0, 100, "x" * 1024)], [(i, i + 1, "y") for i in range(100)])


if __name__ == "__main__":
    unittest.main()
