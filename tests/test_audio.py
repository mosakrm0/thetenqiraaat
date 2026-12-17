import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
import db as db_mod
from config import QIRAAT
from services import audio as audio_svc
from services import http_client as http_client_mod
from services.http_client import SafeDiskCache


def _clear_qiraa_ayah_counts():
    with audio_svc._qiraa_ayah_counts_lock:
        audio_svc._QIRAA_AYAH_COUNTS.clear()


class TestAudioService(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_db = Path(self.tmpdir.name) / 'audio_test.db'
        db_mod.init_db(self.tmp_db)
        self.db_patch = patch.object(db_mod, 'DB_PATH', self.tmp_db)
        self.db_patch.start()
        _clear_qiraa_ayah_counts()

        self.cache = SafeDiskCache(Path(self.tmpdir.name) / 'cache')
        self.cache_patch = patch('services.audio.get_cache', return_value=self.cache)
        self.cache_patch.start()

    def tearDown(self):
        _clear_qiraa_ayah_counts()
        self.cache_patch.stop()
        self.cache.close()
        self.db_patch.stop()
        self.tmpdir.cleanup()

    def test_mp3quran_riwayat_distinguishes_warsh_qaloon_and_shouba_ruways(self):
        sample_riwayat = [
            {'id': 1, 'name': 'حفص عن عاصم'},
            {'id': 2, 'name': 'ورش عن نافع'},
            {'id': 3, 'name': 'قالون عن نافع'},
            {'id': 4, 'name': 'شعبة عن عاصم'},
            {'id': 5, 'name': 'رويس عن يعقوب'},
        ]
        self.cache.set('mp3quran_riwayat_ar', sample_riwayat, expire=3600)

        warsh_id = audio_svc.mp3quran_resolve_rewaya_id('warsh')
        qaloon_id = audio_svc.mp3quran_resolve_rewaya_id('qaloon')
        shouba_id = audio_svc.mp3quran_resolve_rewaya_id('shouba')
        ruways_id = audio_svc.mp3quran_resolve_rewaya_id('ruways')

        self.assertEqual(warsh_id, 2)
        self.assertEqual(qaloon_id, 3)
        self.assertEqual(shouba_id, 4)
        self.assertEqual(ruways_id, 5)

    def test_everyayah_reciters_discovery(self):
        payload = {
            'ayahCount': [7, 286],
            '1': {'subfolder': 'Alafasy_128kbps', 'name': 'Mishary Alafasy', 'bitrate': '128kbps'},
            '45': {'subfolder': 'translations/English/Sahih_Intnl_Ibrahim_Walk_192kbps', 'name': 'Sahih International Translation'},
            '80': {'subfolder': 'warsh/warsh_Abdul_Basit_128kbps', 'name': 'Abdul Basit (Warsh)'},
        }
        self.cache.set('everyayah_recitations', payload, expire=3600)

        warsh_recs = audio_svc.everyayah_reciters_for_qiraa('warsh')
        self.assertEqual(len(warsh_recs), 1)
        self.assertEqual(warsh_recs[0]['subfolder'], 'warsh/warsh_Abdul_Basit_128kbps')

        hafs_recs = audio_svc.everyayah_reciters_for_qiraa('hafs')
        self.assertEqual(len(hafs_recs), 1)
        self.assertEqual(hafs_recs[0]['subfolder'], 'Alafasy_128kbps')

    def test_resolve_surah_audio_falls_back_to_mp3quran_timed(self):
        self.cache.set('everyayah_recitations', {'ayahCount': [7]}, expire=3600)
        self.cache.set('quranpedia_reciters_flat_v1', [], expire=3600)
        self.cache.set('qdc_chapter_reciters_en', [], expire=3600)
        self.cache.set('mp3quran_riwayat_ar', [{'id': 9, 'name': 'قالون عن نافع'}], expire=3600)
        self.cache.set('mp3quran_timing_read_ids', [999], expire=3600)
        self.cache.set('mp3quran_reciters_9', [
            {
                'id': 50,
                'name': 'القارئ التجريبي',
                'moshaf': [{'id': 999, 'name': 'مصحف قالون', 'server': 'http://server8.mp3quran.net/test/', 'surah_total': 114, 'surah_list': ''}],
            }
        ], expire=3600)
        self.cache.set('mp3quran_timing_999_1', {1: {'start_ms': 0, 'end_ms': 3500}}, expire=3600)

        with patch('services.audio.quranpedia_reciters_for_qiraa', return_value=[]):
            res = audio_svc.resolve_surah_audio('qaloon', 1)
        self.assertTrue(res['available'])
        self.assertEqual(res['mode'], 'timed-surah')
        self.assertEqual(res['source'], 'mp3quran_timed')
        self.assertTrue(res['surah_url'].startswith('https://'))
        self.assertIn(1, res['timings'])

    def test_all_20_riwayat_have_ayah_by_ayah_audio_even_offline(self):
        self.cache.set('everyayah_recitations', {'ayahCount': [7]}, expire=3600)
        with patch('services.audio.get_http_session') as mock_sess:
            mock_sess.return_value.get.side_effect = RuntimeError('offline')
            for q in QIRAAT:
                res = audio_svc.resolve_surah_audio(q['key'], 1)
                self.assertTrue(res['available'], f"{q['key']} should be available")
                self.assertEqual(res['mode'], 'ayah', f"{q['key']} should have mode='ayah'")
                self.assertEqual(len(res['ayah_map']), 7, f"{q['key']} should have 7 ayahs for Fatiha")
                self.assertTrue(res['ayah_map'][1].startswith('https://files.quranpedia.net/recitations/'))
            # Negative cache bounds upstream probes (never 20x retries per riwayah)
            called_urls = [c.args[0] for c in mock_sess.return_value.get.call_args_list]
            self.assertLessEqual(len(called_urls), 6)
            self.assertEqual(len(called_urls), len(set(called_urls)))

    def test_mp3quran_mode_hint_matches_moshaf_timing(self):
        self.cache.set('mp3quran_riwayat_ar', [{'id': 9, 'name': 'قالون عن نافع'}], expire=3600)
        self.cache.set('mp3quran_timing_read_ids', [999], expire=3600)
        self.cache.set('mp3quran_reciters_9', [{
            'id': 50,
            'name': 'Reciter',
            'moshaf': [{'id': 999, 'name': 'M', 'server': 'https://server8.mp3quran.net/x/', 'surah_total': 114, 'surah_list': ''}],
        }], expire=3600)
        recs = audio_svc.mp3quran_get_reciters_for_qiraa('qaloon', 1)
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0]['has_timing'])
        self.assertEqual(recs[0]['mode_hint'], 'timed-surah')

    def test_resolve_specific_reciter_rejects_malformed_and_mismatched_ids(self):
        for bad in ('qf_public:abc', 'qdc_chapter:abc', 'mp3quran:abc'):
            self.assertIsNone(audio_svc._resolve_specific_reciter('hafs', 1, bad))
        # warsh has qfPublicId=None, so qf_public:7 must be rejected
        self.assertIsNone(audio_svc._resolve_specific_reciter('warsh', 1, 'qf_public:7'))

    def test_qf_negative_cache_hits_on_empty_dict_and_none(self):
        self.cache.set('qf_public_audio_7_1', {}, expire=3600)
        self.cache.set('qf_choice_hafs_1', None, expire=3600)
        with patch('services.audio.get_http_session') as mock_sess:
            mock_sess.return_value.get.side_effect = AssertionError('Should hit negative cache')
            self.assertEqual(audio_svc.qf_public_get_chapter_audio_map(1, 7), {})
            self.assertIsNone(audio_svc.qf_pick_recitation_for_qiraa(mock_sess.return_value, 'hafs', 1))

    def test_safe_disk_cache_preserves_int_and_str_keys_and_ttl(self):
        sentinel = object()
        self.cache.set('int_map', {1: 'a', 2: {'nested': [1, 2]}})
        self.cache.set('str_map', {'45': 'b'})
        self.cache.set('none_val', None)
        self.cache.set('expired_val', {'k': 'v'}, expire=-1)

        self.assertEqual(self.cache.get('int_map'), {1: 'a', 2: {'nested': [1, 2]}})
        self.assertEqual(self.cache.get('str_map'), {'45': 'b'})
        self.assertIsNone(self.cache.get('none_val', default=sentinel))
        self.assertIs(self.cache.get('expired_val', default=sentinel), sentinel)
        self.assertIs(self.cache.get('missing_val', default=sentinel), sentinel)

    def test_safe_disk_cache_eviction_and_write_error_resilience(self):
        bounded = SafeDiskCache(Path(self.tmpdir.name) / 'bounded', max_entries=5)
        try:
            for i in range(10):
                self.assertTrue(bounded.set(f'k{i}', {'v': i}, expire=3600))
            cnt = bounded._conn.execute('SELECT COUNT(*) FROM cache_entries').fetchone()[0]
            self.assertLessEqual(cnt, 5)
            bounded.close()
            self.assertFalse(bounded.set('after_close', 1))
        finally:
            bounded.close()

    def test_qdc_reciter_name_and_mp3quran_timing_isolation(self):
        self.cache.set('qdc_chapter_reciters_en', [
            {'id': 77, 'name': 'Sheikh Test', 'qirat': {'name': 'Hafs'}},
        ], expire=3600)
        self.cache.set('qdc_chapter_audio_77_1', {'surah_url': 'https://cdn.mp3quran.net/x.mp3', 'timings': {}}, expire=3600)
        res = audio_svc._resolve_specific_reciter('hafs', 1, 'qdc_chapter:77')
        self.assertEqual(res['reciter_name'], 'Sheikh Test')

        # Reciter ID 999 in timing_reads must NOT mark moshaf ID 123 as timed-surah
        self.cache.set('mp3quran_riwayat_ar', [{'id': 9, 'name': 'قالون عن نافع'}], expire=3600)
        self.cache.set('mp3quran_timing_read_ids', [999], expire=3600)
        self.cache.set('mp3quran_reciters_9', [{
            'id': 999,
            'name': 'Reciter Collision',
            'moshaf': [{'id': 123, 'name': 'M', 'server': 'https://server8.mp3quran.net/x/', 'surah_total': 114, 'surah_list': ''}],
        }], expire=3600)
        recs = audio_svc.mp3quran_get_reciters_for_qiraa('qaloon', 1)
        self.assertFalse(recs[0]['has_timing'])
        self.assertEqual(recs[0]['mode_hint'], 'surah')

    def test_qf_public_error_uses_short_ttl(self):
        with patch('services.audio.get_http_session') as mock_sess:
            mock_sess.return_value.get.side_effect = RuntimeError('timeout')
            res = audio_svc.qf_public_get_chapter_audio_map(1, 7)
            self.assertEqual(res, {})
        row = self.cache._conn.execute(
            "SELECT expires_at FROM cache_entries WHERE key='qf_public_audio_7_1'"
        ).fetchone()
        self.assertIsNotNone(row)
        import time
        self.assertLess(row[0] - time.time(), 300)

    def test_qf_private_chapter_audio_resolves_relative_urls(self):
        with patch('services.audio.qf_api_get') as mock_get:
            mock_get.return_value = {
                'audio_files': [{'verse_key': '1:1', 'url': 'Alafasy/mp3/001001.mp3'}],
                'pagination': {'total_pages': 1},
            }
            amap = audio_svc.qf_get_chapter_audio_map(object(), 7, 1)
        self.assertEqual(amap[1], 'https://verses.quran.foundation/Alafasy/mp3/001001.mp3')

    def test_list_reciters_survives_malformed_mp3quran_and_provider_errors(self):
        self.cache.set('mp3quran_riwayat_ar', [{'id': 1, 'name': 'حفص عن عاصم'}], expire=3600)
        self.cache.set('mp3quran_timing_read_ids', [], expire=3600)
        self.cache.set('mp3quran_reciters_1', [{
            'id': 1,
            'name': 'Bad Reciter',
            'moshaf': [{'id': 'bad_id', 'server': 'https://server8.mp3quran.net/a/', 'surah_total': 'N/A'}],
        }], expire=3600)
        self.cache.set('everyayah_recitations', {'ayahCount': [7]}, expire=3600)
        with patch('services.audio.quranpedia_reciters_for_qiraa', side_effect=RuntimeError('boom')):
            recs = audio_svc.list_reciters_for_qiraa('hafs', 1)
        self.assertTrue(any(r['source'] == 'qf_public' for r in recs))

    def test_mp3quran_and_qdc_negative_cache_on_error(self):
        with patch('services.audio.get_http_session') as mock_sess:
            mock_sess.return_value.get.side_effect = RuntimeError('timeout')
            self.assertEqual(audio_svc.mp3quran_get_riwayat(), [])
            self.assertEqual(audio_svc.mp3quran_get_riwayat(), [])
            self.assertEqual(mock_sess.return_value.get.call_count, 1)

            self.assertEqual(audio_svc.qdc_get_chapter_reciters_for_qiraa('hafs'), [])
            self.assertEqual(audio_svc.qdc_get_chapter_reciters_for_qiraa('hafs'), [])
            self.assertEqual(mock_sess.return_value.get.call_count, 2)

    def test_qa003_qf_get_token_avoids_double_refresh(self):
        with audio_svc._qf_token_lock:
            saved_token = dict(audio_svc._qf_token)
        try:
            with patch.object(config, 'QF_CLIENT_ID', 'cid'), \
                 patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
                 patch('services.audio.qf_request_token', return_value=('fresh_tok', time.time() + 3600)) as mock_req:
                with audio_svc._qf_token_lock:
                    audio_svc._qf_token['value'] = 'new_tok'
                    audio_svc._qf_token['exp'] = 9999999999.0

                tok = audio_svc.qf_get_token(object(), force_refresh=True, failed_token='old_tok')
                self.assertEqual(tok, 'new_tok')
                mock_req.assert_not_called()

                with audio_svc._qf_token_lock:
                    audio_svc._qf_token['value'] = 'old_tok'
                    audio_svc._qf_token['exp'] = 9999999999.0

                tok2 = audio_svc.qf_get_token(object(), force_refresh=True, failed_token='old_tok')
                self.assertEqual(tok2, 'fresh_tok')
                mock_req.assert_called_once()
        finally:
            with audio_svc._qf_token_lock:
                audio_svc._qf_token.clear()
                audio_svc._qf_token.update(saved_token)

    def test_qa008_resolve_surah_audio_error_shapes(self):
        res_invalid = audio_svc.resolve_surah_audio('invalid_key', 1)
        self.assertFalse(res_invalid['available'])
        self.assertEqual(res_invalid['reason'], 'invalid_qiraa')
        self.assertIn('error', res_invalid)

        with patch('services.audio.everyayah_reciters_for_qiraa', return_value=[]), \
             patch('services.audio.quranpedia_reciters_for_qiraa', return_value=[]), \
             patch('services.audio.qf_public_get_chapter_audio_map', return_value={}), \
             patch('services.audio.mp3quran_get_reciters_for_qiraa', return_value=[]), \
             patch('services.audio.qdc_get_chapter_reciters_for_qiraa', return_value=[]), \
             patch('services.audio._resolve_quranpedia_static_default', return_value=None):
            res_missing = audio_svc._resolve_default_surah_audio('hafs', 1)
            self.assertFalse(res_missing['available'])
            self.assertEqual(res_missing['reason'], 'not_found')
            self.assertIn('error', res_missing)

    def test_qa002_resolve_default_surah_audio_reaches_all_tiers(self):
        base_patches = (
            patch('services.audio.everyayah_reciters_for_qiraa', return_value=[]),
            patch('services.audio.quranpedia_reciters_for_qiraa', return_value=[]),
        )
        with base_patches[0], base_patches[1]:
            # Tier 1b: qf_public
            with patch('services.audio.qf_public_get_chapter_audio_map', return_value={1: 'https://verses.quran.foundation/001001.mp3'}):
                res_qf = audio_svc._resolve_default_surah_audio('hafs', 1)
            self.assertEqual(res_qf['source'], 'qf_public')
            self.assertEqual(res_qf['mode'], 'ayah')

            # Tier 2: mp3quran_timed
            mp3_cand = [{'id': 'mp3quran:10', 'moshaf_id': 10, 'name': 'Test', 'surah_url': 'https://server8.mp3quran.net/a/001.mp3'}]
            with patch('services.audio.qf_public_get_chapter_audio_map', return_value={}), \
                 patch('services.audio.mp3quran_get_reciters_for_qiraa', return_value=mp3_cand), \
                 patch('services.audio.mp3quran_get_ayat_timing', return_value={1: {'start_ms': 0, 'end_ms': 2000}}):
                res_mp3_t = audio_svc._resolve_default_surah_audio('hafs', 1)
            self.assertEqual(res_mp3_t['source'], 'mp3quran_timed')
            self.assertEqual(res_mp3_t['mode'], 'timed-surah')

            # Tier 3: qdc_timed
            qdc_cand = [{'id': 'qdc_chapter:5', 'reciter_id': 5, 'name': 'QDC'}]
            with patch('services.audio.qf_public_get_chapter_audio_map', return_value={}), \
                 patch('services.audio.mp3quran_get_reciters_for_qiraa', return_value=[]), \
                 patch('services.audio.qdc_get_chapter_reciters_for_qiraa', return_value=qdc_cand), \
                 patch('services.audio.qdc_get_chapter_audio_with_timings', return_value=('https://cdn.mp3quran.net/qdc.mp3', {1: {'start_ms': 0, 'end_ms': 1500}})):
                res_qdc = audio_svc._resolve_default_surah_audio('hafs', 1)
            self.assertEqual(res_qdc['source'], 'qdc_timed')
            self.assertEqual(res_qdc['mode'], 'timed-surah')

            # Tier 4: mp3quran full-surah fallback
            with patch('services.audio.qf_public_get_chapter_audio_map', return_value={}), \
                 patch('services.audio.mp3quran_get_reciters_for_qiraa', return_value=mp3_cand), \
                 patch('services.audio.mp3quran_get_ayat_timing', return_value={}), \
                 patch('services.audio.qdc_get_chapter_reciters_for_qiraa', return_value=[]):
                res_mp3 = audio_svc._resolve_default_surah_audio('hafs', 1)
            self.assertEqual(res_mp3['source'], 'mp3quran')
            self.assertEqual(res_mp3['mode'], 'surah')

            # Tier 5: static Quranpedia default fallback
            with patch('services.audio.qf_public_get_chapter_audio_map', return_value={}), \
                 patch('services.audio.mp3quran_get_reciters_for_qiraa', return_value=[]), \
                 patch('services.audio.qdc_get_chapter_reciters_for_qiraa', return_value=[]):
                res_static = audio_svc._resolve_default_surah_audio('hafs', 1)
            self.assertTrue(res_static['available'])
            self.assertEqual(res_static['source'], 'quranpedia')
            self.assertEqual(res_static['mode'], 'ayah')

    def test_qa004_everyayah_hafs_excludes_warsh_without_trailing_slash(self):
        payload = {
            'ayahCount': [7],
            '1': {'subfolder': 'Alafasy_128kbps', 'name': 'Mishary Alafasy'},
            '2': {'subfolder': 'Warsh_Abdul_Basit_128kbps', 'name': 'Abdul Basit'},
        }
        self.cache.set('everyayah_recitations', payload, expire=3600)
        hafs_recs = audio_svc.everyayah_reciters_for_qiraa('hafs')
        subfolders = [r['subfolder'] for r in hafs_recs]
        self.assertIn('Alafasy_128kbps', subfolders)
        self.assertNotIn('Warsh_Abdul_Basit_128kbps', subfolders)

    def test_qa006_qa016_safe_disk_cache_rollback_bounds_and_lazy_init(self):
        # Rollback on _prune_locked failure leaves in_transaction == False and keeps prior data
        c = SafeDiskCache(Path(self.tmpdir.name) / 'rollback_cache', max_entries=5)
        try:
            self.assertTrue(c.set('keep', {'v': 1}, expire=3600))
            with patch.object(c, '_prune_locked', side_effect=sqlite3.OperationalError('prune failed')):
                self.assertFalse(c.set('fail_key', {'v': 2}, expire=3600))
            self.assertFalse(c._conn.in_transaction)
            self.assertEqual(c.get('keep'), {'v': 1})
            self.assertIsNone(c.get('fail_key'))
            self.assertTrue(c.set('after', {'v': 3}, expire=3600))
            self.assertEqual(c.get('after'), {'v': 3})
        finally:
            c.close()

        # Expired get() does not write/commit
        ro_cache = SafeDiskCache(Path(self.tmpdir.name) / 'expired_no_write')
        try:
            ro_cache.set('exp_key', 'val', expire=-5)
            before_cnt = ro_cache._conn.execute('SELECT COUNT(*) FROM cache_entries').fetchone()[0]
            self.assertEqual(before_cnt, 1)
            self.assertIsNone(ro_cache.get('exp_key'))
            after_cnt = ro_cache._conn.execute('SELECT COUNT(*) FROM cache_entries').fetchone()[0]
            self.assertEqual(after_cnt, 1)
            self.assertFalse(ro_cache._conn.in_transaction)
        finally:
            ro_cache.close()

        # max_value_bytes and max_total_bytes enforced
        bounded = SafeDiskCache(
            Path(self.tmpdir.name) / 'byte_bounded',
            max_entries=100,
            max_value_bytes=64,
            max_total_bytes=120,
        )
        try:
            self.assertFalse(bounded.set('too_big', 'x' * 100))
            self.assertIsNone(bounded.get('too_big'))
            for i in range(6):
                self.assertTrue(bounded.set(f'k{i}', 'a' * 30, expire=3600))
            total = bounded._conn.execute(
                'SELECT COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) FROM cache_entries'
            ).fetchone()[0]
            self.assertLessEqual(total, 120)
        finally:
            bounded.close()

        # Lazy init: module-level _cache is None before get_cache(), and get_cache() initializes lazily
        src = (Path(config.BASE_DIR) / 'services' / 'http_client.py').read_text(encoding='utf-8')
        self.assertIn('_cache: SafeDiskCache | None = None', src)
        with patch.object(http_client_mod, '_cache', None), \
             patch.object(http_client_mod, 'CACHE_DIR', Path(self.tmpdir.name) / 'lazy_cache'), \
             patch('services.http_client.atexit.register'):
            lazy = http_client_mod.get_cache()
            try:
                self.assertIsInstance(lazy, SafeDiskCache)
                self.assertIs(http_client_mod.get_cache(), lazy)
            finally:
                lazy.close()

    def test_qa023_audio_edge_cases_and_null_expires_in(self):
        # mp3quran_get_ayat_timing rejects bool and negative start_time
        with patch('services.audio.get_http_session') as mock_sess:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = [
                {'ayah': True, 'start_time': 0, 'end_time': 1000},
                {'ayah': 1, 'start_time': False, 'end_time': 1000},
                {'ayah': 2, 'start_time': -5, 'end_time': 1000},
                {'ayah': 3, 'start_time': 100, 'end_time': 1200},
            ]
            mock_sess.return_value.get.return_value = mock_resp
            timings = audio_svc.mp3quran_get_ayat_timing(555, 1)
        self.assertEqual(timings, {3: {'start_ms': 100, 'end_ms': 1200}})

        # qf_request_token handles expires_in: null
        mock_sess = MagicMock()
        mock_sess.post.return_value.json.return_value = {'access_token': 'tok-null-exp', 'expires_in': None}
        with patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'):
            tok, exp = audio_svc.qf_request_token(mock_sess)
        self.assertEqual(tok, 'tok-null-exp')
        self.assertGreater(exp - time.time(), 3500)

        # qdc_get_chapter_audio_with_timings normalizes relative URL and caches None surah_url
        with patch('services.audio.get_http_session') as mock_sess:
            r1 = MagicMock()
            r1.json.return_value = {
                'audio_file': {
                    'audio_url': 'relative/001.mp3',
                    'timestamps': [{'verse_key': '1:1', 'timestamp_from': 0, 'timestamp_to': 500}],
                },
            }
            r2 = MagicMock()
            r2.json.return_value = {'audio_file': {'audio_url': None, 'timestamps': []}}
            mock_sess.return_value.get.side_effect = [r1, r2]

            u1, t1 = audio_svc.qdc_get_chapter_audio_with_timings(10, 1)
            self.assertEqual(u1, 'https://verses.quran.foundation/relative/001.mp3')
            self.assertEqual(t1, {1: {'start_ms': 0, 'end_ms': 500}})

            u2, t2 = audio_svc.qdc_get_chapter_audio_with_timings(11, 1)
            self.assertIsNone(u2)
            self.assertEqual(t2, {})
            # Second call for reciter 11 hits negative cache without extra HTTP call
            u2_cached, t2_cached = audio_svc.qdc_get_chapter_audio_with_timings(11, 1)
            self.assertIsNone(u2_cached)
            self.assertEqual(t2_cached, {})
            self.assertEqual(mock_sess.return_value.get.call_count, 2)


if __name__ == '__main__':
    unittest.main()
