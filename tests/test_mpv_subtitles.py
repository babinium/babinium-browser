"""Checks for automatic-caption cleanup and language choice without network access."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    'bb_mpv_subtitles', Path(__file__).resolve().parents[1] / 'scripts/mpv-yt-dlp.py')
subtitles = importlib.util.module_from_spec(spec)
spec.loader.exec_module(subtitles)

ROLLING = '''1
00:00:00,000 --> 00:00:03,000
primera línea

2
00:00:02,000 --> 00:00:04,000
primera línea
segunda línea

3
00:00:04,000 --> 00:00:06,000
tercera línea
segunda línea
'''


class SubtitleTests(unittest.TestCase):
    def test_automatic_srt_removes_old_lines_and_truncates_overlaps(self):
        result = subtitles.clean_automatic_srt(ROLLING)
        self.assertEqual(result, '''WEBVTT

00:00:00.000 --> 00:00:02.000
primera línea

00:00:02.000 --> 00:00:04.000
segunda línea

00:00:04.000 --> 00:00:06.000
tercera línea
''')

    def test_invalid_subtitles_keep_the_original_track(self):
        track = {'ext': 'srt', 'data': 'no es un subtítulo válido'}
        self.assertIs(subtitles.clean_automatic_track(track, {}), track)

    def test_automatic_spanish_is_preferred_over_manual_other_language(self):
        info = {'subtitles': {'en': [{'ext': 'srt', 'data': 'English'}]},
                'automatic_captions': {'es': [{'ext': 'srt', 'data': ROLLING}]}}
        result = subtitles.select_subtitle(info)
        self.assertEqual(set(result), {'es'})
        self.assertEqual(result['es']['ext'], 'vtt')
        self.assertTrue(result['es']['data'].startswith('WEBVTT\n\n'))

    def test_manual_spanish_is_not_rewritten(self):
        track = {'ext': 'srt', 'data': ROLLING}
        info = {'subtitles': {'es': [track]},
                'automatic_captions': {'es': [{'ext': 'srt', 'data': ROLLING}]}}
        self.assertIs(subtitles.select_subtitle(info)['es'], track)

    def test_live_stream_keeps_the_original_automatic_track(self):
        track = {'ext': 'srt', 'data': ROLLING}
        info = {'is_live': True, 'automatic_captions': {'es': [track]}}
        with patch.object(subtitles, 'clean_automatic_track', side_effect=AssertionError('live')):
            self.assertIs(subtitles.select_subtitle(info)['es'], track)

    def test_fallback_language_when_spanish_is_absent(self):
        track = {'ext': 'srt', 'data': 'English'}
        self.assertIs(subtitles.select_subtitle({'subtitles': {'en': [track]}})['en'], track)

    def test_fixes_mislabeled_combined_format_on_original_spanish_video(self):
        fmt18 = {'format_id': '18', 'vcodec': 'avc1.42001E', 'acodec': 'mp4a.40.2',
                 'height': 360, 'ext': 'mp4', 'language': 'ar',
                 'url': 'https://rr4.googlevideo.com/videoplayback?itag=18&c=ANDROID'}
        info = {'language': 'es-US', 'format_id': '134+251-3',
                'requested_formats': [{'format_id': '134'}, {'format_id': '251-3'}],
                'formats': [fmt18]}
        self.assertTrue(subtitles.fix_original_spanish_combined_formats(info, prefer_combined_360=True))
        self.assertEqual(fmt18['language'], 'es-US')
        self.assertEqual(info['format_id'], '18')
        self.assertEqual(info['url'], fmt18['url'])
        self.assertNotIn('requested_formats', info)

    def test_keeps_combined_format_untouched_on_non_spanish_video(self):
        fmt18 = {'format_id': '18', 'vcodec': 'avc1.42001E', 'acodec': 'mp4a.40.2',
                 'language': 'en', 'url': 'https://rr4.googlevideo.com/videoplayback?itag=18&c=ANDROID'}
        info = {'language': 'en', 'formats': [fmt18]}
        self.assertFalse(subtitles.fix_original_spanish_combined_formats(info))
        self.assertEqual(fmt18['language'], 'en')

    def test_portuguese_original_with_spanish_dub_stays_on_dubbed_stream(self):
        # The root language reflects the selected Spanish dub, not the original.
        fmt18 = {'format_id': '18', 'vcodec': 'avc1.42001E', 'acodec': 'mp4a.40.2',
                 'height': 360, 'language': 'en',
                 'url': 'https://rr4.googlevideo.com/videoplayback?itag=18&c=ANDROID'}
        original = {'format_id': '251-2', 'vcodec': 'none', 'acodec': 'opus',
                    'language': 'pt-BR', 'format_note': 'Portuguese (BR) original (default), medium'}
        spanish = {'format_id': '251-1', 'vcodec': 'none', 'acodec': 'opus',
                   'language': 'es-US', 'format_note': 'Spanish (US), medium'}
        info = {'language': 'es-US', 'format_id': '134+251-1',
                'requested_formats': [{'format_id': '134'}, {'format_id': '251-1'}],
                'formats': [fmt18, original, spanish]}
        self.assertFalse(subtitles.fix_original_spanish_combined_formats(info, prefer_combined_360=True))
        self.assertEqual(info['format_id'], '134+251-1')
        self.assertEqual(fmt18['language'], 'en')

    def test_spanish_original_with_mislabeled_combined_uses_fast_stream(self):
        fmt18 = {'format_id': '18', 'vcodec': 'avc1.42001E', 'acodec': 'mp4a.40.2',
                 'height': 360, 'language': 'ar', 'ext': 'mp4',
                 'url': 'https://rr4.googlevideo.com/videoplayback?itag=18&c=ANDROID'}
        original = {'format_id': '251-3', 'vcodec': 'none', 'acodec': 'opus',
                    'language': 'es-US', 'format_note': 'es-US - original (original)'}
        info = {'language': 'ar', 'format_id': '134+251-3',
                'requested_formats': [{'format_id': '134'}, {'format_id': '251-3'}],
                'formats': [fmt18, original]}
        self.assertTrue(subtitles.fix_original_spanish_combined_formats(info, prefer_combined_360=True))
        self.assertEqual(info['format_id'], '18')

    def test_collect_and_apply_proxy_urls_for_googlevideo_vod(self):
        info = {
            'is_live': False,
            'requested_formats': [
                {'url': 'https://rr2---sn.googlevideo.com/videoplayback?itag=134', 'protocol': 'https', 'filesize': 1234},
                {'url': 'https://rr2---sn.googlevideo.com/videoplayback?itag=251', 'protocol': 'https', 'filesize': 567},
            ],
        }
        targets = subtitles.collect_proxy_targets(info)
        self.assertEqual(set(targets), {'s0', 's1'})
        subtitles.apply_proxy_urls(info, 'http://127.0.0.1:43210/tok')
        self.assertEqual(info['requested_formats'][0]['url'], 'http://127.0.0.1:43210/tok/s0')
        self.assertEqual(info['requested_formats'][1]['url'], 'http://127.0.0.1:43210/tok/s1')

    def test_skips_proxy_for_live_and_manifest_streams(self):
        live = {'is_live': True, 'url': 'https://rr2---sn.googlevideo.com/videoplayback?itag=94'}
        manifest = {'is_live': False, 'url': 'https://manifest.googlevideo.com/api/manifest/hls_playlist/123.m3u8', 'protocol': 'm3u8_native'}
        self.assertEqual(subtitles.collect_proxy_targets(live), {})
        self.assertEqual(subtitles.collect_proxy_targets(manifest), {})

    def test_fetch_chunk_splits_on_403_and_succeeds(self):
        from urllib.error import HTTPError
        target = {'url': 'https://rr1.googlevideo.com/videoplayback', 'headers': {}, 'size': None}
        calls = []
        def fake_fetch(t, start, end):
            calls.append((start, end))
            if (end - start + 1) > 512 * 1024:
                raise HTTPError(t['url'], 403, 'Forbidden', {}, None)
            return b'x' * (end - start + 1), 1024 * 1024
        with patch.object(subtitles, '_fetch_exact', side_effect=fake_fetch), \
             patch.object(subtitles.time, 'sleep', return_value=None):
            data, total = subtitles._fetch_chunk(target, 0, 1024 * 1024 - 1)
        self.assertEqual(len(data), 1024 * 1024)
        self.assertEqual(total, 1024 * 1024)
        self.assertEqual(calls[0], (0, 1024 * 1024 - 1))
        self.assertEqual(calls[1], (0, 512 * 1024 - 1))
        self.assertEqual(calls[2], (512 * 1024, 1024 * 1024 - 1))

    def test_fetch_chunk_refreshes_url_on_403(self):
        from urllib.error import HTTPError
        target = {'url': 'https://rr1.googlevideo.com/stale', 'headers': {}, 'size': None}
        seen = []
        def fake_fetch(t, start, end):
            seen.append(t['url'])
            if 'stale' in t['url']:
                raise HTTPError(t['url'], 403, 'Forbidden', {}, None)
            return b'ok', 2
        def fake_refresh(failed_url):
            self.assertEqual(failed_url, 'https://rr1.googlevideo.com/stale')
            target['url'] = 'https://rr1.googlevideo.com/fresh'
            return True
        with patch.object(subtitles, '_fetch_exact', side_effect=fake_fetch):
            data, total = subtitles._fetch_chunk(target, 0, 1, refresh_fn=fake_refresh)
        self.assertEqual(data, b'ok')
        self.assertEqual(total, 2)
        self.assertEqual(seen, ['https://rr1.googlevideo.com/stale', 'https://rr1.googlevideo.com/fresh'])


if __name__ == '__main__':
    unittest.main()
