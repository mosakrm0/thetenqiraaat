import logging
import re
import threading
import time
import unicodedata

import requests

import config
from config import IMAMS, QIRAAT, QIRAAT_BY_KEY
from services.http_client import get_cache, get_http_session

logger = logging.getLogger(__name__)

_CACHE_MISS = object()
_HEX_COLOR_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$')
_AR_STRIP_RE = re.compile(r'[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640\u00A0\u200C\u200D\ufeff]')

_qf_qiraat_token_lock = threading.Lock()
_qf_qiraat_token: dict[str, str | float | None] = {'value': None, 'exp': 0.0}

_IMAM_TO_RIWAYAT: dict[str, list[str]] = {}
for _q in QIRAAT:
    _IMAM_TO_RIWAYAT.setdefault(_q['imamKey'], []).append(_q['key'])

_IMAM_ORDER_TO_KEY: dict[int, str] = {int(im['order']): im['key'] for im in IMAMS}


class QFQiraatScopeError(RuntimeError):
    """Raised when the Quran Foundation token lacks the qiraat.read scope (HTTP 403)."""


def qf_qiraat_is_enabled() -> bool:
    """Return True only when QF Qira'at v4 integration is explicitly enabled and configured."""
    return bool(config.QF_QIRAAT_ENABLED and config.QF_CLIENT_ID and config.QF_CLIENT_SECRET)


def qf_qiraat_status() -> dict:
    """Return non-sensitive status metadata for the QF Qira'at v4 integration."""
    return {
        'enabled':     qf_qiraat_is_enabled(),
        'configured':  bool(config.QF_CLIENT_ID and config.QF_CLIENT_SECRET),
        'scope':       config.QF_QIRAAT_SCOPE,
        'environment': 'production',
        'attribution': 'Quran Foundation API v4',
    }


def qf_qiraat_reset_token() -> None:
    """Clear the cached production qiraat.read OAuth2 token (intended for tests)."""
    with _qf_qiraat_token_lock:
        _qf_qiraat_token['value'] = None
        _qf_qiraat_token['exp'] = 0.0


def _qf_qiraat_token_valid() -> bool:
    val = _qf_qiraat_token.get('value')
    exp = float(_qf_qiraat_token.get('exp') or 0.0)
    return bool(val) and (exp - config.QF_TOKEN_BUFFER_SEC) > time.time()


