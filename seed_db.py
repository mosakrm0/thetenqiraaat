"""
seed_db.py — pre-populates quran.db with Quranic text, variant notes, and
ayah-counting boundary notes for all 20 riwayat (the Ten Qiraat).

Caches KFGQPC full-Quran JSON downloads in memory so each dataset is fetched
at most once per run instead of 114 times.
"""
import argparse
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

sys.path.insert(0, str(Path(__file__).parent))
from config import DATA_DIR, DB_PATH, KFGQPC_JSON_URLS, QIRAAT
from db import (
    get_db_connection,
    init_db,
    seed_count_notes_from_file,
    seed_variants_from_file,
)
from services.qiraat import sync_ayah_map_from_github, sync_qiraat_notes_from_github

REQUEST_TIMEOUT = 15
REQUEST_RETRIES = 2

logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)


def build_http_session():
    retry = Retry(
        total=REQUEST_RETRIES,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=('GET',),
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    session = requests.Session()
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    return session


def _to_int(v):
    if type(v) is int:
        return v
    if isinstance(v, str):
        v = v.strip()
        if v.isdigit():
            return int(v)
    return None


def fetch_alquran(session, surah, text_id):
    sura_no = _to_int(surah)
    if type(sura_no) is not int or not (1 <= sura_no <= 114):
        return {}
    url = f"https://api.alquran.cloud/v1/surah/{sura_no}/{text_id}"
    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    ayahs = {}
    for ayah in data.get('data', {}).get('ayahs', []):
        if not isinstance(ayah, dict):
            continue
        verse = ayah.get('numberInSurah')
        text = ayah.get('text')
        if type(verse) is int and verse >= 1 and isinstance(text, str):
            cleaned = text.strip()
            if cleaned:
                ayahs[verse] = cleaned
    return ayahs


def fetch_fawaz(session, surah, text_id):
    sura_no = _to_int(surah)
    if type(sura_no) is not int or not (1 <= sura_no <= 114):
        return {}
    url = f"https://cdn.jsdelivr.net/gh/fawazahmed0/quran-api@1/editions/{text_id}/{sura_no}.json"
    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    ayahs = {}
    for ayah in data.get('chapter', []):
        if not isinstance(ayah, dict):
            continue
        verse = ayah.get('verse')
        text = ayah.get('text')
        if type(verse) is int and verse >= 1 and isinstance(text, str):
            cleaned = text.strip()
            if cleaned:
                ayahs[verse] = cleaned
    return ayahs


def load_kfgqpc_by_surah(session, text_id, mem_cache: dict) -> dict[int, dict[int, str]]:
    """
    Download and parse a KFGQPC JSON file once, returning {surah_no: {aya_no: text}}.
    """
    if text_id in mem_cache:
        return mem_cache[text_id]

    url = KFGQPC_JSON_URLS.get(text_id)
    if not url:
        raise ValueError(f'Unsupported KFGQPC text_id: {text_id}')

    logger.info('Downloading KFGQPC dataset for %s (once)...', text_id)
    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise TypeError('KFGQPC JSON payload is not a list')

    by_surah: dict[int, dict[int, str]] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        raw_sura = row.get('sura_no') if row.get('sura_no') is not None else row.get('sora')
        sura_no = _to_int(raw_sura)
        verse = _to_int(row.get('aya_no'))
        text = row.get('aya_text')
        if (
            type(sura_no) is int
            and 1 <= sura_no <= 114
            and type(verse) is int
            and verse >= 1
            and isinstance(text, str)
        ):
            cleaned = text.strip()
            if cleaned:
                by_surah.setdefault(sura_no, {})[verse] = cleaned

    mem_cache[text_id] = by_surah
    return by_surah


def fetch_kfgqpc(session, surah, text_id, mem_cache: dict | None = None):
    sura_no = _to_int(surah)
    if type(sura_no) is not int or not (1 <= sura_no <= 114):
        return {}
    if mem_cache is not None and text_id in mem_cache:
        return mem_cache[text_id].get(sura_no, {})
    cache = mem_cache if mem_cache is not None else {}
    by_surah = load_kfgqpc_by_surah(session, text_id, cache)
    return by_surah.get(sura_no, {})


def fetch_qiraa_ayahs(session, surah, qiraa, kfgqpc_cache: dict):
    if qiraa['source'] == 'kfgqpc':
        return fetch_kfgqpc(session, surah, qiraa['textId'], kfgqpc_cache)
    if qiraa['source'] == 'fawaz':
        return fetch_fawaz(session, surah, qiraa['textId'])
    return fetch_alquran(session, surah, qiraa['textId'])


def _load_expected_surah_counts() -> dict[int, int]:
    path = DATA_DIR / 'surahs.json'
    if not path.exists():
        return {}
    try:
        items = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(items, list):
            return {}
        counts: dict[int, int] = {}
        for s in items:
            if not isinstance(s, dict):
                continue
            num = s.get('number')
            cnt = s.get('numberOfAyahs')
            if type(num) is int and 1 <= num <= 114 and type(cnt) is int and cnt >= 1:
                counts[num] = cnt
        return counts
    except (KeyError, OSError, TypeError, ValueError):
        return {}


def _close_db_connection(conn: sqlite3.Connection):
    try:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE);')
    except sqlite3.Error as err:
        logger.warning('WAL checkpoint failed: %s', err)
    finally:
        conn.close()


