import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import app as app_mod
import config
import db as db_mod
from services import audio as audio_svc
from services.http_client import SafeDiskCache


class TestAppRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_db = Path(self.tmpdir.name) / 'test.db'
        self.tmp_cache = SafeDiskCache(Path(self.tmpdir.name) / 'cache')

        self.db_patch = patch.object(db_mod, 'DB_PATH', self.tmp_db)
        self.cfg_db_patch = patch.object(config, 'DB_PATH', self.tmp_db)
        self.app_db_patch = patch.object(app_mod, 'DB_PATH', self.tmp_db)
        self.cache_patch = patch('services.http_client._cache', self.tmp_cache)

        self.db_patch.start()
        self.cfg_db_patch.start()
        self.app_db_patch.start()
        self.cache_patch.start()

        db_mod.init_db(self.tmp_db)
        # Pre-populate surah 1 for hafs and warsh so /api/surah/1?qiraat=hafs,warsh needs no network
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.executemany(
                'INSERT OR IGNORE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                [
                    (1, 1, 'hafs', 'بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ'),
                    (1, 4, 'hafs', 'مَـٰلِكِ يَوْمِ ٱلدِّينِ'),
                    (1, 1, 'warsh', 'بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ'),
                    (1, 4, 'warsh', 'مَلِكِ يَوْمِ الدِّينِ'),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        self.client = app_mod.app.test_client()

    def tearDown(self):
        self.tmp_cache.close()
        self.cache_patch.stop()
        self.app_db_patch.stop()
        self.cfg_db_patch.stop()
        self.db_patch.stop()
        self.tmpdir.cleanup()

    def test_pages_return_200(self):
        for route in ('/', '/readings', '/translations', '/intro', '/feedback'):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, f'{route} failed')

    def test_qiraat_endpoint_has_all_20_riwayat(self):
        resp = self.client.get('/api/qiraat')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(data), 20)
        keys = [q['key'] for q in data]
        self.assertEqual(len(set(keys)), 20)
        for expected in ('hafs', 'warsh', 'qaloon', 'hisham', 'ibn_dhakwan', 'douri_kisai', 'ibn_jammaz', 'rawh', 'idris'):
            self.assertIn(expected, keys)
        by_key = {q['key']: q for q in data}
        self.assertEqual(by_key['hafs']['source'], 'kfgqpc')
        self.assertEqual(by_key['hafs']['textId'], 'hafs')
        self.assertEqual(by_key['hafs']['textTier'], 'kfgqpc_full')
        self.assertIn('hafs18', by_key['hafs']['fontFamily'])
        for q in data:
            if q['textTier'] == 'annotated_hafs':
                self.assertIn('hafs18', q['fontFamily'])

    def test_imams_endpoint(self):
        resp = self.client.get('/api/imams')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(data), 10)

    def test_surahs_endpoint_returns_114_surahs_6236_ayahs(self):
        resp = self.client.get('/api/surahs')
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        surahs = payload.get('data', [])
        self.assertEqual(len(surahs), 114)
        self.assertEqual([s['number'] for s in surahs], list(range(1, 115)))
        self.assertEqual(sum(s['numberOfAyahs'] for s in surahs), 6236)

    def test_no_emojis_in_templates_or_static_js(self):
        emoji_re = re.compile(r'[\U0001F300-\U0001FAFF\u2600-\u27BF\u25B6\u23F8\u2715\u2630\u21A9\u2709\u261D\uFE0F]')
        root = Path(config.BASE_DIR)
        files = list((root / 'templates').glob('*.html')) + list((root / 'static').glob('*.js'))
        self.assertTrue(len(files) >= 8)
        for path in files:
            text = path.read_text(encoding='utf-8')
            match = emoji_re.search(text)
            if match is not None:
                self.fail(f'Found emoji {match.group(0)!r} in {path}')

    def test_js_files_wrapped_in_iife_no_global_redeclaration(self):
        root = Path(config.BASE_DIR) / 'static'
        for name in ('common.js', 'script.js', 'translations.js'):
            text = (root / name).read_text(encoding='utf-8').strip()
            self.assertIn('(function () {', text, f'{name} must be wrapped in an IIFE')
            self.assertTrue(text.endswith('})();'), f'{name} must end with IIFE invocation')

    def test_readings_and_translations_ssr_surah_list(self):
        for route in ('/readings', '/translations'):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertNotIn('جاري تحميل الفهرس...', html)
            self.assertIn('id="initial-surahs"', html)
            self.assertIn('data-surah="114"', html)
        readings_html = self.client.get('/readings').get_data(as_text=True)
        self.assertIn('الروايات الثماني المتوفرة رقمياً تعرض نصها العثماني الكامل', readings_html)

    def test_get_surah_with_variants_and_count_notes(self):
        resp = self.client.get('/api/surah/1?qiraat=hafs,warsh,ibn_dhakwan')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertIn('hafs', body['data'])
        self.assertIn('warsh', body['data'])
        self.assertIn('ibn_dhakwan', body['data'])
        self.assertEqual(body['data']['hafs']['text_tier'], 'kfgqpc_full')
        self.assertIn('hafs18', body['data']['hafs']['font_family'])
        self.assertEqual(body['data']['warsh']['text_tier'], 'kfgqpc_full')
        self.assertEqual(body['data']['ibn_dhakwan']['ayahs'][0]['text'], 'بسم الله الرحمن الرحيم (لا تعد آية في هذه القراءة)')
        self.assertTrue(body['data']['ibn_dhakwan']['ayahs'][0]['skip_diff'])
        self.assertIsNone(body['data']['ibn_dhakwan']['ayahs'][0]['audio_ayah'])
        self.assertIn('1', body['data']['warsh']['count_notes'])
        self.assertIn('4', body['data']['hafs']['variants'])

    def test_parse_qiraat_notes_pages_handles_arabic_digits_and_riwayat(self):
        from services.qiraat import parse_qiraat_notes_pages
        notes = {'pages': [{'page': 1, 'farsh': ['٤ - (مَالِكِ): قرأ عاصم والكسائي بألف وقرأ ابن عامر وحمزة بحذفها.'], 'usul': []}]}
        pages = {'pages': [{'page': 1, 'verses': [{'chapter': 1, 'number': 4, 'text': 'مَـٰلِكِ يَوْمِ ٱلدِّينِ'}]}]}
        tuples = parse_qiraat_notes_pages(notes, pages)
        riwayat_matched = {t[2] for t in tuples}
        self.assertIn('hafs', riwayat_matched)
        self.assertIn('hisham', riwayat_matched)
        self.assertIn('khalaf_hamzah', riwayat_matched)

    def test_parse_qiraat_notes_pages_604_multi_surah_and_tatweel(self):
        from services.qiraat import parse_qiraat_notes_pages
        notes = {'pages': [{
            'page': 604,
            'farsh': [
                'سورة الإخلاص',
                '٤ـ (كفوا): حفص بضم الفاء وبالواو والباقون ويعقوب بالهمز.',
            ],
            'usul': [
                'سورةالناس',
                'امال دورى ابى عمرو الف(الناس) الخمسة.',
            ],
        }]}
        pages = {'pages': [{
            'page': 604,
            'verses': [
                {'chapter': 112, 'number': 1, 'text': 'قُلْ هُوَ اللَّهُ أَحَدٌ'},
                {'chapter': 112, 'number': 4, 'text': 'وَلَمْ يَكُن لَّهُ كُفُوًا أَحَدٌ'},
                {'chapter': 114, 'number': 1, 'text': 'قُلْ أَعُوذُ بِرَبِّ النَّاسِ'},
            ],
        }]}
        tuples = parse_qiraat_notes_pages(notes, pages)
        # Ayah 1 of 112 must have ZERO variants
        self.assertFalse(any(t[0] == 112 and t[1] == 1 for t in tuples))
        # كفوا must be on (112, 4) and mapped to '_all' because of والباقون
        self.assertTrue(any(t[0] == 112 and t[1] == 4 and t[2] == '_all' for t in tuples))
        # الناس must be on (114, 1) ONLY for douri
        nas_tuples = [t for t in tuples if t[0] == 114 and t[1] == 1]
        self.assertEqual({t[2] for t in nas_tuples}, {'douri'})

    def test_surah_112_strips_bom_and_prepended_basmala_and_fatiha_aligns(self):
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.executemany(
                'INSERT OR REPLACE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                [
                    (1, 1, 'hafs', '\ufeffبِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ'),
                    (1, 4, 'hafs', 'مَـٰلِكِ يَوْمِ ٱلدِّينِ'),
                    (1, 7, 'hafs', 'صِرَٰطَ ٱلَّذِينَ أَنْعَمْتَ عَلَيْهِمْ غَيْرِ ٱلْمَغْضُوبِ عَلَيْهِمْ وَلَا ٱلضَّآلِّينَ'),
                    (1, 1, 'warsh', 'اِ۬لْحَمْدُ لِلهِ رَبِّ اِ۬لْعَٰلَمِينَ'),
                    (1, 3, 'warsh', 'مَلِكِ يَوْمِ الدِّينِ'),
                    (1, 6, 'warsh', 'صِرَٰطَ ٱلَّذِينَ أَنْعَمْتَ عَلَيْهِمْ'),
                    (1, 7, 'warsh', 'غَيْرِ ٱلْمَغْضُوبِ عَلَيْهِمْ وَلَا ٱلضَّآلِّينَ'),
                    (112, 1, 'hafs', 'بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ قُلْ هُوَ ٱللَّهُ أَحَدٌ'),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        r1 = self.client.get('/api/surah/1?qiraat=hafs,warsh,hisham').get_json()['data']
        self.assertFalse(r1['hafs']['ayahs'][0]['text'].startswith('\ufeff'))
        self.assertFalse(r1['hafs']['ayahs'][0]['skip_diff'])
        self.assertEqual(r1['hafs']['ayahs'][0]['audio_ayah'], 1)

        self.assertEqual(r1['warsh']['ayahs'][0]['text'], 'بسم الله الرحمن الرحيم (لا تعد آية في هذه القراءة)')
        self.assertTrue(r1['warsh']['ayahs'][0]['skip_diff'])
        self.assertIsNone(r1['warsh']['ayahs'][0]['audio_ayah'])
        self.assertEqual(r1['warsh']['ayahs'][1]['audio_ayah'], 1)
        self.assertFalse(r1['warsh']['ayahs'][1]['skip_diff'])
        self.assertIn('مَلِكِ', r1['warsh']['ayahs'][3]['text'])
        self.assertEqual(r1['warsh']['ayahs'][6]['audio_ayah'], 6)
        self.assertEqual(r1['warsh']['ayahs'][6]['audio_ayah_extra'], 7)

        self.assertEqual(r1['hisham']['ayahs'][0]['text'], 'بسم الله الرحمن الرحيم (لا تعد آية في هذه القراءة)')
        self.assertTrue(r1['hisham']['ayahs'][0]['skip_diff'])
        self.assertIsNone(r1['hisham']['ayahs'][0]['audio_ayah'])
        self.assertEqual(r1['hisham']['ayahs'][1]['audio_ayah'], 1)
        self.assertEqual(r1['hisham']['ayahs'][6]['audio_ayah'], 6)
        self.assertEqual(r1['hisham']['ayahs'][6]['audio_ayah_extra'], 7)

        r112 = self.client.get('/api/surah/112?qiraat=hafs').get_json()['data']
        self.assertTrue(r112['hafs']['ayahs'][0]['text'].startswith('قُلْ هُوَ'))

    def test_curated_seed_json_has_valid_qiraat_keys(self):
        import json
        seed_path = Path(config.BASE_DIR) / 'data' / 'qiraat_variants_seed.json'
        rows = json.loads(seed_path.read_text(encoding='utf-8'))
        for row in rows:
            self.assertIn(row['qiraa'], config.QIRAAT_BY_KEY)

    def test_get_surah_invalid_id(self):
        self.assertEqual(self.client.get('/api/surah/0').status_code, 400)
        self.assertEqual(self.client.get('/api/surah/115').status_code, 400)

    def test_audio_proxy_ssrf_and_limits(self):
        self.assertEqual(self.client.get('/api/audio-proxy').status_code, 400)
        self.assertEqual(self.client.get('/api/audio-proxy?url=http://everyayah.com/data/a.mp3').status_code, 400)
        self.assertEqual(self.client.get('/api/audio-proxy?url=https://127.0.0.1/a.mp3').status_code, 400)
        self.assertEqual(self.client.get('/api/audio-proxy?url=https://evil.example.com/a.mp3').status_code, 400)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {'Content-Length': '4', 'Content-Type': 'audio/mpeg'}
        mock_resp.iter_content.return_value = [b'ID3\x03']
        with patch('services.http_client._proxy_http_session') as mock_sess:
            mock_sess.get.return_value = mock_resp
            with patch('app.get_proxy_http_session', return_value=mock_sess), \
                 patch('app.is_public_audio_host', return_value=True):
                resp = self.client.get('/api/audio-proxy?url=https://cdn.mp3quran.net/test/001.mp3')
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.data, b'ID3\x03')

        # Oversized Content-Length
        big_resp = MagicMock()
        big_resp.status_code = 200
        big_resp.headers = {'Content-Length': str(60 * 1024 * 1024)}
        with patch('app.get_proxy_http_session') as mock_get_sess, \
             patch('app.is_public_audio_host', return_value=True):
            mock_get_sess.return_value.get.return_value = big_resp
            resp = self.client.get('/api/audio-proxy?url=https://everyayah.com/data/x/001001.mp3')
            self.assertEqual(resp.status_code, 413)

    def test_responsive_markup_and_assets(self):
        for route in ('/', '/readings', '/translations', '/intro', '/feedback'):
            html = self.client.get(route).get_data(as_text=True)
            self.assertIn('viewport-fit=cover', html, f'{route} missing viewport-fit=cover')
            self.assertIn('href="/intro"', html, f'{route} missing /intro nav link')

        intro_html = self.client.get('/intro').get_data(as_text=True)
        for token in ('https://www.youtube.com/embed/EeFu2pcGobQ', 'https://www.youtube.com/watch?v=EeFu2pcGobQ', 'فيديو تعريفي', 'video-frame'):
            self.assertIn(token, intro_html, f'/intro missing {token}')

        feedback_html = self.client.get('/feedback').get_data(as_text=True)
        self.assertIn('https://github.com/mosakrm0/thetenqiraaat', feedback_html)

        for route in ('/readings', '/translations'):
            html = self.client.get(route).get_data(as_text=True)
            self.assertIn('id="sb-backdrop"', html, f'{route} missing drawer backdrop')

        root = Path(config.BASE_DIR) / 'static'
        css = (root / 'style.css').read_text(encoding='utf-8')
        for token in ('--cmp-cols', 'minmax(min(260px, 100%), 1fr)', '.sb-backdrop', '.video-frame', 'aspect-ratio: 16 / 9', 'pointer: coarse', '1024px', '900px', '768px', '480px', '360px'):
            self.assertIn(token, css, f'style.css missing responsive rule: {token}')

        common_js = (root / 'common.js').read_text(encoding='utf-8')
        for fn in ('initResponsiveShell', 'toggleSidebar', 'closeSidebarOnMobile', 'normalizeArabicSearch'):
            self.assertIn(fn, common_js, f'common.js missing {fn}')

    def test_security_headers_case_insensitive_qiraat_and_json_errors(self):
        for route in ('/', '/api/qiraat'):
            resp = self.client.get(route)
            self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')
            self.assertEqual(resp.headers.get('X-Frame-Options'), 'DENY')
            self.assertEqual(resp.headers.get('Referrer-Policy'), 'strict-origin-when-cross-origin')
            csp = resp.headers.get('Content-Security-Policy', '')
            self.assertIn("default-src 'self'", csp)
            self.assertIn("script-src 'self';", csp)

        # HSTS emitted when served over HTTPS
        https_resp = self.client.get('/', base_url='https://localhost')
        self.assertIn('max-age=31536000', https_resp.headers.get('Strict-Transport-Security', ''))

        # Zero inline event handlers in templates
        tpl_dir = Path(config.BASE_DIR) / 'templates'
        for tpl in tpl_dir.glob('*.html'):
            txt = tpl.read_text(encoding='utf-8')
            self.assertIsNone(re.search(r'\bon(?:click|change|input|focus)=', txt), f'Inline handler in {tpl}')

        # Case-insensitive qiraat param
        r_upper = self.client.get('/api/surah/1?qiraat=HAFS,Warsh')
        self.assertEqual(r_upper.status_code, 200)
        self.assertIn('hafs', r_upper.get_json()['data'])
        self.assertIn('warsh', r_upper.get_json()['data'])

        # Malformed reciter returns 400 JSON, not 500
        for bad in ('qf_public:abc', 'qdc_chapter:abc', 'mp3quran:abc', 'unknown:1'):
            r_rec = self.client.get(f'/api/audio/surah-map?qiraa=hafs&surah=1&reciter={bad}')
            self.assertEqual(r_rec.status_code, 400)
            self.assertFalse(r_rec.get_json()['available'])

        # Out-of-bounds ayah_id rejected on verse/audio endpoints
        self.assertEqual(self.client.get('/api/qiraat/verse/1/99999').status_code, 400)
        self.assertEqual(self.client.get('/api/audio/ayah?qiraa=hafs&surah=1&ayah=99999').status_code, 400)
        self.assertEqual(self.client.get('/api/qf/ayah-url?qiraa=hafs&surah=1&ayah=99999').status_code, 400)

        # JSON 404 on /api/*
        r_404 = self.client.get('/api/does-not-exist')
        self.assertEqual(r_404.status_code, 404)
        self.assertEqual(r_404.content_type, 'application/json')

        # Max translations cap
        too_many = ','.join(f'k{i}' for i in range(config.MAX_TRANSLATIONS_PER_REQUEST + 1))
        r_cap = self.client.get(f'/api/translations/surah/1?keys={too_many}')
        self.assertEqual(r_cap.status_code, 400)

    def test_audio_proxy_blocks_redirects_html_and_bad_urls(self):
        for bad_url in (
            'https://everyayah.com:8443/data/a.mp3',
            'https://user:pass@everyayah.com/data/a.mp3',
            'https://evil-sub.mp3quran.net/index.html',
            'https://everyayah.com/../../etc/passwd',
            'https://everyayah.com/data/%2e%2e/secret.mp3',
            'https://everyayah.com/data/..;/secret.mp3',
            'https://everyayah.com/data/..\\secret.mp3',
        ):
            self.assertEqual(self.client.get(f'/api/audio-proxy?url={bad_url}').status_code, 400)

        # 206 Partial Content emits Vary: Range and private, no-store
        r206 = MagicMock()
        r206.status_code = 206
        r206.headers = {'Content-Length': '4', 'Content-Type': 'audio/mpeg', 'Content-Range': 'bytes 0-3/100'}
        r206.iter_content.return_value = [b'ID3\x03']
        with patch('app.get_proxy_http_session') as gs, patch('app.is_public_audio_host', return_value=True):
            gs.return_value.get.return_value = r206
            resp206 = self.client.get('/api/audio-proxy?url=https://everyayah.com/data/001001.mp3', headers={'Range': 'bytes=0-3'})
            self.assertEqual(resp206.status_code, 206)
            self.assertEqual(resp206.headers.get('Vary'), 'Range')
            self.assertIn('no-store', resp206.headers.get('Cache-Control', ''))

        for status, hdrs in (
            (302, {'Location': 'https://evil.com/x', 'Content-Length': '1', 'Content-Type': 'audio/mpeg'}),
            (200, {'Content-Length': '-5', 'Content-Type': 'audio/mpeg'}),
            (200, {'Content-Length': '14', 'Content-Type': 'text/html; charset=utf-8'}),
        ):
            mock_resp = MagicMock()
            mock_resp.status_code = status
            mock_resp.headers = hdrs
            mock_resp.iter_content.return_value = [b'<html>x</html>']
            with patch('app.get_proxy_http_session') as gs, patch('app.is_public_audio_host', return_value=True):
                gs.return_value.get.return_value = mock_resp
                resp = self.client.get('/api/audio-proxy?url=https://everyayah.com/data/001001.mp3')
                self.assertEqual(resp.status_code, 502)

    def test_multi_surah_alignment_and_khalaf_ashir_patterns(self):
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.executemany(
                'INSERT OR REPLACE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                [
                    (2, 1, 'hafs', 'بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ الٓمٓ'),
                    (2, 2, 'hafs', 'ذَٰلِكَ ٱلْكِتَٰبُ لَا رَيْبَ فِيهِ هُدًى لِّلْمُتَّقِينَ'),
                    (2, 3, 'hafs', 'ٱلَّذِينَ يُؤْمِنُونَ بِٱلْغَيْبِ وَيُقِيمُونَ ٱلصَّلَوٰةَ'),
                    (2, 1, 'warsh', 'أَلَٓمِّٓ ذَٰلِكَ اَ۬لْكِتَٰبُ لَا رَيْبَ فِيهِ هُدىٗ لِّلْمُتَّقِينَ 1'),
                    (2, 2, 'warsh', 'اَ۬لذِينَ يُومِنُونَ بِالْغَيْبِ وَيُقِيمُونَ اَ۬لصَّلَوٰةَ 2'),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        r2 = self.client.get('/api/surah/2?qiraat=hafs,warsh').get_json()
        self.assertEqual(r2['meta']['max_ayah'], 3)
        self.assertIn('أَلَٓمِّٓ', r2['data']['warsh']['ayahs'][0]['text'])
        self.assertIn('رَيْبَ', r2['data']['warsh']['ayahs'][1]['text'])
        self.assertIn('يُومِنُونَ', r2['data']['warsh']['ayahs'][2]['text'])

        from services.qiraat import _match_riwayat_in_note
        self.assertEqual(_match_riwayat_in_note('قرأ خلف البزار بالإمالة'), ['idris', 'ishaq'])
        self.assertEqual(_match_riwayat_in_note('وافق العاشر حفصا'), ['hafs', 'idris', 'ishaq'])

    def test_frontend_security_and_accessibility_invariants(self):
        root = Path(config.BASE_DIR)
        tr_js = (root / 'static' / 'translations.js').read_text(encoding='utf-8')
        self.assertNotIn('onclick="removeSelected(', tr_js)
        self.assertIn('loadTicket', tr_js)
        self.assertIn('normalizeArabicSearch', tr_js)

        sc_js = (root / 'static' / 'script.js').read_text(encoding='utf-8')
        self.assertNotIn('onchange="onReciterChange(', sc_js)
        self.assertIn('normalizeArabicSearch', sc_js)
        self.assertIn('qiraat-cache-v6:', sc_js)
        self.assertIn('diff-word-btn', sc_js)
        self.assertIn('qv-inspector', sc_js)

        for tpl in ('readings.html', 'translations.html', 'intro.html', 'feedback.html'):
            html = (root / 'templates' / tpl).read_text(encoding='utf-8')
            self.assertIn('<main id="content">', html)
            self.assertIn('<h1 class="tb-name"', html)

        css = (root / 'static' / 'style.css').read_text(encoding='utf-8')
        self.assertIn(':focus:not(:focus-visible)', css)

    def test_default_ayah_range_shows_all_ayahs(self):
        root = Path(config.BASE_DIR)
        for name in ('script.js', 'translations.js'):
            js = (root / 'static' / name).read_text(encoding='utf-8')
            self.assertNotIn('Math.min(max, 7)', js)
            self.assertNotIn('|| 7', js)

        for tpl in ('readings.html', 'translations.html'):
            html = (root / 'templates' / tpl).read_text(encoding='utf-8')
            self.assertNotIn('id="r-end" min="1" step="1" value="7"', html)

    def test_same_count_shifted_surah_alignment_and_khalaf_matcher_guards(self):
        # Surah 3 style: same count (3 ayahs) but shifted boundaries
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.executemany(
                'INSERT OR REPLACE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                [
                    (3, 1, 'hafs', 'الٓمٓ'),
                    (3, 2, 'hafs', 'ٱللَّهُ لَا إِلَٰهَ إِلَّا هُوَ ٱلْحَيُّ ٱلْقَيُّومُ'),
                    (3, 3, 'hafs', 'نَزَّلَ عَلَيْكَ ٱلْكِتَٰبَ بِٱلْحَقِّ مُصَدِّقًا لِّمَا بَيْنَ يَدَيْهِ'),
                    (3, 1, 'warsh', 'أَلَٓمِّٓ اللَّهُ لَا إِلَٰهَ إِلَّا هُوَ الْحَيُّ الْقَيُّومُ'),
                    (3, 2, 'warsh', 'نَزَّلَ عَلَيْكَ الْكِتَٰبَ بِالْحَقِّ'),
                    (3, 3, 'warsh', 'مُصَدِّقًا لِّمَا بَيْنَ يَدَيْهِ'),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        r3 = self.client.get('/api/surah/3?qiraat=hafs,warsh').get_json()
        self.assertIn('أَلَٓمِّٓ', r3['data']['warsh']['ayahs'][0]['text'])
        self.assertIn('الْحَيُّ', r3['data']['warsh']['ayahs'][1]['text'])
        self.assertIn('نَزَّلَ', r3['data']['warsh']['ayahs'][2]['text'])

        from services.qiraat import _match_riwayat_in_note
        self.assertEqual(_match_riwayat_in_note('قرأ خلف عن حمزة بإشمام الصاد'), ['khalaf_hamzah'])
        self.assertEqual(_match_riwayat_in_note('قرأ حمزة (خلف وخلاد) بحذف الألف'), ['khalaf_hamzah', 'khallad'])
        self.assertEqual(_match_riwayat_in_note('قرأ قالون بخلف عنه'), ['qaloon'])
        matched_imam = _match_riwayat_in_note('قرأ عاصم وحمزة والكسائي وخلف بفتح الياء')
        self.assertIn('ishaq', matched_imam)
        self.assertIn('idris', matched_imam)

    def test_env_parsers_and_rate_limiter_429_json(self):
        with patch.dict('os.environ', {'TEST_INT_EMPTY': '', 'TEST_INT_BAD': 'abc', 'TEST_INT_LOW': '0'}):
            self.assertEqual(config._env_int('TEST_INT_EMPTY', 42), 42)
            self.assertEqual(config._env_int('TEST_INT_BAD', 42), 42)
            self.assertEqual(config._env_int('TEST_INT_LOW', 42, min_val=5), 5)
            self.assertEqual(config._env_float('TEST_INT_EMPTY', 12.0), 12.0)

        app_mod.limiter.enabled = True
        try:
            got_429 = False
            with patch('app.unified_translations_catalog', return_value=[{'key': 'hafs_ar_text'}]):
                for _ in range(35):
                    resp = self.client.get('/api/translations/catalog')
                    if resp.status_code == 429:
                        got_429 = True
                        self.assertEqual(resp.content_type, 'application/json')
                        self.assertIn('Rate limit', resp.get_json().get('error', ''))
                        break
            self.assertTrue(got_429, 'Expected 429 JSON response when rate limit exceeded')
        finally:
            app_mod.limiter.enabled = False

    def test_qa_remediations_api_security_compact_and_matcher(self):
        # QA-001: Duplicate ?qiraat= keys deduplicated (no SQLite variable limit crash)
        q_dups = ','.join(['hafs'] * 2500)
        r_dup = self.client.get(f'/api/surah/1?qiraat={q_dups}')
        self.assertEqual(r_dup.status_code, 200)
        self.assertIn('hafs', r_dup.get_json()['data'])

        # QA-002: Parenthesized Quranic words ignored; والباقون mapped to _all
        from services.qiraat import _match_riwayat_in_note
        self.assertEqual(_match_riwayat_in_note('قرأ نافع (روح القدس) بضم الراء'), ['qaloon', 'warsh'])
        self.assertEqual(_match_riwayat_in_note('٧١ـ (يعقوب): حفص وحمزة وابن عامر بفتح الياء والباقون بضمها.'), ['_all'])
        self.assertEqual(_match_riwayat_in_note('٦ـ (بزينة الكواكب): شعبة بتنوين (بزينة) وحفص بتنوين (بزينة)'), ['hafs', 'shouba'])
        self.assertEqual(_match_riwayat_in_note('٨٩ - (فروح): رويس بضم الراء والباقون بفتحها.'), ['_all'])

        # QA-004: ?compact=1 omits fallback ayahs on surah > 1 and separates shared_variants
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.execute("INSERT OR REPLACE INTO ayahs (surah, ayah, qiraa, text) VALUES (2, 1, 'hafs', 'الٓمٓ')")
            conn.execute("INSERT OR IGNORE INTO qiraat_variants (surah, ayah, qiraa, hafs_word, variant_text, note) VALUES (2, 1, '_all', 'الم', '', 'لجميع القراء')")
            conn.commit()
        finally:
            conn.close()
        r_cmp = self.client.get('/api/surah/2?qiraat=hafs,hisham&compact=1').get_json()
        self.assertTrue(r_cmp['data']['hisham'].get('uses_hafs_ayahs'))
        self.assertNotIn('ayahs', r_cmp['data']['hisham'])
        self.assertIn('1', r_cmp['meta'].get('shared_variants', {}))

        # QA-010: Strict audio URL validation & Range header check
        self.assertFalse(app_mod.is_allowed_audio_url('https://everyayah.com/data/a.mp3%0d%0aX-Injected:1'))
        self.assertFalse(app_mod.is_allowed_audio_url('https://everyayah.com./data/a.mp3'))
        self.assertFalse(app_mod.is_allowed_audio_url('https://everyayah.com/data/recitations.js'))
        self.assertTrue(app_mod.is_allowed_audio_url('https://everyayah.com/data/001001.mp3'))
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {'Content-Length': '4', 'Content-Type': 'audio/mpeg'}
        mock_resp.iter_content.return_value = [b'ID3\x03']
        with patch('app.get_proxy_http_session') as gs, patch('app.is_public_audio_host', return_value=True):
            gs.return_value.get.return_value = mock_resp
            self.client.get('/api/audio-proxy?url=https://everyayah.com/data/001001.mp3', headers={'Range': 'bytes=-'})
            self.assertEqual(gs.return_value.get.call_args.kwargs.get('headers'), {})

        # QA-019: JSON 405 on /api/* and /healthz DB readiness
        r_405 = self.client.post('/api/surah/1')
        self.assertEqual(r_405.status_code, 405)
        self.assertEqual(r_405.content_type, 'application/json')
        r_hz = self.client.get('/healthz')
        self.assertEqual(r_hz.status_code, 200)
        self.assertEqual(r_hz.get_json(), {'status': 'ok', 'db': 'ok'})
        with patch('app.get_db_connection', side_effect=sqlite3.OperationalError('db down')):
            r_hz_err = self.client.get('/healthz')
            self.assertEqual(r_hz_err.status_code, 503)
            self.assertEqual(r_hz_err.get_json(), {'status': 'error', 'db': 'unavailable'})

    def test_db_migration_v3_to_v4_and_frontend_invariants(self):
        # Simulate a v3 database with NULLs and false-positive shatibiyyah_durrah rows
        v3_db = Path(self.tmpdir.name) / 'v3.db'
        conn = sqlite3.connect(str(v3_db))
        conn.execute('CREATE TABLE ayahs (id INTEGER PRIMARY KEY AUTOINCREMENT, surah INTEGER NOT NULL, ayah INTEGER NOT NULL, qiraa TEXT NOT NULL, text TEXT NOT NULL, UNIQUE(surah, ayah, qiraa))')
        conn.execute('CREATE TABLE qiraat_variants (id INTEGER PRIMARY KEY AUTOINCREMENT, surah INTEGER NOT NULL, ayah INTEGER NOT NULL, qiraa TEXT NOT NULL, hafs_word TEXT, variant_text TEXT NOT NULL, note TEXT, rule_type TEXT DEFAULT "farsh", source TEXT DEFAULT "curated", UNIQUE(surah, ayah, qiraa, hafs_word, variant_text, note))')
        conn.execute('CREATE TABLE ayah_count_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, surah INTEGER NOT NULL, kufi_ayah INTEGER NOT NULL, counting_system TEXT NOT NULL, boundary_type TEXT NOT NULL, anchor_word TEXT, note TEXT, UNIQUE(surah, kufi_ayah, counting_system, boundary_type, anchor_word))')
        conn.execute("INSERT INTO qiraat_variants (surah, ayah, qiraa, hafs_word, variant_text, note, source) VALUES (56, 89, 'rawh', 'فروح', '', '٨٩ - (فروح): رويس بضم الراء والباقون بفتحها.', 'shatibiyyah_durrah')")
        conn.execute('PRAGMA user_version = 3')
        conn.commit()
        conn.close()

        db_mod.init_db(v3_db)
        c2 = db_mod.get_db_connection(v3_db)
        try:
            self.assertEqual(c2.execute('PRAGMA user_version').fetchone()[0], 5)
            rows = c2.execute("SELECT qiraa FROM qiraat_variants WHERE surah=56 AND ayah=89 AND source='shatibiyyah_durrah'").fetchall()
            self.assertEqual([r['qiraa'] for r in rows], ['_all'])
            idx_names = {r['name'] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn('idx_ayahs_surah_qiraa_ayah', idx_names)
            self.assertIn('idx_variants_surah_ayah_id', idx_names)
            self.assertIn('idx_variants_source', idx_names)
            self.assertIn('idx_count_notes_surah_ayah', idx_names)
            for dropped in ('idx_variants_surah_qiraa', 'idx_variants_surah_qiraa_ayah', 'idx_count_notes_surah', 'idx_ayahs_surah_qiraa'):
                self.assertNotIn(dropped, idx_names)
        finally:
            c2.close()

        root = Path(config.BASE_DIR)
        sc_js = (root / 'static' / 'script.js').read_text(encoding='utf-8')
        tr_js = (root / 'static' / 'translations.js').read_text(encoding='utf-8')
        css = (root / 'static' / 'style.css').read_text(encoding='utf-8')
        self.assertIn('a._stopped', sc_js)
        self.assertIn('mushaf-reciters-slot', sc_js)
        self.assertIn('a._stopped', tr_js)
        self.assertNotIn('#E6F4F4', css)

    def test_qa005_matcher_khalaf_and_tariq_khalaf_guards(self):
        from services.qiraat import _match_riwayat_in_note
        self.assertEqual(_match_riwayat_in_note('خلف وخلاد'), ['khalaf_hamzah', 'khallad'])
        self.assertEqual(_match_riwayat_in_note('حمزة من طريق خلف'), ['khalaf_hamzah', 'khallad'])
        matched_imam = _match_riwayat_in_note('قرأ عاصم وحمزة والكسائي وخلف بفتح الياء')
        self.assertIn('ishaq', matched_imam)
        self.assertIn('idris', matched_imam)

    def test_qa007_qa024_qa033_qa041_qa043_api_and_error_pages(self):
        # QA-007: Warsh Surah 5 has 122 ayahs (> Kufi 120); hafs stays capped at 120
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.execute("INSERT OR REPLACE INTO ayahs (surah, ayah, qiraa, text) VALUES (5, 122, 'warsh', 'آية ١٢٢')")
            conn.commit()
        finally:
            conn.close()
        with audio_svc._qiraa_ayah_counts_lock:
            audio_svc._QIRAA_AYAH_COUNTS.clear()

        with patch('app.qf_is_enabled', return_value=False):
            r_w121 = self.client.get('/api/audio/ayah?qiraa=warsh&surah=5&ayah=121')
            r_w122 = self.client.get('/api/audio/ayah?qiraa=warsh&surah=5&ayah=122')
            r_qf_w122 = self.client.get('/api/qf/ayah-url?qiraa=warsh&surah=5&ayah=122')
            r_h121 = self.client.get('/api/audio/ayah?qiraa=hafs&surah=5&ayah=121')
            self.assertEqual(r_w121.status_code, 200)
            self.assertEqual(r_w122.status_code, 200)
            self.assertEqual(r_qf_w122.status_code, 200)
            self.assertEqual(r_h121.status_code, 400)

        # QA-024: Unknown/mixed qiraat key returns 400
        self.assertEqual(self.client.get('/api/surah/1?qiraat=hafs,bad').status_code, 400)

        # QA-033: Invalid translation keys rejected with 400
        self.assertEqual(self.client.get('/api/translations/surah/1?keys=<script>').status_code, 400)

        # QA-041: Control characters in raw reciter param rejected with 400
        self.assertEqual(self.client.get('/api/audio/surah-map?qiraa=hafs&surah=1&reciter=x%0a').status_code, 400)

        # QA-043: RTL HTML error page on non-/api/ 404, Cache-Control: no-cache on HTML pages, static assets 200
        r_404_html = self.client.get('/does-not-exist')
        self.assertEqual(r_404_html.status_code, 404)
        self.assertIn('text/html', r_404_html.content_type)
        html_404 = r_404_html.get_data(as_text=True)
        self.assertIn('dir="rtl"', html_404)
        self.assertIn('error-heading', html_404)
        self.assertIn('404', html_404)

        for route in ('/', '/readings', '/translations', '/intro', '/feedback'):
            res = self.client.get(route)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers.get('Cache-Control'), 'no-cache')

        for asset in ('/static/favicon.svg', '/static/theme-init.js'):
            res = self.client.get(asset)
            self.assertEqual(res.status_code, 200)

    def test_qa014_qa019_qa030_qa031_qa032_db_v5_constraints_query_plans_and_idempotent_seeds(self):
        fresh_db = Path(self.tmpdir.name) / 'fresh_v5.db'
        with patch('db._migrate_db') as mock_migrate:
            db_mod.init_db(fresh_db)
            mock_migrate.assert_not_called()

        conn = db_mod.get_db_connection(fresh_db)
        try:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
            ddls = conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN ('ayahs', 'qiraat_variants', 'ayah_count_notes')"
            ).fetchall()
            for row in ddls:
                self.assertNotIn('AUTOINCREMENT', row['sql'])

            # CHECK constraints enforced
            for bad_sql, params in (
                ("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)", (0, 1, 'hafs', 'ok')),
                ("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)", (115, 1, 'hafs', 'ok')),
                ("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)", (1, 0, 'hafs', 'ok')),
                ("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)", (1, 1, '   ', 'ok')),
                ("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)", (1, 1, 'hafs', '   ')),
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(bad_sql, params)

            # EXPLAIN QUERY PLAN uses v5 indexes without table scans or temp B-trees
            eqp_ayahs_in = ' '.join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ayah, qiraa, text FROM ayahs WHERE surah = 1 AND qiraa IN ('hafs', 'warsh') ORDER BY ayah"
                ).fetchall()
            )
            self.assertIn('USING INDEX', eqp_ayahs_in)
            self.assertNotIn('SCAN ayahs', eqp_ayahs_in)
            self.assertNotIn('USE TEMP B-TREE', eqp_ayahs_in)

            eqp_ayahs_eq = ' '.join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ayah, text FROM ayahs WHERE surah = 1 AND qiraa = 'hafs' ORDER BY ayah"
                ).fetchall()
            )
            self.assertIn('idx_ayahs_surah_qiraa_ayah', eqp_ayahs_eq)

            eqp_vars = ' '.join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ayah, qiraa, hafs_word, variant_text, note, rule_type, source FROM qiraat_variants WHERE surah = 1 AND qiraa IN ('hafs', '_all') ORDER BY ayah, id"
                ).fetchall()
            )
            self.assertIn('idx_variants_surah_ayah_id', eqp_vars)
            self.assertNotIn('SCAN qiraat_variants', eqp_vars)
            self.assertNotIn('USE TEMP B-TREE', eqp_vars)

            eqp_source = ' '.join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN DELETE FROM qiraat_variants WHERE source = 'shatibiyyah_durrah'"
                ).fetchall()
            )
            self.assertIn('idx_variants_source', eqp_source)

            eqp_notes = ' '.join(
                r[3] for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT kufi_ayah, counting_system, boundary_type, anchor_word, note FROM ayah_count_notes WHERE surah = 1 ORDER BY kufi_ayah, id"
                ).fetchall()
            )
            self.assertIn('idx_count_notes_surah_ayah', eqp_notes)
            self.assertNotIn('SCAN ayah_count_notes', eqp_notes)
            self.assertNotIn('USE TEMP B-TREE', eqp_notes)

            # Curated seeds merge idempotently into non-empty DBs
            before_v = conn.execute('SELECT COUNT(*) FROM qiraat_variants').fetchone()[0]
            self.assertGreater(before_v, 0)
            extra_seed = Path(self.tmpdir.name) / 'extra_variants.json'
            extra_seed.write_text(json.dumps([
                {'surah': 1, 'ayah': 4, 'qiraa': 'hafs', 'hafs_word': 'مَـٰلِكِ', 'variant_text': 'مَـٰلِكِ', 'note': 'idempotent-probe-row'},
            ]), encoding='utf-8')
            added_1 = db_mod.seed_variants_from_file(conn, extra_seed)
            added_2 = db_mod.seed_variants_from_file(conn, extra_seed)
            self.assertEqual(added_1, 1)
            self.assertEqual(added_2, 0)
        finally:
            conn.close()

    def test_qa036_local_variant_full_note_dedup(self):
        from services.qiraat import get_surah_variants_with_meta
        prefix = 'أ' * 90
        note1 = f'{prefix} الأول'
        note2 = f'{prefix} الثاني'
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.executemany(
                "INSERT INTO qiraat_variants (surah, ayah, qiraa, hafs_word, variant_text, note, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (1, 4, 'warsh', 'مَـٰلِكِ', 'مَلِكِ', note1, 'curated'),
                    (1, 4, 'warsh', 'مَـٰلِكِ', 'مَلِكِ', note2, 'curated'),
                ],
            )
            conn.commit()
            variants, _ = get_surah_variants_with_meta(conn, 1, ['warsh'], include_qf=False)
            notes = [v['note'] for v in variants['warsh'][4]]
            self.assertIn(note1, notes)
            self.assertIn(note2, notes)
        finally:
            conn.close()

    def test_qa008_to_qa042_frontend_static_and_template_invariants(self):
        root = Path(config.BASE_DIR)
        self.assertTrue((root / 'static' / 'theme-init.js').exists())
        self.assertTrue((root / 'static' / 'favicon.svg').exists())
        self.assertTrue((root / 'templates' / 'error.html').exists())

        base_html = (root / 'templates' / 'base.html').read_text(encoding='utf-8')
        self.assertIn('/static/favicon.svg', base_html)
        self.assertIn('/static/theme-init.js', base_html)

        # No inline style="..." attributes across rendered pages (including error.html)
        for route in ('/', '/readings', '/translations', '/intro', '/feedback', '/does-not-exist'):
            html = self.client.get(route).get_data(as_text=True)
            self.assertIsNone(re.search(r'\bstyle\s*=', html), f'Found inline style= in {route}')

        common_js = (root / 'static' / 'common.js').read_text(encoding='utf-8')
        self.assertIn('sb.inert', common_js)
        self.assertIn("['https:', 'blob:', 'data:']", common_js)

        css = (root / 'static' / 'style.css').read_text(encoding='utf-8')
        self.assertIn('visibility: hidden;', css)
        self.assertIn('[dir="ltr"].qc-text', css)

        sc_js = (root / 'static' / 'script.js').read_text(encoding='utf-8')
        tr_js = (root / 'static' / 'translations.js').read_text(encoding='utf-8')
        self.assertNotIn('copyText', sc_js)
        self.assertNotIn('copyText', tr_js)
        self.assertIn('AbortController', sc_js)
        self.assertIn('AbortController', tr_js)
        self.assertIn('a.load()', sc_js)
        self.assertIn('a.ended', sc_js)