def qf_qiraat_request_token(session: requests.Session) -> tuple[str, float]:
    """Request a production OAuth2 client_credentials token with qiraat.read scope."""
    auth_base = config.QF_AUTH_BASES['production']
    resp = session.post(
        f'{auth_base}/oauth2/token',
        data={'grant_type': 'client_credentials', 'scope': config.QF_QIRAAT_SCOPE},
        auth=(config.QF_CLIENT_ID, config.QF_CLIENT_SECRET),
        timeout=config.REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    access_token = payload.get('access_token')
    if not access_token:
        raise ValueError('QF Qiraat token response missing access_token')
    expires_in = max(60, int(payload.get('expires_in') or 3600))
    return access_token, time.time() + expires_in


def qf_qiraat_get_token(
    session: requests.Session,
    force_refresh: bool = False,
    failed_token: str | None = None,
) -> str:
    """Return a cached or freshly requested production OAuth2 token for qiraat.read."""
    if not qf_qiraat_is_enabled():
        raise RuntimeError('Quran Foundation Qiraat integration is not enabled')
    with _qf_qiraat_token_lock:
        current = _qf_qiraat_token.get('value')
        if _qf_qiraat_token_valid() and (
            not force_refresh or (failed_token is not None and current != failed_token)
        ):
            return str(current)
        token, exp = qf_qiraat_request_token(session)
        _qf_qiraat_token['value'] = token
        _qf_qiraat_token['exp'] = exp
        return token


def qf_qiraat_api_get(
    session: requests.Session,
    path: str,
    params: dict | None = None,
    retry_401: bool = True,
) -> dict | None:
    """Perform a GET against Quran Foundation production API v4 with qiraat.read token."""
    token = qf_qiraat_get_token(session)
    headers = {
        'x-auth-token': token,
        'x-client-id':  config.QF_CLIENT_ID,
        'Accept':       'application/json',
    }
    url = f"{config.QF_API_BASES['production']}{path}"
    resp = session.get(url, params=params or {}, headers=headers, timeout=config.REQUEST_TIMEOUT)
    if resp.status_code == 401 and retry_401:
        token = qf_qiraat_get_token(session, force_refresh=True, failed_token=token)
        headers['x-auth-token'] = token
        resp = session.get(url, params=params or {}, headers=headers, timeout=config.REQUEST_TIMEOUT)
    if resp.status_code == 403:
        raise QFQiraatScopeError(f'QF Qiraat endpoint returned 403 insufficient_scope for {path}')
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def _norm_label(text: str) -> str:
    s = unicodedata.normalize('NFKD', str(text or '')).lower()
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    s = _AR_STRIP_RE.sub('', s)
    s = s.replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ٱ', 'ا')
    s = s.replace('ى', 'ي').replace('ة', 'ه')
    s = re.sub(r"['`’ʻʿ]", '', s)
    s = re.sub(r'[^a-z0-9\u0600-\u06ff]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _norm_uthmani_diff(text: str) -> str:
    s = unicodedata.normalize('NFC', str(text or ''))
    s = re.sub(r'[\u06D6-\u06E0\u06E9\u06ED\u0640\u00A0\u200C\u200D٠-٩0-9۞۩\ufeff]', '', s)
    s = s.replace('\u06E1', '\u0652')
    s = s.replace('\u08F0', '\u064B').replace('\u08F1', '\u064C').replace('\u08F2', '\u064D')
    s = s.replace('ٱ', 'ا')
    s = re.sub(r'([\u064B-\u0650\u0670])\u0651', '\u0651\\1', s)
    return re.sub(r'\s+', ' ', s).strip()


def _sanitize_hex_color(val) -> str:
    if isinstance(val, str):
        candidate = val.strip()
        if _HEX_COLOR_RE.match(candidate):
            return candidate
    return ''


def _extract_text(obj: dict) -> str:
    if not isinstance(obj, dict):
        return ''
    preferred = config.QF_QIRAAT_TEXT_FIELD
    for field in (preferred, 'text_uthmani', 'text_qpc_hafs', 'text_imlaei', 'text'):
        val = obj.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ''


def _match_reader_to_imam(reader: dict) -> str | None:
    if not isinstance(reader, dict):
        return None
    blob = ' '.join(
        str(reader.get(k) or '')
        for k in ('slug', 'name', 'arabic_name', 'abbreviation')
    )
    t_name = reader.get('translated_name')
    if isinstance(t_name, dict):
        blob += ' ' + str(t_name.get('name') or '')
    elif isinstance(t_name, str):
        blob += ' ' + t_name
    norm = _norm_label(blob)

    if any(p in norm for p in ('khalaf al ashir', 'khalaf ashir', 'al bazzar', 'خلف العاشر', 'خلف البزار', 'العاشر')):
        return 'khalaf_ashir'
    if any(p in norm for p in ('abu jafar', 'abu jaafar', 'ابو جعفر', 'ابوجعفر', 'المدني الثاني')):
        return 'abu_jafar'
    if any(p in norm for p in ('yaqub', 'yaqoub', 'يعقوب', 'الحضرمي')):
        return 'yaqub'
    if any(p in norm for p in ('kisai', 'kisa i', 'الكسائي')):
        return 'kisai'
    if any(p in norm for p in ('hamzah', 'hamza', 'حمزه')):
        return 'hamzah'
    if any(p in norm for p in ('asim', 'عاصم')):
        return 'asim'
    if any(p in norm for p in ('ibn amir', 'ابن عامر', 'الشامي')):
        return 'ibn_amir'
    if any(p in norm for p in ('abu amr', 'ابو عمرو', 'ابوعمرو')):
        return 'abu_amr'
    if any(p in norm for p in ('ibn kathir', 'ابن كثير')):
        return 'ibn_kathir'
    if any(p in norm for p in ('nafi', 'نافع')):
        return 'nafi'

    # Last-resort fallback to canonical 1..10 position if QF omits readable names
    pos = reader.get('position')
    if isinstance(pos, int) and pos in _IMAM_ORDER_TO_KEY:
        return _IMAM_ORDER_TO_KEY[pos]
    return None


def _match_transmitter_to_qiraa(tx: dict, imam_key: str | None) -> str | None:
    if not isinstance(tx, dict):
        return None
    blob = ' '.join(
        str(tx.get(k) or '')
        for k in ('slug', 'name', 'arabic_name', 'abbreviation')
    )
    t_name = tx.get('translated_name')
    if isinstance(t_name, dict):
        blob += ' ' + str(t_name.get('name') or '')
    elif isinstance(t_name, str):
        blob += ' ' + t_name
    norm = _norm_label(blob)

    # Disambiguate Al-Duri (Abu Amr vs Al-Kisa'i)
    if any(p in norm for p in ('duri', 'douri', 'doori', 'الدوري', 'دوري')):
        if imam_key == 'kisai' or 'kisai' in norm or 'الكسائي' in norm:
            return 'douri_kisai'
        if imam_key == 'abu_amr' or 'abu amr' in norm or 'ابو عمرو' in norm:
            return 'douri'
        return 'douri'

    # Disambiguate Khalaf (transmitter of Hamzah vs 10th Imam)
    if any(p in norm for p in ('khalaf', 'خلف')):
        if imam_key == 'hamzah' or 'hamza' in norm or 'حمزه' in norm:
            return 'khalaf_hamzah'
        if imam_key == 'khalaf_ashir':
            return None

    direct_rules = [
        ('qaloon',      ('qalun', 'qaloon', 'qalon', 'قالون')),
        ('warsh',       ('warsh', 'ورش')),
        ('bazzi',       ('bazzi', 'البزي', 'بزي')),
        ('qumbul',      ('qunbul', 'qumbul', 'قنبل')),
        ('susi',        ('susi', 'soosi', 'sousi', 'السوسي', 'سوسي')),
        ('hisham',      ('hisham', 'هشام')),
        ('ibn_dhakwan', ('dhakwan', 'zakwan', 'ذكوان', 'ابن ذكوان')),
        ('shouba',      ('shuba', 'shouba', 'shubah', 'شعبه')),
        ('hafs',        ('hafs', 'حفص')),
        ('khallad',     ('khallad', 'khalad', 'خلاد')),
        ('harith',      ('harith', 'layth', 'al layth', 'الحارث', 'ابو الحارث', 'الليث')),
        ('wardan',      ('wardan', 'ابن وردان', 'وردان')),
        ('ibn_jammaz',  ('jammaz', 'jamaz', 'ابن جماز', 'جماز')),
        ('ruways',      ('ruways', 'ruwais', 'رويس')),
        ('rawh',        ('rawh', 'روح')),
        ('ishaq',       ('ishaq', 'اسحاق')),
        ('idris',       ('idris', 'ادريس')),
    ]
    for q_key, pats in direct_rules:
        if any(p in norm for p in pats):
            return q_key
    return None


def _map_qf_axes(readers: list, transmitters: list) -> tuple[dict, dict]:
    """
    Build {qf_reader_id: imam_key} and {qf_transmitter_id: canonical_qiraa_key}.
    """
    reader_map: dict[int | str, str] = {}
    for r in readers or []:
        if not isinstance(r, dict):
            continue
        rid = r.get('id')
        imam_key = _match_reader_to_imam(r)
        if rid is not None and imam_key:
            reader_map[rid] = imam_key
            reader_map[str(rid)] = imam_key

    tx_map: dict[int | str, str] = {}
    for tx in transmitters or []:
        if not isinstance(tx, dict):
            continue
        tid = tx.get('id')
        parent_imam = reader_map.get(tx.get('reader_id')) or reader_map.get(str(tx.get('reader_id')))
        q_key = _match_transmitter_to_qiraa(tx, parent_imam)
        if tid is not None and q_key and q_key in QIRAAT_BY_KEY:
            tx_map[tid] = q_key
            tx_map[str(tid)] = q_key

    return reader_map, tx_map


def _extract_verse_and_position(juncture: dict, default_surah: int) -> tuple[int, int, int | None]:
    surah = default_surah
    ayah = 0
    verse_key = juncture.get('verse_key') or juncture.get('ayah_key')
    if isinstance(verse_key, str) and ':' in verse_key:
        parts = verse_key.split(':', 1)
        if parts[0].strip().isdigit() and parts[1].strip().isdigit():
            surah = int(parts[0].strip())
            ayah = int(parts[1].strip())
    if not ayah:
        vn = juncture.get('verse_number') or juncture.get('ayah_number')
        if isinstance(vn, int) or (isinstance(vn, str) and vn.strip().isdigit()):
            ayah = int(vn)

    word_pos: int | None = None
    segments = juncture.get('segments')
    if isinstance(segments, list) and segments:
        first_seg = segments[0] if isinstance(segments[0], dict) else None
        if first_seg:
            for k in ('start_word_position', 'word_position', 'position'):
                val = first_seg.get(k)
                if isinstance(val, int) and val >= 1:
                    word_pos = val
                    break
                if isinstance(val, str) and val.strip().isdigit() and int(val.strip()) >= 1:
                    word_pos = int(val.strip())
                    break
    if word_pos is None:
        for k in ('start_word_position', 'word_position'):
            val = juncture.get(k)
            if isinstance(val, int) and val >= 1:
                word_pos = val
                break

    return surah, ayah, word_pos


def _resolve_attr_pair(reader_id, transmitter_id, reader_map: dict, tx_map: dict) -> list[str]:
    if transmitter_id is not None:
        q_key = tx_map.get(transmitter_id) or tx_map.get(str(transmitter_id))
        if q_key:
            return [q_key]
    if reader_id is not None:
        imam_key = reader_map.get(reader_id) or reader_map.get(str(reader_id))
        if imam_key:
            return list(_IMAM_TO_RIWAYAT.get(imam_key, []))
    return []


def _extract_reading_riwayat(
    reading: dict,
    reader_map: dict,
    tx_map: dict,
    juncture_cells: list | None = None,
) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()

    def _add_many(items: list[str]) -> None:
        for k in items:
            if k in QIRAAT_BY_KEY and k not in seen:
                seen.add(k)
                keys.append(k)

    # 1. Standard QF `attributions`: [{reader_id, transmitter_id}]
    for attr in reading.get('attributions') or []:
        if not isinstance(attr, dict):
            continue
        _add_many(_resolve_attr_pair(attr.get('reader_id'), attr.get('transmitter_id'), reader_map, tx_map))

    # 2. Inline `transmitters` / `readers` lists or ID lists
    for tx in reading.get('transmitters') or []:
        if isinstance(tx, dict):
            tid = tx.get('id') or tx.get('transmitter_id')
            rid = tx.get('reader_id')
            resolved = _resolve_attr_pair(rid, tid, reader_map, tx_map)
            if not resolved:
                q_key = _match_transmitter_to_qiraa(tx, reader_map.get(rid))
                if q_key:
                    resolved = [q_key]
            _add_many(resolved)
        else:
            _add_many(_resolve_attr_pair(None, tx, reader_map, tx_map))

    for tid in reading.get('transmitter_ids') or []:
        _add_many(_resolve_attr_pair(None, tid, reader_map, tx_map))

    for rd in reading.get('readers') or []:
        if isinstance(rd, dict):
            rid = rd.get('id') or rd.get('reader_id')
            resolved = _resolve_attr_pair(rid, None, reader_map, tx_map)
            if not resolved:
                imam_key = _match_reader_to_imam(rd)
                if imam_key:
                    resolved = list(_IMAM_TO_RIWAYAT.get(imam_key, []))
            _add_many(resolved)
        else:
            _add_many(_resolve_attr_pair(rd, None, reader_map, tx_map))

    for rid in reading.get('reader_ids') or []:
        _add_many(_resolve_attr_pair(rid, None, reader_map, tx_map))

    # 3. Optional matrix `cells` referencing `reading_id`
    reading_id = reading.get('id')
    if reading_id is not None and isinstance(juncture_cells, list):
        for cell in juncture_cells:
            if not isinstance(cell, dict):
                continue
            if cell.get('reading_id') == reading_id:
                _add_many(_resolve_attr_pair(cell.get('reader_id'), cell.get('transmitter_id'), reader_map, tx_map))

    return keys


def _infer_rule_type(juncture: dict, reading: dict) -> str:
    raw = ' '.join(
        str(x or '')
        for x in (
            reading.get('category'),
            reading.get('rule_type'),
            reading.get('difference_type'),
            juncture.get('category'),
            juncture.get('type'),
        )
    ).lower()
    if any(tok in raw for tok in ('usul', 'أصول', 'phonetic', 'phonological')):
        return 'usul'
    return 'farsh'


def _format_qf_note(reading: dict, hafs_word: str, variant_text: str) -> str:
    parts = []
    explanation = str(reading.get('explanation') or '').strip()
    translation = str(reading.get('translation') or '').strip()
    transliteration = str(reading.get('transliteration') or '').strip()
    gram = str(reading.get('grammatical_form') or '').strip()
    root = str(reading.get('root_letters') or '').strip()

    if explanation:
        parts.append(explanation)
    elif translation:
        parts.append(translation)
    if transliteration and transliteration not in parts:
        parts.append(f'النطق: {transliteration}')
    if gram:
        parts.append(f'الصيغة: {gram}')
    if root:
        parts.append(f'الجذر: {root}')
    if not parts and variant_text:
        if hafs_word and _norm_uthmani_diff(hafs_word) != _norm_uthmani_diff(variant_text):
            return f'تُقرأ «{variant_text}» بدلاً من «{hafs_word}»'
        return f'وجه القراءة: «{variant_text}»'
    return ' · '.join(parts)


def _unwrap_matrix(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    if isinstance(payload.get('matrix'), dict):
        return payload['matrix']
    if isinstance(payload.get('data'), dict):
        return payload['data']
    return payload


def parse_qf_chapter_matrix(surah_id: int, pages_payloads: list[dict]) -> dict[str, dict[int, list[dict]]]:
    """
    Parse one or more paginated responses from QF `/qiraat/matrix/by_chapter/{surah}`
    into `{qiraa_key: {ayah_num: [variant_dict, ...]}}`.
    """
    all_readers: list = []
    all_transmitters: list = []
    all_junctures: list = []

    for payload in pages_payloads or []:
        mat = _unwrap_matrix(payload)
        all_readers.extend(mat.get('readers') or [])
        all_transmitters.extend(mat.get('transmitters') or [])
        all_junctures.extend(mat.get('junctures') or [])

    reader_map, tx_map = _map_qf_axes(all_readers, all_transmitters)
    out: dict[str, dict[int, list[dict]]] = {}

    for juncture in all_junctures:
        if not isinstance(juncture, dict):
            continue
        surah, ayah, word_pos = _extract_verse_and_position(juncture, surah_id)
        if surah != surah_id or ayah < 1:
            continue

        readings = juncture.get('readings') or []
        if not isinstance(readings, list) or not readings:
            continue
        cells = juncture.get('cells') if isinstance(juncture.get('cells'), list) else None

        parsed_readings: list[tuple[dict, str, list[str]]] = []
        hafs_word = ''
        for rd in readings:
            if not isinstance(rd, dict):
                continue
            r_text = _extract_text(rd)
            r_keys = _extract_reading_riwayat(rd, reader_map, tx_map, cells)
            parsed_readings.append((rd, r_text, r_keys))
            if 'hafs' in r_keys and r_text and not hafs_word:
                hafs_word = r_text

        if not hafs_word:
            hafs_word = _extract_text(juncture)
        if not hafs_word and isinstance(juncture.get('segments'), list) and juncture['segments']:
            seg0 = juncture['segments'][0]
            if isinstance(seg0, dict):
                hafs_word = _extract_text(seg0)

        other_readings = []
        for rd, r_text, r_keys in parsed_readings:
            if not r_text:
                continue
            other_readings.append({
                'text':            r_text,
                'riwayat':         r_keys,
                'translation':     str(rd.get('translation') or '').strip(),
                'transliteration': str(rd.get('transliteration') or '').strip(),
            })

        norm_hafs = _norm_uthmani_diff(hafs_word)
        juncture_id = juncture.get('id')

        for rd, r_text, r_keys in parsed_readings:
            if not r_text or not r_keys:
                continue
            differs = (_norm_uthmani_diff(r_text) != norm_hafs) if norm_hafs else True
            rule_type = _infer_rule_type(juncture, rd)
            note_text = _format_qf_note(rd, hafs_word, r_text)
            safe_color = _sanitize_hex_color(rd.get('color'))
            translation = str(rd.get('translation') or '').strip()
            transliteration = str(rd.get('transliteration') or '').strip()
            grammatical_form = str(rd.get('grammatical_form') or '').strip()
            root_letters = str(rd.get('root_letters') or '').strip()
            reading_id = rd.get('id')

            for qk in r_keys:
                # Only emit differing readings so inline highlights mark real diffs
                if not differs:
                    continue
                shared = [k for k in r_keys if k != qk]
                item = {
                    'hafs_word':         hafs_word,
                    'variant_text':      r_text,
                    'note':              note_text,
                    'rule_type':         rule_type,
                    'source':            'quran_foundation',
                    'word_position':     word_pos,
                    'juncture_id':       juncture_id,
                    'reading_id':        reading_id,
                    'translation':       translation,
                    'transliteration':   transliteration,
                    'grammatical_form':  grammatical_form,
                    'root_letters':      root_letters,
                    'color':             safe_color,
                    'shared_riwayat':    shared,
                    'other_readings':    other_readings,
                    'differs_from_hafs': differs,
                }
                out.setdefault(qk, {}).setdefault(ayah, []).append(item)

    return out


def _filter_chapter_map(chapter_map: dict[str, dict[int, list[dict]]], qiraa_keys: list[str] | None) -> dict[str, dict[int, list[dict]]]:
    if not qiraa_keys:
        return chapter_map
    allowed = set(qiraa_keys)
    return {qk: ayahs for qk, ayahs in chapter_map.items() if qk in allowed}


def qf_get_chapter_variants(
    surah_id: int,
    qiraa_keys: list[str] | None = None,
) -> tuple[dict[str, dict[int, list[dict]]], dict]:
    """
    Fetch (or return cached) live word-level Qira'at variants for a surah from
    Quran Foundation API v4 (`/qiraat/matrix/by_chapter/{surah_id}`).
    Returns `(variants_by_qiraa, meta)`.
    """
    if not qf_qiraat_is_enabled():
        return {}, {'enabled': False, 'status': 'disabled'}

    lang = config.QF_QIRAAT_LANGUAGE
    text_field = config.QF_QIRAAT_TEXT_FIELD
    cache = get_cache()
    cache_key = f'qf_qiraat_chapter_v1_{int(surah_id)}_{lang}_{text_field}'
    cached = cache.get(cache_key, default=_CACHE_MISS)
    if cached is not _CACHE_MISS and isinstance(cached, dict):
        status = cached.get('status')
        if status == 'ok':
            return _filter_chapter_map(cached.get('data') or {}, qiraa_keys), {
                'enabled':     True,
                'status':      'cached',
                'attribution': 'Quran Foundation',
            }
        return {}, {
            'enabled':     True,
            'status':      str(status or 'error'),
            'attribution': 'Quran Foundation',
        }

    session = get_http_session()
    pages_payloads: list[dict] = []
    page = 1
    max_pages = 50
    not_found = False
    try:
        while page <= max_pages:
            payload = qf_qiraat_api_get(
                session,
                f'/qiraat/matrix/by_chapter/{int(surah_id)}',
                params={
                    'per_page':   100,
                    'page':       page,
                    'text_field': text_field,
                    'language':   lang,
                },
            )
            if payload is None:
                not_found = True
                break
            if not isinstance(payload, dict):
                break
            pages_payloads.append(payload)
            pagination = payload.get('pagination')
            total_pages = 1
            if isinstance(pagination, dict):
                try:
                    total_pages = int(pagination.get('total_pages') or 1)
                except (TypeError, ValueError):
                    total_pages = 1
            if page >= total_pages:
                break
            page += 1
    except QFQiraatScopeError as exc:
        logger.warning('QF Qiraat scope error for surah %s: %s', surah_id, exc)
        cache.set(cache_key, {'status': 'insufficient_scope', 'data': {}}, expire=config.QF_QIRAAT_NEGATIVE_TTL_SEC)
        return {}, {'enabled': True, 'status': 'insufficient_scope', 'attribution': 'Quran Foundation'}
    except (requests.RequestException, RuntimeError, TypeError, ValueError) as exc:
        logger.warning('QF Qiraat chapter fetch failed for surah %s: %s', surah_id, exc)
        cache.set(cache_key, {'status': 'error', 'data': {}}, expire=120)
        return {}, {'enabled': True, 'status': 'error', 'attribution': 'Quran Foundation'}

    parsed = parse_qf_chapter_matrix(int(surah_id), pages_payloads)
    ttl = (
        config.QF_QIRAAT_NEGATIVE_TTL_SEC
        if (not_found and not pages_payloads)
        else config.QF_QIRAAT_CACHE_TTL_SEC
    )
    cache.set(cache_key, {'status': 'ok', 'data': parsed}, expire=ttl)
    return _filter_chapter_map(parsed, qiraa_keys), {
        'enabled':     True,
        'status':      'live',
        'attribution': 'Quran Foundation',
    }


def _normalize_readings_detail(
    readings: list,
    reader_map: dict,
    tx_map: dict,
    juncture_cells: list | None = None,
) -> list[dict]:
    items = []
    for rd in readings or []:
        if not isinstance(rd, dict):
            continue
        r_keys = _extract_reading_riwayat(rd, reader_map, tx_map, juncture_cells)
        items.append({
            'id':               rd.get('id'),
            'text':             _extract_text(rd),
            'translation':      str(rd.get('translation') or '').strip(),
            'transliteration':  str(rd.get('transliteration') or '').strip(),
            'explanation':      str(rd.get('explanation') or '').strip(),
            'grammatical_form': str(rd.get('grammatical_form') or '').strip(),
            'root_letters':     str(rd.get('root_letters') or '').strip(),
            'color':            _sanitize_hex_color(rd.get('color')),
            'riwayat':          r_keys,
        })
    return items


def qf_get_juncture_detail(juncture_id: int) -> dict:
    """Fetch and normalize detailed explanation for a single QF Qira'at juncture."""
    if not qf_qiraat_is_enabled():
        return {'available': False, 'reason': 'disabled'}

    lang = config.QF_QIRAAT_LANGUAGE
    text_field = config.QF_QIRAAT_TEXT_FIELD
    cache = get_cache()
    cache_key = f'qf_qiraat_juncture_v1_{int(juncture_id)}_{lang}_{text_field}'
    cached = cache.get(cache_key, default=_CACHE_MISS)
    if cached is not _CACHE_MISS and isinstance(cached, dict):
        return cached

    session = get_http_session()
    try:
        payload = qf_qiraat_api_get(
            session,
            f'/qiraat/junctures/{int(juncture_id)}',
            params={'language': lang, 'text_field': text_field},
        )
    except QFQiraatScopeError as exc:
        logger.warning('QF Qiraat scope error for juncture %s: %s', juncture_id, exc)
        res = {'available': False, 'reason': 'insufficient_scope'}
        cache.set(cache_key, res, expire=config.QF_QIRAAT_NEGATIVE_TTL_SEC)
        return res
    except (requests.RequestException, RuntimeError, TypeError, ValueError) as exc:
        logger.warning('QF Qiraat juncture fetch failed for %s: %s', juncture_id, exc)
        return {'available': False, 'reason': 'upstream_error'}

    if not isinstance(payload, dict):
        return {'available': False, 'reason': 'not_found'}

    juncture = payload.get('juncture') if isinstance(payload.get('juncture'), dict) else payload
    readers = payload.get('readers') or juncture.get('readers') or []
    transmitters = payload.get('transmitters') or juncture.get('transmitters') or []
    reader_map, tx_map = _map_qf_axes(readers, transmitters)

    result = {
        'available':    True,
        'juncture_id':  juncture.get('id') or int(juncture_id),
        'verse_key':    str(juncture.get('verse_key') or ''),
        'text_uthmani': _extract_text(juncture),
        'explanation':  str(juncture.get('explanation') or '').strip(),
        'readings':     _normalize_readings_detail(
            juncture.get('readings') or [],
            reader_map,
            tx_map,
            juncture.get('cells') if isinstance(juncture.get('cells'), list) else None,
        ),
        'attribution':  'Quran Foundation',
    }
    cache.set(cache_key, result, expire=config.QF_QIRAAT_CACHE_TTL_SEC)
    return result


def qf_get_verse_matrix(surah_id: int, ayah_id: int) -> dict:
    """Fetch and normalize the QF Qira'at matrix for a single verse."""
    if not qf_qiraat_is_enabled():
        return {'available': False, 'reason': 'disabled', 'junctures': []}

    verse_key = f'{int(surah_id)}:{int(ayah_id)}'
    lang = config.QF_QIRAAT_LANGUAGE
    text_field = config.QF_QIRAAT_TEXT_FIELD
    cache = get_cache()
    cache_key = f'qf_qiraat_verse_v1_{verse_key}_{lang}_{text_field}'
    cached = cache.get(cache_key, default=_CACHE_MISS)
    if cached is not _CACHE_MISS and isinstance(cached, dict):
        return cached

    session = get_http_session()
    try:
        payload = qf_qiraat_api_get(
            session,
            f'/qiraat/matrix/by_verse/{verse_key}',
            params={'language': lang, 'text_field': text_field},
        )
    except QFQiraatScopeError as exc:
        logger.warning('QF Qiraat scope error for verse %s: %s', verse_key, exc)
        res = {'available': False, 'reason': 'insufficient_scope', 'junctures': []}
        cache.set(cache_key, res, expire=config.QF_QIRAAT_NEGATIVE_TTL_SEC)
        return res
    except (requests.RequestException, RuntimeError, TypeError, ValueError) as exc:
        logger.warning('QF Qiraat verse fetch failed for %s: %s', verse_key, exc)
        return {'available': False, 'reason': 'upstream_error', 'junctures': []}

    if payload is None:
        res = {'available': True, 'source': 'quran_foundation', 'verse_key': verse_key, 'junctures': [], 'attribution': 'Quran Foundation'}
        cache.set(cache_key, res, expire=config.QF_QIRAAT_CACHE_TTL_SEC)
        return res

    mat = _unwrap_matrix(payload)
    reader_map, tx_map = _map_qf_axes(mat.get('readers') or [], mat.get('transmitters') or [])
    junctures_out = []
    for j in mat.get('junctures') or []:
        if not isinstance(j, dict):
            continue
        _, _, word_pos = _extract_verse_and_position(j, int(surah_id))
        junctures_out.append({
            'id':            j.get('id'),
            'verse_key':     str(j.get('verse_key') or verse_key),
            'word_position': word_pos,
            'text_uthmani':  _extract_text(j),
            'explanation':   str(j.get('explanation') or '').strip(),
            'readings':      _normalize_readings_detail(
                j.get('readings') or [],
                reader_map,
                tx_map,
                j.get('cells') if isinstance(j.get('cells'), list) else None,
            ),
        })

    res = {
        'available':   True,
        'source':      'quran_foundation',
        'verse_key':   verse_key,
        'junctures':   junctures_out,
        'attribution': 'Quran Foundation',
    }
    cache.set(cache_key, res, expire=config.QF_QIRAAT_CACHE_TTL_SEC)
    return res