def seed(start_surah=1, end_surah=114, pause=0.1, qiraa_filter: set[str] | None = None, force: bool = False):
    kfgqpc_cache: dict = {}
    failed_kfgqpc_ids: set[str] = set()
    kufi_counts = _load_expected_surah_counts()
    conn = get_db_connection(DB_PATH)
    try:
        c = conn.cursor()
        session = build_http_session()
        try:
            for q in QIRAAT:
                if qiraa_filter and q['key'] not in qiraa_filter:
                    continue
                if q.get('fallback') and not qiraa_filter:
                    logger.info('Skipping %s (uses Hafs baseline + variants)', q['key'])
                    continue
                logger.info('Fetching %s (textId=%s, fallback=%s) ...', q['key'], q['textId'], q['fallback'])
                for surah in range(start_surah, end_surah + 1):
                    if not force:
                        c.execute('SELECT COUNT(*) FROM ayahs WHERE surah = ? AND qiraa = ?', (surah, q['key']))
                        existing_cnt = c.fetchone()[0]
                        if q['source'] == 'kfgqpc':
                            if q['textId'] not in kfgqpc_cache and q['textId'] not in failed_kfgqpc_ids:
                                try:
                                    load_kfgqpc_by_surah(session, q['textId'], kfgqpc_cache)
                                except (requests.RequestException, TypeError, ValueError) as err:
                                    failed_kfgqpc_ids.add(q['textId'])
                                    kfgqpc_cache[q['textId']] = {}
                                    logger.warning('Failed to preload KFGQPC dataset for %s: %s', q['key'], err)
                            expected_cnt = len(kfgqpc_cache.get(q['textId'], {}).get(surah, {}))
                        elif q.get('countingSystem') == 'kufi':
                            expected_cnt = kufi_counts.get(surah, 0)
                        else:
                            expected_cnt = 0
                        if expected_cnt > 0 and existing_cnt >= expected_cnt:
                            continue

                    try:
                        ayah_map = fetch_qiraa_ayahs(session, surah, q, kfgqpc_cache)
                    except requests.RequestException as err:
                        if q['source'] == 'kfgqpc':
                            failed_kfgqpc_ids.add(q['textId'])
                            kfgqpc_cache.setdefault(q['textId'], {})
                        logger.warning('Network error for %s surah %s: %s', q['key'], surah, err)
                        continue
                    except (TypeError, ValueError) as err:
                        if q['source'] == 'kfgqpc':
                            failed_kfgqpc_ids.add(q['textId'])
                            kfgqpc_cache.setdefault(q['textId'], {})
                        logger.warning('Parse error for %s surah %s: %s', q['key'], surah, err)
                        continue

                    if not ayah_map:
                        logger.warning('No ayahs for %s surah %s', q['key'], surah)
                        continue

                    if force:
                        c.execute('DELETE FROM ayahs WHERE surah = ? AND qiraa = ?', (surah, q['key']))
                    before = conn.total_changes
                    c.executemany(
                        'INSERT OR IGNORE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                        [(surah, n, q['key'], t) for n, t in sorted(ayah_map.items())],
                    )
                    conn.commit()
                    logger.info('  Surah %s: inserted %s ayahs', surah, conn.total_changes - before)
                    if q['source'] != 'kfgqpc' and pause > 0:
                        time.sleep(pause)
        finally:
            session.close()
    finally:
        _close_db_connection(conn)

    logger.info('Seeding complete.')


def parse_args():
    parser = argparse.ArgumentParser(description='Seed Quran qiraat text and annotations into SQLite.')
    parser.add_argument('--start-surah', type=int, default=1)
    parser.add_argument('--end-surah',   type=int, default=114)
    parser.add_argument('--pause',       type=float, default=0.1)
    parser.add_argument('--qiraat',      type=str, default='', help='Comma-separated qiraa keys to seed')
    parser.add_argument('--force',       action='store_true', help='Overwrite existing ayah rows for the selected qiraat')
    parser.add_argument('--seed-variants', action='store_true', help='Re-import local variants & count notes JSONs')
    parser.add_argument('--sync-ayah-map', action='store_true', help='Sync quranpedia/qiraat-ayah-map from GitHub')
    parser.add_argument('--sync-qiraat-notes', action='store_true', help='Sync 604-page Ten-Qiraat Farsh/Usul notes from GitHub')
    parser.add_argument('--skip-ayahs', action='store_true', help='Skip ayah text seeding')
    return parser.parse_args()


if __name__ == '__main__':
    args = parse_args()
    init_db()

    if args.seed_variants:
        conn = get_db_connection(DB_PATH)
        try:
            v_cnt = seed_variants_from_file(conn)
            n_cnt = seed_count_notes_from_file(conn)
            logger.info('Seeded variants (+%s), count notes (+%s).', v_cnt, n_cnt)
        finally:
            _close_db_connection(conn)

    if args.sync_ayah_map:
        conn = get_db_connection(DB_PATH)
        try:
            added = sync_ayah_map_from_github(conn)
            logger.info('Synced qiraat-ayah-map (+%s rows).', added)
        finally:
            _close_db_connection(conn)

    if args.sync_qiraat_notes:
        conn = get_db_connection(DB_PATH)
        try:
            added = sync_qiraat_notes_from_github(conn)
            logger.info('Synced 604-page qiraat-notes (+%s rows).', added)
        finally:
            _close_db_connection(conn)

    if not args.skip_ayahs:
        start = max(1, min(114, args.start_surah))
        end = max(1, min(114, args.end_surah))
        if start > end:
            start, end = end, start

        q_filter = {x.strip() for x in args.qiraat.split(',') if x.strip()} or None
        seed(start_surah=start, end_surah=end, pause=max(0.0, args.pause), qiraa_filter=q_filter, force=args.force)