class TestRealQuranDbInvariants(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_cache = SafeDiskCache(Path(self.tmpdir.name) / 'cache')
        self.cache_patch = patch('services.http_client._cache', self.tmp_cache)
        self.get_cache_patch = patch('services.http_client.get_cache', return_value=self.tmp_cache)
        self.cache_patch.start()
        self.get_cache_patch.start()

    def tearDown(self):
        self.get_cache_patch.stop()
        self.cache_patch.stop()
        self.tmp_cache.close()
        self.tmpdir.cleanup()

    def test_real_db_alignment_and_khalaf_coverage(self):
        real_db = Path(config.BASE_DIR) / 'quran.db'
        if not real_db.exists():
            self.skipTest('quran.db not present')

        def _connect_ro():
            c = sqlite3.connect(f'file:{real_db}?mode=ro', uri=True)
            c.row_factory = sqlite3.Row
            return c

        conn = _connect_ro()
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM ayahs WHERE qiraa='hafs'").fetchone()[0]
            if cnt < 6236:
                self.skipTest('quran.db not fully seeded')
            ishaq_cnt = conn.execute("SELECT COUNT(*) FROM qiraat_variants WHERE qiraa='ishaq'").fetchone()[0]
            idris_cnt = conn.execute("SELECT COUNT(*) FROM qiraat_variants WHERE qiraa='idris'").fetchone()[0]
            self.assertGreater(ishaq_cnt, 500)
            self.assertGreater(idris_cnt, 500)
        finally:
            conn.close()

        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        client = app_mod.app.test_client()
        with patch('app.get_db_connection', side_effect=_connect_ro):
            r3 = client.get('/api/surah/3?qiraat=hafs,warsh').get_json()
        self.assertIn('أَلَٓمِّٓ', r3['data']['warsh']['ayahs'][0]['text'])
        self.assertIn('لْحَي', r3['data']['warsh']['ayahs'][1]['text'])


    def test_static_metadata_cache_control_headers(self):
        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        client = app_mod.app.test_client()
        for path in ('/api/surahs', '/api/qiraat', '/api/imams'):
            res = client.get(path)
            self.assertEqual(res.status_code, 200)
            self.assertIn('max-age=3600', res.headers.get('Cache-Control', ''))

    def test_skip_link_in_rendered_pages(self):
        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        client = app_mod.app.test_client()
        for path in ('/readings', '/translations'):
            res = client.get(path)
            self.assertEqual(res.status_code, 200)
            self.assertIn(b'class="skip-link"', res.data)

    def test_kufi_alignment_cache_returns_same_result(self):
        app_mod._clear_kufi_alignment_cache()
        hafs = {1: 'الحمد لله رب العالمين', 2: 'الرحمن الرحيم'}
        warsh = {1: 'الحمد لله رب العالمين', 2: 'الرحمن الرحيم'}
        first = app_mod._get_kufi_aligned_surah(2, 'warsh', hafs, warsh)
        second = app_mod._get_kufi_aligned_surah(2, 'warsh', hafs, warsh)
        self.assertIs(first, second)

    def test_qa001_dockerfile_hardening(self):
        root = Path(__file__).resolve().parent.parent
        dockerfile = (root / 'Dockerfile').read_text(encoding='utf-8')
        self.assertNotIn('chown -R appuser:appgroup /app\n', dockerfile)
        self.assertIn('chown -R appuser:appgroup /app/.cache /app/db', dockerfile)
        self.assertIn('ENV PORT=7860', dockerfile)
        self.assertIn('ENV DB_PATH=/app/db/quran.db', dockerfile)
        dockerignore = root / '.dockerignore'
        self.assertTrue(dockerignore.exists())
        di_text = dockerignore.read_text(encoding='utf-8')
        for entry in ('.cache', 'tests', '.git', '.venv'):
            self.assertIn(entry, di_text)

    def test_qa005_is_public_audio_host_and_proxy_block(self):
        from services.http_client import is_public_audio_host

        for private_ip in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1', '::7f00:1', '64:ff9b::127.0.0.1'):
            with patch('services.http_client.socket.getaddrinfo', return_value=[(2, 1, 6, '', (private_ip, 0))]):
                self.assertFalse(is_public_audio_host('https://everyayah.com/data/001001.mp3'))

        with patch('services.http_client.socket.getaddrinfo', side_effect=OSError('dns fail')):
            self.assertFalse(is_public_audio_host('https://everyayah.com/data/001001.mp3'))

        with patch('services.http_client.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 0))]):
            self.assertTrue(is_public_audio_host('https://everyayah.com/data/001001.mp3'))

        # QA-020: Reject ;.. traversal/params and Unicode digit subdomains
        self.assertFalse(app_mod.is_allowed_audio_url('https://everyayah.com/data/;../001001.mp3'))
        self.assertFalse(app_mod.is_allowed_audio_url('https://everyayah.com/data/001001.mp3;..'))
        self.assertFalse(app_mod.is_allowed_audio_url('https://server١.mp3quran.net/test/001.mp3'))

        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        client = app_mod.app.test_client()
        with patch('app.is_public_audio_host', return_value=False):
            res = client.get('/api/audio-proxy?url=https://everyayah.com/data/001001.mp3')
            self.assertEqual(res.status_code, 400)

    def test_qa006_csp_style_src_elem(self):
        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        client = app_mod.app.test_client()
        res = client.get('/api/qiraat')
        csp = res.headers.get('Content-Security-Policy', '')
        self.assertIn("style-src-elem 'self' https://fonts.googleapis.com https://cdn.jsdelivr.net", csp)

    def test_qa007_disable_app_gzip(self):
        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        client = app_mod.app.test_client()
        with patch.object(app_mod, 'ENABLE_APP_GZIP', False):
            res = client.get('/api/qiraat', headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(res.status_code, 200)
            self.assertNotEqual(res.headers.get('Content-Encoding'), 'gzip')


if __name__ == '__main__':
    unittest.main()
