import unittest
from unittest.mock import MagicMock, patch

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


if __name__ == '__main__':
    unittest.main()
