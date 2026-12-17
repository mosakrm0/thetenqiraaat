import concurrent.futures
import hashlib
import json
import logging
import re
import sqlite3
import threading

import requests

from config import (
    DATA_DIR,
    KFGQPC_CACHE_TTL_SEC,
    KFGQPC_JSON_URLS,
    QIRAAT,
    QIRAAT_AYAH_MAP_URL,
    QIRAAT_BY_KEY,
    QIRAAT_NOTES_URL,
    QURAN_DATA_PAGES_URL,
    REQUEST_TIMEOUT,
)
from services.http_client import get_cache, get_http_session
from services.qf_qiraat import qf_get_chapter_variants

logger = logging.getLogger(__name__)


def _norm_basmala_word(w: str) -> str:
    s = re.sub(r'[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]', '', w)
    return s.replace('ٱ', 'ا').replace('أ', 'ا').replace('إ', 'ا')


def clean_ayah_text(surah_id: int, ayah_num: int, text: str, strip_basmala: bool = False) -> str:
    s = str(text or '').lstrip('\ufeff').strip()
    s = re.sub(r'[\u00A0\s]+[٠-٩0-9۞۩]+$', '', s).strip()
    if strip_basmala and ayah_num == 1 and surah_id not in (1, 9):
        words = s.split()
        if len(words) > 4 and [_norm_basmala_word(w) for w in words[:4]] == ['بسم', 'الله', 'الرحمن', 'الرحيم']:
            s = ' '.join(words[4:]).strip()
    return s


def extract_ayahs(source: str, payload: dict) -> dict[int, str]:
    ayah_map: dict[int, str] = {}
    if not isinstance(payload, dict):
        return ayah_map
    if source == 'fawaz':
        items = payload.get('chapter')
        if not isinstance(items, list):
            return ayah_map
        for item in items:
            if not isinstance(item, dict):
                continue
            verse = item.get('verse')
            text = item.get('text')
            if isinstance(verse, int) and isinstance(text, str):
                ayah_map[verse] = text
    else:
        data = payload.get('data')
        items = data.get('ayahs') if isinstance(data, dict) else None
        if not isinstance(items, list):
            return ayah_map
        for item in items:
            if not isinstance(item, dict):
                continue
            verse = item.get('numberInSurah')
            text = item.get('text')
            if isinstance(verse, int) and isinstance(text, str):
                ayah_map[verse] = text
    return ayah_map


def _kfgqpc_to_int(value) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        value = value.strip()
        if value.isdigit():
            return int(value)
    return None


_kfgqpc_locks_guard = threading.Lock()
_kfgqpc_locks: dict[str, threading.Lock] = {}


def _get_kfgqpc_lock(text_id: str) -> threading.Lock:
    with _kfgqpc_locks_guard:
        lock = _kfgqpc_locks.get(text_id)
        if lock is None:
            lock = threading.Lock()
            _kfgqpc_locks[text_id] = lock
        return lock


def _kfgqpc_get_rows(session: requests.Session, text_id: str) -> tuple[list | None, str | None]:
    url = KFGQPC_JSON_URLS.get(text_id)
    if not url:
        return None, f'Unsupported KFGQPC textId: {text_id}'

    cache = get_cache()
    cache_key = f'kfgqpc_json_{text_id}'
    cached = cache.get(cache_key)
    if isinstance(cached, list):
        return cached, None

    with _get_kfgqpc_lock(text_id):
        cached = cache.get(cache_key)
        if isinstance(cached, list):
            return cached, None

        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
        except requests.RequestException as exc:
            return None, f'Network error: {exc}'
        except ValueError as exc:
            return None, f'Invalid JSON: {exc}'

        if not isinstance(payload, list):
            return None, 'KFGQPC payload is not a list'

        cache.set(cache_key, payload, expire=KFGQPC_CACHE_TTL_SEC)
        return payload, None


