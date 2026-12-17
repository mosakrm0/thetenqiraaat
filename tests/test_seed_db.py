import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

import db as db_mod
import seed_db
from services import qiraat as qiraat_svc


class TestSeedDb(unittest.TestCase):
    def test_kfgqpc_downloads_once_across_multiple_surahs(self):
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {'sura_no': 1, 'aya_no': 1, 'aya_text': 'بسم الله'},
            {'sura_no': 2, 'aya_no': 1, 'aya_text': 'الم'},
        ]
        mock_session.get.return_value = mock_resp

        mem_cache = {}
        s1 = seed_db.fetch_kfgqpc(mock_session, 1, 'warsh', mem_cache)
        s2 = seed_db.fetch_kfgqpc(mock_session, 2, 'warsh', mem_cache)

        self.assertEqual(mock_session.get.call_count, 1)
        self.assertEqual(s1[1], 'بسم الله')
        self.assertEqual(s2[1], 'الم')

    def test_kfgqpc_supports_sora_key_for_hafs_v18(self):
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {'sora': 1, 'aya_no': 1, 'aya_text': 'بِسۡمِ ٱللَّهِ ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ\xa0١'},
            {'sora': 2, 'aya_no': 1, 'aya_text': 'الٓمٓ\xa0١'},
        ]
        mock_session.get.return_value = mock_resp

        mem_cache = {}
        s1 = seed_db.fetch_kfgqpc(mock_session, 1, 'hafs', mem_cache)
        self.assertEqual(s1[1], 'بِسۡمِ ٱللَّهِ ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ\xa0١')

        fake_cache = MagicMock()
        fake_cache.get.return_value = None
        with patch('services.qiraat.get_cache', return_value=fake_cache):
            ayahs, err = qiraat_svc.fetch_kfgqpc_ayahs(mock_session, 2, 'hafs')
        self.assertIsNone(err)
        self.assertEqual(ayahs[1], 'الٓمٓ\xa0١')

    def test_seed_resumes_partially_populated_surah_without_force(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            tmp_db = Path(tmpdir) / 'partial.db'
            db_mod.init_db(tmp_db)
            conn = db_mod.get_db_connection(tmp_db)
            try:
                # Only 1 ayah inserted for Al-Fatiha (expects 7)
                conn.execute("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (1, 1, 'hafs', 'partial')")
                conn.commit()
            finally:
                conn.close()

            fake_kfgqpc = {i: f'ayah-{i}' for i in range(1, 8)}

            def _fake_preload(_sess, text_id, mem_cache):
                mem_cache[text_id] = {1: fake_kfgqpc}
                return mem_cache[text_id]

            with patch.object(seed_db, 'DB_PATH', tmp_db), \
                 patch.object(seed_db, 'build_http_session', return_value=MagicMock()), \
                 patch.object(seed_db, 'load_kfgqpc_by_surah', side_effect=_fake_preload) as mock_preload, \
                 patch.object(seed_db, 'fetch_qiraa_ayahs', return_value=fake_kfgqpc):
                seed_db.seed(start_surah=1, end_surah=1, pause=0, qiraa_filter={'hafs'}, force=False)
                mock_preload.assert_called_once()

            conn = db_mod.get_db_connection(tmp_db)
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM ayahs WHERE surah=1 AND qiraa='hafs'").fetchone()[0]
                self.assertEqual(cnt, 7)
            finally:
                conn.close()

    def test_qa001_non_kufi_non_kfgqpc_partial_resume_and_single_kfgqpc_retry(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            tmp_db = Path(tmpdir) / 'qa001.db'
            db_mod.init_db(tmp_db)
            conn = db_mod.get_db_connection(tmp_db)
            try:
                conn.execute("INSERT INTO ayahs (surah, ayah, qiraa, text) VALUES (1, 1, 'hisham', 'partial')")
                conn.commit()
            finally:
                conn.close()

            full_fatiha = {i: f'hisham-{i}' for i in range(1, 8)}
            with patch.object(seed_db, 'DB_PATH', tmp_db), \
                 patch.object(seed_db, 'build_http_session', return_value=MagicMock()), \
                 patch.object(seed_db, 'fetch_qiraa_ayahs', return_value=full_fatiha):
                seed_db.seed(start_surah=1, end_surah=1, pause=0, qiraa_filter={'hisham'}, force=False)

            conn = db_mod.get_db_connection(tmp_db)
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM ayahs WHERE surah=1 AND qiraa='hisham'").fetchone()[0]
                self.assertEqual(cnt, 7)
            finally:
                conn.close()

            # Single failed KFGQPC preload must not retry across every surah (114x)
            with patch.object(seed_db, 'DB_PATH', tmp_db), \
                 patch.object(seed_db, 'build_http_session', return_value=MagicMock()), \
                 patch.object(seed_db, 'load_kfgqpc_by_surah', side_effect=requests.RequestException('down')) as mock_preload:
                seed_db.seed(start_surah=1, end_surah=5, pause=0, qiraa_filter={'hafs'}, force=False)
                self.assertEqual(mock_preload.call_count, 1)

    def test_qa001_bool_bounds_and_whitespace_rejection(self):
        self.assertIsNone(seed_db._to_int(True))
        self.assertIsNone(seed_db._to_int(False))

        mock_session = MagicMock()
        self.assertEqual(seed_db.fetch_alquran(mock_session, True, 'quran-uthmani'), {})
        self.assertEqual(seed_db.fetch_alquran(mock_session, 0, 'quran-uthmani'), {})
        self.assertEqual(seed_db.fetch_alquran(mock_session, 115, 'quran-uthmani'), {})
        self.assertEqual(seed_db.fetch_fawaz(mock_session, False, 'ara-x'), {})
        self.assertEqual(seed_db.fetch_kfgqpc(mock_session, True, 'hafs', {}), {})
        mock_session.get.assert_not_called()

        # Payload-level bool, out-of-bounds, and whitespace rows are ignored
        resp_aq = MagicMock()
        resp_aq.json.return_value = {
            'data': {'ayahs': [
                {'numberInSurah': True, 'text': 'valid'},
                {'numberInSurah': 0, 'text': 'valid'},
                {'numberInSurah': 1, 'text': '   \t  '},
                {'numberInSurah': 2, 'text': '  آية صحيحة  '},
            ]},
        }
        mock_session.get.return_value = resp_aq
        self.assertEqual(seed_db.fetch_alquran(mock_session, 1, 'quran-uthmani'), {2: 'آية صحيحة'})

        resp_kfg = MagicMock()
        resp_kfg.json.return_value = [
            {'sura_no': True, 'aya_no': 1, 'aya_text': 'bad'},
            {'sura_no': 115, 'aya_no': 1, 'aya_text': 'bad'},
            {'sura_no': 1, 'aya_no': False, 'aya_text': 'bad'},
            {'sura_no': 1, 'aya_no': 1, 'aya_text': '   '},
            {'sura_no': 1, 'aya_no': 1, 'aya_text': '  الحمد لله  '},
        ]
        mock_session.get.return_value = resp_kfg
        by_surah = seed_db.load_kfgqpc_by_surah(mock_session, 'hafs', {})
        self.assertEqual(by_surah, {1: {1: 'الحمد لله'}})

        # db.seed_variants_from_file & db.seed_count_notes_from_file reject bool/bounds/whitespace
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            tmp_db = Path(tmpdir) / 'seed_check.db'
            db_mod.init_db(tmp_db)
            v_file = Path(tmpdir) / 'variants.json'
            n_file = Path(tmpdir) / 'notes.json'
            v_file.write_text(json.dumps([
                {'surah': True, 'ayah': 1, 'qiraa': 'hafs', 'variant_text': 'x'},
                {'surah': 115, 'ayah': 1, 'qiraa': 'hafs', 'variant_text': 'x'},
                {'surah': 1, 'ayah': 1, 'qiraa': '   ', 'variant_text': 'x'},
                {'surah': 1, 'ayah': 1, 'qiraa': 'hafs', 'variant_text': '   '},
                {'surah': 1, 'ayah': 4, 'qiraa': 'warsh', 'variant_text': 'مَلِكِ', 'hafs_word': 'مَـٰلِكِ'},
            ]), encoding='utf-8')
            n_file.write_text(json.dumps([
                {'surah': False, 'kufi_ayah': 1, 'counting_system': 'kufi', 'boundary_type': 'end'},
                {'surah': 0, 'kufi_ayah': 1, 'counting_system': 'kufi', 'boundary_type': 'end'},
                {'surah': 1, 'kufi_ayah': 1, 'counting_system': '  ', 'boundary_type': 'end'},
                {'surah': 2, 'kufi_ayah': 1, 'counting_system': 'madani-last', 'boundary_type': 'end', 'anchor_word': 'الم'},
            ]), encoding='utf-8')
            conn = db_mod.get_db_connection(tmp_db)
            try:
                v_added = db_mod.seed_variants_from_file(conn, v_file)
                n_added = db_mod.seed_count_notes_from_file(conn, n_file)
                self.assertEqual(v_added, 1)
                self.assertEqual(n_added, 1)
            finally:
                conn.close()


if __name__ == '__main__':
    unittest.main()
