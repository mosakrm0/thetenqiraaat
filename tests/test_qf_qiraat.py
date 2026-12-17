import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import app as app_mod
import config
import db as db_mod
from services import qf_qiraat as qf_svc
from services.http_client import SafeDiskCache


def _make_resp(status_code: int, payload: dict):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    if status_code >= 400:
        import requests
        resp.raise_for_status.side_effect = requests.HTTPError(f'HTTP {status_code}')
    else:
        resp.raise_for_status.return_value = None
    return resp


class TestQFQiraatService(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_db = Path(self.tmpdir.name) / 'test.db'
        self.tmp_cache = SafeDiskCache(Path(self.tmpdir.name) / 'cache')
        qf_svc.qf_qiraat_reset_token()

        self.db_patch = patch.object(db_mod, 'DB_PATH', self.tmp_db)
        self.cfg_db_patch = patch.object(config, 'DB_PATH', self.tmp_db)
        self.app_db_patch = patch.object(app_mod, 'DB_PATH', self.tmp_db)
        self.cache_patch = patch('services.http_client._cache', self.tmp_cache)
        self.qf_cache_patch = patch('services.qf_qiraat.get_cache', return_value=self.tmp_cache)

        self.db_patch.start()
        self.cfg_db_patch.start()
        self.app_db_patch.start()
        self.cache_patch.start()
        self.qf_cache_patch.start()

        db_mod.init_db(self.tmp_db)
        conn = db_mod.get_db_connection(self.tmp_db)
        try:
            conn.executemany(
                'INSERT OR IGNORE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                [
                    (1, 1, 'hafs', 'بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ'),
                    (1, 4, 'hafs', 'مَـٰلِكِ يَوْمِ ٱلدِّينِ'),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        app_mod.app.config['TESTING'] = True
        app_mod.limiter.enabled = False
        self.client = app_mod.app.test_client()

    def tearDown(self):
        qf_svc.qf_qiraat_reset_token()
        self.tmp_cache.close()
        self.qf_cache_patch.stop()
        self.cache_patch.stop()
        self.app_db_patch.stop()
        self.cfg_db_patch.stop()
        self.db_patch.stop()
        self.tmpdir.cleanup()

    def test_disabled_by_default_makes_zero_network_calls(self):
        with patch.object(config, 'QF_QIRAAT_ENABLED', False), \
             patch('services.qf_qiraat.get_http_session') as mock_sess:
            self.assertFalse(qf_svc.qf_qiraat_is_enabled())
            variants, meta = qf_svc.qf_get_chapter_variants(1, ['hisham'])
            self.assertEqual(variants, {})
            self.assertEqual(meta['status'], 'disabled')
            mock_sess.assert_not_called()

            st = self.client.get('/api/qiraat/status').get_json()
            self.assertFalse(st['enabled'])
            self.assertEqual(st['scope'], 'qiraat.read')
            self.assertEqual(st['environment'], 'production')

            r1 = self.client.get('/api/surah/1?qiraat=hafs,hisham').get_json()
            self.assertEqual(r1['meta']['qf_qiraat']['status'], 'disabled')
            self.assertFalse(r1['data']['hisham']['has_qf_variants'])

    def test_token_production_scope_and_401_refresh_retry(self):
        with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
             patch.object(config, 'QF_CLIENT_ID', 'cid-123'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec-456'), \
             patch('services.qf_qiraat.get_http_session') as mock_sess_fn:
            sess = MagicMock()
            mock_sess_fn.return_value = sess
            sess.post.side_effect = [
                _make_resp(200, {'access_token': 'tok-1', 'expires_in': 3600}),
                _make_resp(200, {'access_token': 'tok-2', 'expires_in': 3600}),
            ]
            sess.get.side_effect = [
                _make_resp(401, {'error': 'expired'}),
                _make_resp(200, {
                    'juncture': {
                        'id': 42,
                        'verse_key': '1:4',
                        'text_uthmani': 'مَـٰلِكِ',
                        'explanation': 'قراءة بالمد والقصر',
                        'readings': [],
                    },
                }),
            ]

            detail = qf_svc.qf_get_juncture_detail(42)
            self.assertTrue(detail['available'])
            self.assertEqual(detail['juncture_id'], 42)
            self.assertEqual(sess.post.call_count, 2)
            for call in sess.post.call_args_list:
                self.assertEqual(call.args[0], 'https://oauth2.quran.foundation/oauth2/token')
                self.assertEqual(call.kwargs['data']['scope'], 'qiraat.read')
            # Second GET should have used refreshed tok-2
            self.assertEqual(sess.get.call_args_list[1].kwargs['headers']['x-auth-token'], 'tok-2')

    def test_403_insufficient_scope_negative_caches_gracefully(self):
        with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
             patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
             patch('services.qf_qiraat.get_http_session') as mock_sess_fn:
            sess = MagicMock()
            mock_sess_fn.return_value = sess
            sess.post.return_value = _make_resp(200, {'access_token': 'tok-content-only', 'expires_in': 3600})
            sess.get.return_value = _make_resp(403, {'type': 'insufficient_scope'})

            v1, m1 = qf_svc.qf_get_chapter_variants(1, ['hisham'])
            self.assertEqual(v1, {})
            self.assertEqual(m1['status'], 'insufficient_scope')
            self.assertEqual(sess.get.call_count, 1)

            # Second call hits negative cache without calling upstream
            v2, m2 = qf_svc.qf_get_chapter_variants(1, ['hisham'])
            self.assertEqual(v2, {})
            self.assertEqual(m2['status'], 'insufficient_scope')
            self.assertEqual(sess.get.call_count, 1)

    def test_mapper_disambiguates_douri_khalaf_and_whole_imam(self):
        readers = [
            {'id': 3, 'name': "Abu 'Amr al-Basri"},
            {'id': 4, 'name': 'Ibn Amir'},
            {'id': 6, 'name': 'Hamzah'},
            {'id': 7, 'name': "Al-Kisa'i"},
            {'id': 10, 'name': "Khalaf al-'Ashir"},
        ]
        transmitters = [
            {'id': 31, 'reader_id': 3, 'name': 'Al-Duri'},
            {'id': 41, 'reader_id': 4, 'name': 'Hisham'},
            {'id': 61, 'reader_id': 6, 'name': 'Khalaf'},
            {'id': 72, 'reader_id': 7, 'name': 'Al-Duri'},
            {'id': 101, 'reader_id': 10, 'name': 'Ishaq'},
            {'id': 102, 'reader_id': 10, 'name': 'Idris'},
        ]
        reader_map, tx_map = qf_svc._map_qf_axes(readers, transmitters)
        self.assertEqual(tx_map[31], 'douri')
        self.assertEqual(tx_map[72], 'douri_kisai')
        self.assertEqual(tx_map[61], 'khalaf_hamzah')
        self.assertEqual(tx_map[101], 'ishaq')
        self.assertEqual(tx_map[102], 'idris')
        self.assertEqual(tx_map[41], 'hisham')
        self.assertEqual(reader_map[10], 'khalaf_ashir')

        # Whole-imam attribution (transmitter_id is None) expands to both transmitters
        expanded = qf_svc._extract_reading_riwayat(
            {'attributions': [{'reader_id': 10, 'transmitter_id': None}]},
            reader_map,
            tx_map,
        )
        self.assertEqual(expanded, ['ishaq', 'idris'])

    def test_chapter_pagination_diff_filtering_color_sanitization_and_db_non_persistence(self):
        page1 = {
            'matrix': {
                'readers': [
                    {'id': 4, 'name': 'Ibn Amir'},
                    {'id': 5, 'name': 'Asim'},
                ],
                'transmitters': [
                    {'id': 41, 'reader_id': 4, 'name': 'Hisham'},
                    {'id': 52, 'reader_id': 5, 'name': 'Hafs'},
                ],
                'junctures': [
                    {
                        'id': 101,
                        'verse_key': '1:4',
                        'segments': [{'start_word_position': 1, 'text_uthmani': 'مَـٰلِكِ'}],
                        'readings': [
                            {
                                'id': 1001,
                                'text_uthmani': 'مَـٰلِكِ',
                                'color': 'red; background:url(javascript:alert(1))',
                                'attributions': [{'reader_id': 5, 'transmitter_id': 52}],
                            },
                            {
                                'id': 1002,
                                'text_uthmani': 'مَلِكِ',
                                'translation': 'King',
                                'transliteration': 'maliki',
                                'color': '#9c4cc9',
                                'attributions': [{'reader_id': 4, 'transmitter_id': 41}],
                            },
                        ],
                    },
                ],
            },
            'pagination': {'per_page': 100, 'current_page': 1, 'total_pages': 2},
        }
        page2 = {
            'matrix': {
                'readers': [{'id': 6, 'name': 'Hamzah'}],
                'transmitters': [{'id': 61, 'reader_id': 6, 'name': 'Khalaf'}],
                'junctures': [
                    {
                        'id': 102,
                        'verse_key': '1:6',
                        'segments': [{'start_word_position': 2, 'text_uthmani': 'ٱلصِّرَٰطَ'}],
                        'readings': [
                            {
                                'id': 1003,
                                'text_uthmani': 'ٱلصِّرَٰطَ',
                                'attributions': [{'reader_id': 5, 'transmitter_id': 52}],
                            },
                            {
                                'id': 1004,
                                'text_uthmani': 'ٱلزِّرَٰطَ',
                                'category': 'usul',
                                'attributions': [{'reader_id': 6, 'transmitter_id': 61}],
                            },
                        ],
                    },
                ],
            },
            'pagination': {'per_page': 100, 'current_page': 2, 'total_pages': 2},
        }

        with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
             patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
             patch('services.qf_qiraat.get_http_session') as mock_sess_fn:
            sess = MagicMock()
            mock_sess_fn.return_value = sess
            sess.post.return_value = _make_resp(200, {'access_token': 'tok-ok', 'expires_in': 3600})
            sess.get.side_effect = [_make_resp(200, page1), _make_resp(200, page2)]

            r1 = self.client.get('/api/surah/1?qiraat=hafs,hisham,khalaf_hamzah').get_json()
            self.assertEqual(r1['meta']['qf_qiraat']['status'], 'live')
            self.assertTrue(r1['data']['hisham']['has_qf_variants'])
            self.assertTrue(r1['data']['khalaf_hamzah']['has_qf_variants'])
            # Hafs reading itself is not emitted as a self-diff
            hafs_qf = [
                v for items in r1['data']['hafs']['variants'].values() for v in items
                if v.get('source') == 'quran_foundation'
            ]
            self.assertEqual(hafs_qf, [])

            hisham_a4 = r1['data']['hisham']['variants']['4']
            self.assertEqual(hisham_a4[0]['source'], 'quran_foundation')
            self.assertEqual(hisham_a4[0]['variant_text'], 'مَلِكِ')
            self.assertEqual(hisham_a4[0]['word_position'], 1)
            self.assertEqual(hisham_a4[0]['color'], '#9c4cc9')
            self.assertEqual(hisham_a4[0]['juncture_id'], 101)

            khalaf_a6 = r1['data']['khalaf_hamzah']['variants']['6']
            self.assertEqual(khalaf_a6[0]['rule_type'], 'usul')
            self.assertEqual(khalaf_a6[0]['word_position'], 2)

            # Verify malicious color string is sanitized out
            self.assertEqual(qf_svc._sanitize_hex_color('red; background:url(javascript:alert(1))'), '')

            # Verify zero QF rows were persisted into SQLite qiraat_variants
            conn = db_mod.get_db_connection(self.tmp_db)
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM qiraat_variants WHERE source = 'quran_foundation'").fetchone()[0]
                self.assertEqual(cnt, 0)
            finally:
                conn.close()

            # Second request uses SafeDiskCache without calling upstream
            r2 = self.client.get('/api/surah/1?qiraat=hafs,hisham').get_json()
            self.assertEqual(r2['meta']['qf_qiraat']['status'], 'cached')
            self.assertEqual(sess.get.call_count, 2)

    def test_juncture_and_verse_endpoints_validation_and_fallback(self):
        self.assertEqual(self.client.get('/api/qiraat/juncture/0').status_code, 400)
        self.assertEqual(self.client.get('/api/qiraat/verse/0/1').status_code, 400)
        self.assertEqual(self.client.get('/api/qiraat/verse/1/0').status_code, 400)

        with patch.object(config, 'QF_QIRAAT_ENABLED', False):
            j_res = self.client.get('/api/qiraat/juncture/10').get_json()
            self.assertFalse(j_res['available'])
            self.assertEqual(j_res['reason'], 'disabled')

            v_res = self.client.get('/api/qiraat/verse/1/4').get_json()
            self.assertTrue(v_res['available'])
            self.assertEqual(v_res['source'], 'local')
            self.assertTrue(len(v_res['variants']) > 0)

        # Live verse matrix with 404 (no junctures in verse) returns empty junctures cleanly
        with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
             patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
             patch('services.qf_qiraat.get_http_session') as mock_sess_fn:
            sess = MagicMock()
            mock_sess_fn.return_value = sess
            sess.post.return_value = _make_resp(200, {'access_token': 'tok-ok', 'expires_in': 3600})
            sess.get.return_value = _make_resp(404, {'error': 'No qiraat variations found'})

            v_live = self.client.get('/api/qiraat/verse/1/2').get_json()
            self.assertTrue(v_live['available'])
            self.assertEqual(v_live['source'], 'quran_foundation')
            self.assertEqual(v_live['junctures'], [])

    def test_juncture_and_verse_detail_resolve_cells_attributions(self):
        juncture_payload = {
            'juncture': {
                'id': 99,
                'verse_key': '1:4',
                'text_uthmani': 'مَـٰلِكِ',
                'readings': [{'id': 500, 'text_uthmani': 'مَلِكِ'}],
                'cells': [{'reading_id': 500, 'reader_id': 4, 'transmitter_id': 41}],
            },
            'readers': [{'id': 4, 'name': 'Ibn Amir'}],
            'transmitters': [{'id': 41, 'reader_id': 4, 'name': 'Hisham'}],
        }
        verse_payload = {
            'matrix': {
                'readers': [{'id': 4, 'name': 'Ibn Amir'}],
                'transmitters': [{'id': 41, 'reader_id': 4, 'name': 'Hisham'}],
                'junctures': [{
                    'id': 99,
                    'verse_key': '1:4',
                    'readings': [{'id': 500, 'text_uthmani': 'مَلِكِ'}],
                    'cells': [{'reading_id': 500, 'reader_id': 4, 'transmitter_id': 41}],
                }],
            },
        }
        with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
             patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
             patch('services.qf_qiraat.get_http_session') as mock_sess_fn:
            sess = MagicMock()
            mock_sess_fn.return_value = sess
            sess.post.return_value = _make_resp(200, {'access_token': 'tok-ok', 'expires_in': 3600})
            sess.get.side_effect = [_make_resp(200, juncture_payload), _make_resp(200, verse_payload)]

            j_res = self.client.get('/api/qiraat/juncture/99').get_json()
            self.assertEqual(j_res['readings'][0]['riwayat'], ['hisham'])

            v_res = self.client.get('/api/qiraat/verse/1/4').get_json()
            self.assertEqual(v_res['junctures'][0]['readings'][0]['riwayat'], ['hisham'])

    def test_qa003_token_refresh_avoids_double_refresh(self):
        try:
            with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
                 patch.object(config, 'QF_CLIENT_ID', 'cid'), \
                 patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
                 patch('services.qf_qiraat.qf_qiraat_request_token', return_value=('fresh_tok', time.time() + 3600)) as mock_req:
                with qf_svc._qf_qiraat_token_lock:
                    qf_svc._qf_qiraat_token['value'] = 'new_tok'
                    qf_svc._qf_qiraat_token['exp'] = 9999999999.0

                tok = qf_svc.qf_qiraat_get_token(MagicMock(), force_refresh=True, failed_token='old_tok')
                self.assertEqual(tok, 'new_tok')
                mock_req.assert_not_called()

                with qf_svc._qf_qiraat_token_lock:
                    qf_svc._qf_qiraat_token['value'] = 'old_tok'
                    qf_svc._qf_qiraat_token['exp'] = 9999999999.0

                tok2 = qf_svc.qf_qiraat_get_token(MagicMock(), force_refresh=True, failed_token='old_tok')
                self.assertEqual(tok2, 'fresh_tok')
                mock_req.assert_called_once()
        finally:
            qf_svc.qf_qiraat_reset_token()

    def test_qa003_norm_uthmani_diff_preserves_silah_and_imalah(self):
        # Small letters / Silah (\u06E5-\u06E8) and Imalah (\u06EA) must be preserved
        self.assertNotEqual(qf_svc._norm_uthmani_diff('بِهِۦ'), qf_svc._norm_uthmani_diff('بِهِ'))
        self.assertNotEqual(qf_svc._norm_uthmani_diff('مَجۡر۪ىٰهَا'), qf_svc._norm_uthmani_diff('مَجۡرَىٰهَا'))
        # Waqf stop signs (\u06D6-\u06E0, \u06E9, \u06ED) are still stripped
        self.assertEqual(qf_svc._norm_uthmani_diff('مَـٰلِكِ\u06D6'), qf_svc._norm_uthmani_diff('مَـٰلِكِ'))

    def test_qa023_qf_qiraat_request_token_null_expires_in(self):
        sess = MagicMock()
        sess.post.return_value = _make_resp(200, {'access_token': 'tok-q', 'expires_in': None})
        with patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'):
            tok, exp = qf_svc.qf_qiraat_request_token(sess)
        self.assertEqual(tok, 'tok-q')
        self.assertGreater(exp - time.time(), 3500)

    def test_qa036_chapter_404_uses_negative_ttl(self):
        with patch.object(config, 'QF_QIRAAT_ENABLED', True), \
             patch.object(config, 'QF_CLIENT_ID', 'cid'), \
             patch.object(config, 'QF_CLIENT_SECRET', 'sec'), \
             patch.object(config, 'QF_QIRAAT_CACHE_TTL_SEC', 21600), \
             patch.object(config, 'QF_QIRAAT_NEGATIVE_TTL_SEC', 900), \
             patch('services.qf_qiraat.get_http_session') as mock_sess_fn:
            sess = MagicMock()
            mock_sess_fn.return_value = sess
            sess.post.return_value = _make_resp(200, {'access_token': 'tok-ok', 'expires_in': 3600})
            sess.get.return_value = _make_resp(404, {'error': 'Not found'})

            v1, m1 = qf_svc.qf_get_chapter_variants(114, ['hisham'])
            self.assertEqual(v1, {})
            self.assertEqual(m1['status'], 'live')

            row = self.tmp_cache._conn.execute(
                "SELECT expires_at FROM cache_entries WHERE key LIKE 'qf_qiraat_chapter_v1_114_%'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertLessEqual(row[0] - time.time(), 905)

            v2, m2 = qf_svc.qf_get_chapter_variants(114, ['hisham'])
            self.assertEqual(v2, {})
            self.assertEqual(m2['status'], 'cached')
            self.assertEqual(sess.get.call_count, 1)


if __name__ == '__main__':
    unittest.main()