def fetch_kfgqpc_ayahs(session: requests.Session, surah_id: int, text_id: str) -> tuple[dict[int, str], str | None]:
    rows, err = _kfgqpc_get_rows(session, text_id)
    if err:
        return {}, err

    ayah_map: dict[int, str] = {}
    target_surah = int(surah_id)
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw_sura = row.get('sura_no') if row.get('sura_no') is not None else row.get('sora')
        sura_no = _kfgqpc_to_int(raw_sura)
        if sura_no != target_surah:
            continue
        ayah_no = _kfgqpc_to_int(row.get('aya_no'))
        aya_text = row.get('aya_text')
        if isinstance(ayah_no, int) and isinstance(aya_text, str) and aya_text:
            ayah_map[ayah_no] = aya_text

    if not ayah_map:
        return {}, 'No ayahs found for this surah in KFGQPC dataset'
    return ayah_map, None


def fetch_qiraa_ayahs(surah_id: int, qiraa: dict) -> tuple[dict[int, str], str | None]:
    session = get_http_session()
    if qiraa['source'] == 'kfgqpc':
        return fetch_kfgqpc_ayahs(session, surah_id, qiraa['textId'])
    if qiraa['source'] == 'fawaz':
        url = f"https://cdn.jsdelivr.net/gh/fawazahmed0/quran-api@1/editions/{qiraa['textId']}/{surah_id}.json"
    else:
        url = f"https://api.alquran.cloud/v1/surah/{surah_id}/{qiraa['textId']}"
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as exc:
        return {}, f'Network error: {exc}'
    except ValueError as exc:
        return {}, f'Invalid JSON: {exc}'
    ayah_map = extract_ayahs(qiraa['source'], payload)
    if not ayah_map:
        return {}, 'No ayahs returned from source'
    return ayah_map, None


def fetch_external_and_store(surah_id: int, conn: sqlite3.Connection, qiraa_keys: list[str]) -> dict[str, dict]:
    c = conn.cursor()
    status_map: dict[str, dict] = {}
    key_set = set(qiraa_keys)
    tasks = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as executor:
        for q in QIRAAT:
            if q['key'] not in key_set:
                continue
            tasks.append((q, executor.submit(fetch_qiraa_ayahs, surah_id, q)))

        fut_timeout = REQUEST_TIMEOUT * 2 + 5
        for q, future in tasks:
            try:
                ayah_map, err = future.result(timeout=fut_timeout)
                if err:
                    status_map[q['key']] = {'fetch_status': 'error', 'error': err}
                    logger.warning('Fetch failed for %s (surah %s): %s', q['key'], surah_id, err)
                    continue

                before = conn.total_changes
                c.executemany(
                    'INSERT OR IGNORE INTO ayahs (surah, ayah, qiraa, text) VALUES (?, ?, ?, ?)',
                    [(surah_id, ayah_num, q['key'], text) for ayah_num, text in sorted(ayah_map.items())],
                )
                conn.commit()
                inserted = conn.total_changes - before
                status_map[q['key']] = {
                    'fetch_status': 'fetched' if inserted > 0 else 'cached',
                    'error': None,
                }
            except (
                concurrent.futures.CancelledError,
                concurrent.futures.TimeoutError,
                requests.RequestException,
                sqlite3.Error,
                RuntimeError,
                TypeError,
                ValueError,
            ) as exc:
                if isinstance(exc, sqlite3.Error):
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                status_map[q['key']] = {'fetch_status': 'error', 'error': str(exc)}
                logger.warning('Fetch exception for %s (surah %s): %s', q['key'], surah_id, exc)

    return status_map


def get_surah_variants_with_meta(
    conn: sqlite3.Connection,
    surah_id: int,
    qiraa_keys: list[str] | None = None,
    include_qf: bool = True,
    separate_shared: bool = False,
) -> tuple[dict[str, dict[int, list[dict]]], dict]:
    """
    Return `({qiraa_key: {ayah_num: [variant_dict, ...]}}, qf_meta)`
    merging live Quran Foundation Qira'at v4 variants (when enabled) with
    local SQLite `qiraat_variants` (`curated` + `shatibiyyah_durrah`).
    """
    if qiraa_keys:
        qiraa_keys = list(dict.fromkeys(qiraa_keys))
    c = conn.cursor()
    if qiraa_keys:
        query_keys = [*qiraa_keys, '_all']
        placeholders = ','.join('?' for _ in query_keys)
        c.execute(
            f'''SELECT ayah, qiraa, hafs_word, variant_text, note, rule_type, source
                FROM qiraat_variants
                WHERE surah = ? AND qiraa IN ({placeholders})
                ORDER BY ayah, id''',
            [surah_id, *query_keys],
        )
    else:
        c.execute(
            '''SELECT ayah, qiraa, hafs_word, variant_text, note, rule_type, source
               FROM qiraat_variants
               WHERE surah = ?
               ORDER BY ayah, id''',
            (surah_id,),
        )

    local_out: dict[str, dict[int, list[dict]]] = {}
    all_notes: dict[int, list[dict]] = {}
    for row in c.fetchall():
        item = {
            'hafs_word':    row['hafs_word'] or '',
            'variant_text': row['variant_text'] or '',
            'note':         row['note'] or '',
            'rule_type':    row['rule_type'] or 'farsh',
            'source':       row['source'] or 'curated',
        }
        if row['qiraa'] == '_all':
            all_notes.setdefault(int(row['ayah']), []).append(item)
        else:
            q_map = local_out.setdefault(row['qiraa'], {})
            q_map.setdefault(int(row['ayah']), []).append(item)

    if all_notes and not separate_shared:
        target_keys = qiraa_keys or [q['key'] for q in QIRAAT]
        for qk in target_keys:
            q_map = local_out.setdefault(qk, {})
            for ayah_num, items in all_notes.items():
                q_map.setdefault(ayah_num, []).extend(items)

    qf_out: dict[str, dict[int, list[dict]]] = {}
    qf_meta: dict = {'enabled': False, 'status': 'disabled'}
    if include_qf:
        qf_out, qf_meta = qf_get_chapter_variants(surah_id, qiraa_keys)
    if separate_shared and all_notes:
        qf_meta = {
            **qf_meta,
            'shared_variants': {str(k): v for k, v in sorted(all_notes.items())},
        }

    merged: dict[str, dict[int, list[dict]]] = {}
    all_qiraa_keys = set(local_out) | set(qf_out)
    for qk in all_qiraa_keys:
        local_ayahs = local_out.get(qk, {})
        qf_ayahs = qf_out.get(qk, {})
        merged_ayahs: dict[int, list[dict]] = {}
        for ayah_num in set(local_ayahs) | set(qf_ayahs):
            combined = [
                *qf_ayahs.get(ayah_num, []),
                *[it for it in local_ayahs.get(ayah_num, []) if it.get('source') == 'curated'],
                *[it for it in local_ayahs.get(ayah_num, []) if it.get('source') != 'curated'],
            ]
            seen_sig: set[tuple] = set()
            deduped = []
            for it in combined:
                if it.get('source') == 'quran_foundation':
                    sig = (
                        'qf',
                        it.get('juncture_id'),
                        it.get('reading_id'),
                        _norm_ar_search(it.get('hafs_word') or ''),
                        _norm_ar_search(it.get('variant_text') or ''),
                    )
                else:
                    norm_note = _norm_ar_search(it.get('note') or '')
                    note_digest = hashlib.sha1(norm_note.encode('utf-8')).hexdigest()
                    sig = (
                        'local',
                        _norm_ar_search(it.get('hafs_word') or ''),
                        _norm_ar_search(it.get('variant_text') or ''),
                        note_digest,
                    )
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                deduped.append(it)
            if deduped:
                merged_ayahs[ayah_num] = deduped
        if merged_ayahs:
            merged[qk] = merged_ayahs

    return merged, qf_meta


def get_surah_count_notes(conn: sqlite3.Connection, surah_id: int, qiraa_keys: list[str] | None = None) -> dict[str, dict[int, list[dict]]]:
    """
    Return {qiraa_key: {kufi_ayah: [{boundary_type, anchor_word, note, counting_system}]}}.
    """
    c = conn.cursor()
    c.execute(
        '''SELECT kufi_ayah, counting_system, boundary_type, anchor_word, note
           FROM ayah_count_notes
           WHERE surah = ?
           ORDER BY kufi_ayah, id''',
        (surah_id,),
    )
    by_system: dict[str, dict[int, list[dict]]] = {}
    for row in c.fetchall():
        sys_map = by_system.setdefault(row['counting_system'], {})
        sys_map.setdefault(int(row['kufi_ayah']), []).append({
            'counting_system': row['counting_system'],
            'boundary_type':   row['boundary_type'],
            'anchor_word':     row['anchor_word'] or '',
            'note':            row['note'] or '',
        })

    target_keys = qiraa_keys or [q['key'] for q in QIRAAT]
    result: dict[str, dict[int, list[dict]]] = {}
    for qk in target_keys:
        meta = QIRAAT_BY_KEY.get(qk)
        if not meta:
            continue
        cs = meta.get('countingSystem')
        if cs and cs in by_system:
            result[qk] = by_system[cs]
    return result


def sync_ayah_map_from_github(conn: sqlite3.Connection) -> int:
    """
    Download quranpedia/qiraat-ayah-map boundary primitives JSON and store
    entries into ayah_count_notes.
    """
    session = get_http_session()
    resp = session.get(QIRAAT_AYAH_MAP_URL, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    surahs = payload.get('surahs') if isinstance(payload, dict) else None
    if not isinstance(surahs, dict):
        raise TypeError('Invalid qiraat-ayah-map JSON structure')

    tuples = []
    for surah_str, ayahs_obj in surahs.items():
        if not str(surah_str).isdigit() or not isinstance(ayahs_obj, dict):
            continue
        surah_num = int(surah_str)
        for ayah_str, boundary_obj in ayahs_obj.items():
            if not str(ayah_str).isdigit() or not isinstance(boundary_obj, dict):
                continue
            ayah_num = int(ayah_str)

            end_obj = boundary_obj.get('end')
            if isinstance(end_obj, dict):
                word = str(end_obj.get('word') or '').strip()
                tuples.extend(
                    (
                        surah_num, ayah_num, str(sys_name).strip(), 'end', word,
                        f'تُعدّ «{word}» رأس آية في هذا العد' if word else '',
                    )
                    for sys_name in end_obj.get('counted_by') or []
                )

            for internal_obj in boundary_obj.get('internal') or []:
                if not isinstance(internal_obj, dict):
                    continue
                word = str(internal_obj.get('word') or '').strip()
                tuples.extend(
                    (
                        surah_num, ayah_num, str(sys_name).strip(), 'internal', word,
                        f'يُفصل عند «{word}» كرأس آية داخل الآية الكوفية' if word else '',
                    )
                    for sys_name in internal_obj.get('counted_by') or []
                )

    if not tuples:
        return 0
    before = conn.total_changes
    conn.executemany(
        '''INSERT OR IGNORE INTO ayah_count_notes
           (surah, kufi_ayah, counting_system, boundary_type, anchor_word, note)
           VALUES (?, ?, ?, ?, ?, ?)''',
        tuples,
    )
    conn.commit()
    return conn.total_changes - before


def _ar_digits_to_ascii(text: str) -> str:
    trans = str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789')
    return str(text or '').translate(trans)


def _norm_ar_search(text: str) -> str:
    s = _ar_digits_to_ascii(text)
    s = re.sub(r'[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]', '', s)
    s = s.replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ٱ', 'ا')
    s = s.replace('ى', 'ي').replace('ة', 'ه')
    s = re.sub(r'[^\w\s\u0600-\u06FF]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


_SURAH_NAMES_NORM: dict[str, int] | None = None
_surah_names_lock = threading.Lock()


def _get_surah_name_map() -> dict[str, int]:
    global _SURAH_NAMES_NORM
    if _SURAH_NAMES_NORM is not None:
        return _SURAH_NAMES_NORM
    with _surah_names_lock:
        if _SURAH_NAMES_NORM is not None:
            return _SURAH_NAMES_NORM
        local_map: dict[str, int] = {}
        try:
            items = json.loads((DATA_DIR / 'surahs.json').read_text(encoding='utf-8'))
            for s in items:
                nm = _norm_ar_search(s.get('name') or '')
                nm_no_sura = re.sub(r'^سوره\s*', '', nm).strip()
                if nm_no_sura:
                    local_map[nm_no_sura] = int(s['number'])
                if nm:
                    local_map[nm] = int(s['number'])
        except (KeyError, OSError, TypeError, ValueError) as exc:
            logger.debug('Failed to load surahs.json for name map: %s', exc)
        _SURAH_NAMES_NORM = local_map
    return _SURAH_NAMES_NORM


def _has_ar_token(text: str, pat: str) -> bool:
    return bool(re.search(rf'(?:^|\s)(?:و|ل|ف|ب|ك|لل)?{re.escape(pat)}(?:\s|$)', text))


def _match_riwayat_in_note(note_text: str) -> list[str]:
    """Identify canonical riwayat keys referenced in an Arabic Qiraat farsh/usul note."""
    clean_note = re.sub(r'\([^)]*\)', ' ', str(note_text or ''))
    norm = _norm_ar_search(clean_note)
    matched: set[str] = set()

    if any(p in norm for p in ('لجميع القراء', 'لكل القراء', 'عند الجميع', 'اتفق القراء')) or any(
        _has_ar_token(norm, p) for p in ('الباقون', 'الباقين', 'باقي القراء')
    ):
        return ['_all']

    rawi_patterns = [
        ('qaloon',        ['قالون']),
        ('warsh',         ['ورش']),
        ('bazzi',         ['البزي', 'بزي']),
        ('qumbul',        ['قنبل']),
        ('douri',         ['الدوري عن ابي عمرو', 'دوري ابي عمرو', 'الدوري البصري']),
        ('susi',          ['السوسي', 'سوسي']),
        ('hisham',        ['هشام']),
        ('ibn_dhakwan',   ['ابن ذكوان', 'ذكوان']),
        ('shouba',        ['شعبه']),
        ('hafs',          ['حفص', 'حفصا']),
        ('khalaf_hamzah', ['خلف عن حمزه']),
        ('khallad',       ['خلاد']),
        ('harith',        ['ابو الحارث', 'ابي الحارث', 'الحارث']),
        ('douri_kisai',   ['الدوري عن الكسائي', 'دوري الكسائي']),
        ('wardan',        ['ابن وردان', 'وردان']),
        ('ibn_jammaz',    ['ابن جماز', 'جماز']),
        ('ruways',        ['رويس']),
        ('rawh',          ['روح']),
        ('ishaq',         ['اسحاق']),
        ('idris',         ['ادريس']),
    ]
    for key, pats in rawi_patterns:
        if any((p in norm if ' ' in p else _has_ar_token(norm, p)) for p in pats):
            matched.add(key)

    # Generic الدوري (applies to both Abu Amr and Al-Kisa'i only if neither specific phrase matched)
    if (_has_ar_token(norm, 'الدوري') or _has_ar_token(norm, 'دوري')) and 'douri' not in matched and 'douri_kisai' not in matched:
        matched.update(['douri', 'douri_kisai'])

    if any(p in norm for p in ('خلف وخلاد', 'خلف و خلاد', 'خلاد وخلف', 'خلاد و خلف')):
        matched.update(['khalaf_hamzah', 'khallad'])

    # Remove specific "rawi of imam" and "disagreement (بخلف)" phrases before matching whole-Imam patterns
    group_norm = norm
    if 'حمزه' in norm:
        for phrase in ('من طريق خلف', 'طريق خلف'):
            group_norm = group_norm.replace(phrase, ' ')
    for phrase in (
        'الدوري عن ابي عمرو', 'دوري ابي عمرو',
        'الدوري عن الكسائي', 'دوري الكسائي',
        'خلف عن حمزه', 'خلاد عن حمزه', 'لخلف عن حمزه',
        'خلف وخلاد', 'خلف و خلاد', 'خلاد وخلف', 'خلاد و خلف',
        'ابو الحارث عن الكسائي', 'ابي الحارث عن الكسائي',
        'اسحاق عن خلف', 'ادريس عن خلف',
        'بخلف عنه', 'بخلف عنهم', 'بخلف له', 'بخلف فيها', 'بخلف في', 'بخلفه', 'بخلف',
        'بلا خلف', 'من غير خلف', 'الخلف',
    ):
        group_norm = group_norm.replace(phrase, ' ')

    group_patterns = [
        (['نافع'],                       ['qaloon', 'warsh']),
        (['ابن كثير'],                   ['bazzi', 'qumbul']),
        (['ابو عمرو', 'ابي عمرو', 'ابوعمرو'], ['douri', 'susi']),
        (['ابن عامر', 'الشامي'],         ['hisham', 'ibn_dhakwan']),
        (['عاصم'],                       ['shouba', 'hafs']),
        (['حمزه'],                       ['khalaf_hamzah', 'khallad']),
        (['الكسائي'],                    ['harith', 'douri_kisai']),
        (['ابو جعفر', 'ابي جعفر', 'ابوجعفر'], ['wardan', 'ibn_jammaz']),
        (['يعقوب'],                      ['ruways', 'rawh']),
        (['خلف العاشر', 'خلف في اختياره', 'خلف البزار', 'الامام العاشر'], ['ishaq', 'idris']),
        (['اصحاب الدره', 'القراء الثلاثه'], ['wardan', 'ibn_jammaz', 'ruways', 'rawh', 'ishaq', 'idris']),
        (['الكوفيون', 'الكوفيين'],       ['shouba', 'hafs', 'khalaf_hamzah', 'khallad', 'harith', 'douri_kisai', 'ishaq', 'idris']),
        (['المدنيان'],                   ['qaloon', 'warsh', 'wardan', 'ibn_jammaz']),
        (['الحرميان'],                   ['qaloon', 'warsh', 'bazzi', 'qumbul']),
        (['البصريان'],                   ['douri', 'susi', 'ruways', 'rawh']),
    ]
    for pats, keys in group_patterns:
        if any((p in group_norm if ' ' in p else _has_ar_token(group_norm, p)) for p in pats):
            matched.update(keys)
    if _has_ar_token(group_norm, 'العاشر') or _has_ar_token(group_norm, 'خلف'):
        matched.update(['ishaq', 'idris'])

    return sorted(matched)


def parse_qiraat_notes_pages(notes_payload: dict, quran_pages_payload: dict) -> list[tuple]:
    """
    Parse QZTA/qiraat-api qiraat-notes.json (604 pages) + quran-data.json page->verses map
    into tuples ready for qiraat_variants:
      (surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
    """
    page_verses: dict[int, list[tuple[int, int, str]]] = {}
    for p_obj in quran_pages_payload.get('pages') or []:
        if not isinstance(p_obj, dict) or not p_obj.get('page'):
            continue
        p_num = int(p_obj['page'])
        v_list = [
            (
                int(v['chapter']),
                int(v['number']),
                _norm_ar_search(v.get('text') or ''),
            )
            for v in p_obj.get('verses') or []
            if isinstance(v, dict) and v.get('chapter') and v.get('number')
        ]
        if v_list:
            page_verses[p_num] = v_list

    surah_map = _get_surah_name_map()
    tuples: list[tuple] = []

    for p_entry in notes_payload.get('pages') or []:
        if not isinstance(p_entry, dict) or not p_entry.get('page'):
            continue
        p_num = int(p_entry['page'])
        verses_on_page = page_verses.get(p_num) or []
        if not verses_on_page:
            continue

        surahs_on_page = sorted({v[0] for v in verses_on_page})
        current_surah = surahs_on_page[0]

        for rule_type, field in (('farsh', 'farsh'), ('usul', 'usul')):
            for raw_note in p_entry.get(field) or []:
                note_str = str(raw_note or '').strip()
                if not note_str:
                    continue

                norm_line = _norm_ar_search(note_str)
                # Update current_surah on surah headers ("سورة الإخلاص", "سورةالناس", etc.)
                if norm_line.startswith('سوره'):
                    rest = re.sub(r'^سوره\s*', '', norm_line).strip()
                    if rest:
                        found_surah = None
                        for s_id in surahs_on_page:
                            for nm, mapped_id in surah_map.items():
                                if mapped_id == s_id and (nm == rest or nm in rest or rest in nm):
                                    found_surah = s_id
                                    break
                            if found_surah is not None:
                                current_surah = found_surah
                                break
                    continue

                # Skip section/noise headers
                if norm_line in ('من الاصول', 'الاصول', 'فرش الحروف') or (len(norm_line) < 18 and ':' not in note_str and '(' not in note_str):
                    continue

                ascii_note = _ar_digits_to_ascii(note_str)
                target_coords: list[tuple[int, int]] = []

                # Tier 1: Explicit ayah number(s) at start (handles -, –, ـ, _, :, .)
                head_match = re.match(r'^([0-9،,\s]+)\s*[-–ـ_:\.]\s*(.*)$', ascii_note)
                if not head_match:
                    head_match = re.match(r'^\(\s*[-–ـ]\s*([0-9،,\s]+)', ascii_note)

                if head_match:
                    nums = [int(n) for n in re.findall(r'\d+', head_match.group(1))]
                    for n in nums:
                        in_cur = [(s, a) for (s, a, _) in verses_on_page if s == current_surah and a == n]
                        if in_cur:
                            target_coords.extend(in_cur)
                        else:
                            target_coords.extend((s, a) for (s, a, _) in verses_on_page if a == n)

                # Tier 2: Match parenthesized word(s) against actual verses on this page
                paren_words = [w.strip() for w in re.findall(r'\(([^)]{1,60})\)', note_str) if w.strip()]
                if not target_coords and paren_words:
                    for pw in paren_words:
                        pw_norm = _norm_ar_search(pw)
                        if len(pw_norm) < 2:
                            continue
                        cur_hits = [(s, a) for (s, a, txt) in verses_on_page if s == current_surah and pw_norm in txt]
                        if cur_hits:
                            target_coords.extend(cur_hits)
                        else:
                            target_coords.extend((s, a) for (s, a, txt) in verses_on_page if pw_norm in txt)

                # Tier 3: Never blindly dump unmatched notes onto Ayah 1
                if not target_coords:
                    continue

                # Deduplicate target coordinates preserving order
                seen_coords: set[tuple[int, int]] = set()
                unique_coords = []
                for coord in target_coords:
                    if coord not in seen_coords:
                        seen_coords.add(coord)
                        unique_coords.append(coord)

                riwayat_keys = _match_riwayat_in_note(note_str)
                if not riwayat_keys:
                    continue
                if len(riwayat_keys) >= 10:
                    riwayat_keys = ['_all']

                hafs_word = paren_words[0] if paren_words else ''
                variant_text = '' if hafs_word else ('أصول القراءة' if rule_type == 'usul' else 'فرش الحروف')

                for s_id, a_id in unique_coords:
                    tuples.extend(
                        (
                            s_id, a_id, rk, hafs_word, variant_text,
                            note_str, rule_type, 'shatibiyyah_durrah',
                        )
                        for rk in riwayat_keys
                    )

    return tuples


def sync_qiraat_notes_from_github(conn: sqlite3.Connection) -> int:
    """Download 604-page Ten-Qiraat Farsh & Usul notes and store into qiraat_variants."""
    session = get_http_session()
    notes_resp = session.get(QIRAAT_NOTES_URL, timeout=max(REQUEST_TIMEOUT, 20))
    notes_resp.raise_for_status()
    pages_resp = session.get(QURAN_DATA_PAGES_URL, timeout=max(REQUEST_TIMEOUT, 20))
    pages_resp.raise_for_status()

    tuples = parse_qiraat_notes_pages(notes_resp.json(), pages_resp.json())
    if not tuples:
        return 0

    conn.execute("DELETE FROM qiraat_variants WHERE source = 'shatibiyyah_durrah'")
    before = conn.total_changes
    conn.executemany(
        '''INSERT OR IGNORE INTO qiraat_variants
           (surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        tuples,
    )
    conn.commit()
    return conn.total_changes - before
