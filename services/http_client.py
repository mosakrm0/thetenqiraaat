import atexit
import http.cookiejar
import ipaddress
import json
import logging
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import (
    ALLOWED_AUDIO_HOSTS,
    CACHE_DIR,
    REQUEST_RETRIES,
    SAFE_CACHE_MAX_ENTRIES,
)

logger = logging.getLogger(__name__)

_INT_DICT_TAG = '__int_dict__'


def _encode_cache_value(value):
    if isinstance(value, dict):
        if any(isinstance(k, int) and not isinstance(k, bool) for k in value):
            return {
                _INT_DICT_TAG: [
                    [k, _encode_cache_value(v)]
                    for k, v in value.items()
                ],
            }
        return {k: _encode_cache_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_encode_cache_value(v) for v in value]
    if isinstance(value, tuple):
        return [_encode_cache_value(v) for v in value]
    return value


def _decode_cache_value(value):
    if isinstance(value, dict):
        if len(value) == 1 and _INT_DICT_TAG in value and isinstance(value[_INT_DICT_TAG], list):
            return {
                k: _decode_cache_value(v)
                for k, v in value[_INT_DICT_TAG]
            }
        return {k: _decode_cache_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_cache_value(v) for v in value]
    return value


class SafeDiskCache:
    """SQLite + JSON disk cache with TTL support, bounded size, and no pickle deserialization."""

    def __init__(
        self,
        directory: Path | str,
        max_entries: int = SAFE_CACHE_MAX_ENTRIES,
        max_value_bytes: int = 5 * 1024 * 1024,
        max_total_bytes: int = 100 * 1024 * 1024,
    ):
        cache_dir = Path(directory)
        cache_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = cache_dir / 'safe_cache.db'
        self._max_entries = max(1, int(max_entries))
        self._max_value_bytes = max(1, int(max_value_bytes))
        self._max_total_bytes = max(1, int(max_total_bytes))
        self._writes_since_prune = 0
        self._bytes_since_prune = 0
        self._lock = threading.Lock()
        self._closed = False
        self._conn = sqlite3.connect(str(self._db_path), timeout=5.0, check_same_thread=False)
        self._conn.execute('PRAGMA journal_mode=WAL;')
        self._conn.execute('PRAGMA synchronous=NORMAL;')
        self._conn.execute('PRAGMA busy_timeout=5000;')
        self._conn.execute(
            '''CREATE TABLE IF NOT EXISTS cache_entries (
                key        TEXT PRIMARY KEY,
                value      TEXT NOT NULL,
                expires_at REAL
            )'''
        )
        self._conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_cache_expires_at ON cache_entries(expires_at)'
        )
        self._conn.commit()

    def get(self, key: str, default=None):
        with self._lock:
            if self._closed:
                return default
            try:
                row = self._conn.execute(
                    'SELECT value, expires_at FROM cache_entries WHERE key = ?',
                    (key,),
                ).fetchone()
                if row is None:
                    return default
                raw_val, expires_at = row
                if expires_at is not None and expires_at <= time.time():
                    return default
                return _decode_cache_value(json.loads(raw_val))
            except (sqlite3.Error, TypeError, ValueError):
                return default

    def _prune_locked(self) -> None:
        now = time.time()
        self._conn.execute(
            'DELETE FROM cache_entries WHERE expires_at IS NOT NULL AND expires_at <= ?',
            (now,),
        )
        cnt = self._conn.execute('SELECT COUNT(*) FROM cache_entries').fetchone()[0]
        if cnt > self._max_entries:
            excess = cnt - self._max_entries
            self._conn.execute(
                '''DELETE FROM cache_entries WHERE rowid IN (
                    SELECT rowid FROM cache_entries ORDER BY rowid ASC LIMIT ?
                )''',
                (excess,),
            )
        total_bytes = self._conn.execute(
            'SELECT COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) FROM cache_entries'
        ).fetchone()[0]
        if total_bytes > self._max_total_bytes:
            rows = self._conn.execute(
                'SELECT rowid, LENGTH(CAST(value AS BLOB)) FROM cache_entries ORDER BY rowid ASC'
            ).fetchall()
            to_delete: list[tuple[int]] = []
            remaining = total_bytes
            for rowid, sz in rows:
                if remaining <= self._max_total_bytes:
                    break
                to_delete.append((rowid,))
                remaining -= sz
            if to_delete:
                self._conn.executemany('DELETE FROM cache_entries WHERE rowid = ?', to_delete)

    def set(self, key: str, value, expire: float | None = None) -> bool:
        expires_at = (time.time() + float(expire)) if expire is not None else None
        try:
            encoded = json.dumps(_encode_cache_value(value), ensure_ascii=False, separators=(',', ':'))
        except (TypeError, ValueError) as exc:
            logger.warning('Cache serialization failed for %s: %s', key, exc)
            return False
        encoded_bytes = len(encoded.encode('utf-8'))
        if encoded_bytes > self._max_value_bytes:
            logger.warning(
                'Cache value exceeds max_value_bytes (%d > %d) for %s',
                encoded_bytes,
                self._max_value_bytes,
                key,
            )
            return False
        with self._lock:
            if self._closed:
                return False
            try:
                self._conn.execute(
                    'INSERT OR REPLACE INTO cache_entries (key, value, expires_at) VALUES (?, ?, ?)',
                    (key, encoded, expires_at),
                )
                self._writes_since_prune += 1
                self._bytes_since_prune += encoded_bytes
                if (
                    self._writes_since_prune >= 50
                    or self._max_entries <= 200
                    or self._max_total_bytes <= 1024 * 1024
                    or self._bytes_since_prune >= 5 * 1024 * 1024
                ):
                    self._writes_since_prune = 0
                    self._bytes_since_prune = 0
                    self._prune_locked()
                self._conn.commit()
                return True
            except (sqlite3.Error, OSError) as exc:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                logger.warning('Cache write failed for %s: %s', key, exc)
                return False

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()


_http_session: requests.Session | None = None
_proxy_http_session: requests.Session | None = None
_http_session_lock = threading.Lock()
_cache: SafeDiskCache | None = None
_cache_lock = threading.Lock()

_MP3QURAN_SUBDOMAIN_RE = re.compile(r'^(?:server\d{1,3}|cdn|download|verse)\.mp3quran\.net$', re.ASCII)
_ALLOWED_AUDIO_EXTENSIONS = ('.mp3', '.ogg', '.m4a', '.opus', '.wav', '.aac', '.flac')


def get_cache() -> SafeDiskCache:
    global _cache
    if _cache is not None:
        return _cache
    with _cache_lock:
        if _cache is not None:
            return _cache
        cache = SafeDiskCache(CACHE_DIR)
        atexit.register(cache.close)
        _cache = cache
        return _cache


def get_http_session() -> requests.Session:
    global _http_session
    if _http_session is not None:
        return _http_session
    with _http_session_lock:
        if _http_session is not None:
            return _http_session
        retry = Retry(
            total=REQUEST_RETRIES,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=('GET', 'POST'),
            respect_retry_after_header=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
        s = requests.Session()
        s.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        s.mount('https://', adapter)
        s.mount('http://', adapter)
        _http_session = s
        return s


def get_proxy_http_session() -> requests.Session:
    """Return a shared HTTP session with retries disabled for streaming audio proxy requests."""
    global _proxy_http_session
    if _proxy_http_session is not None:
        return _proxy_http_session
    with _http_session_lock:
        if _proxy_http_session is not None:
            return _proxy_http_session
        adapter = HTTPAdapter(max_retries=Retry(total=0), pool_connections=20, pool_maxsize=20)
        s = requests.Session()
        s.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        s.mount('https://', adapter)
        _proxy_http_session = s
        return s


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def is_allowed_audio_url(url: str) -> bool:
    if not isinstance(url, str) or not url or _has_control_chars(url):
        return False
    url_once = unquote(url)
    url_twice = unquote(url_once)
    if _has_control_chars(url_once) or _has_control_chars(url_twice):
        return False
    try:
        parsed = urlparse(url)
        port = parsed.port
    except (AttributeError, TypeError, ValueError):
        return False
    if parsed.scheme != 'https':
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port not in (None, 443):
        return False
    if parsed.query or parsed.fragment or parsed.params:
        return False
    raw_path = parsed.path or ''
    decoded = unquote(unquote(raw_path))
    if '\\' in raw_path or '\\' in decoded:
        return False
    if not decoded.lower().endswith(_ALLOWED_AUDIO_EXTENSIONS):
        return False
    for p in (raw_path, decoded):
        for seg in p.split('/'):
            if seg == '..' or seg.startswith('..;') or '..' in seg.split(';'):
                return False
    raw_host = (parsed.hostname or '').lower()
    if not raw_host or raw_host.endswith('.'):
        return False
    host = raw_host

    # Reject raw IP addresses (SSRF guard)
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass

    if host in ALLOWED_AUDIO_HOSTS:
        return True
    # Allow known *.mp3quran.net audio server subdomains (e.g., server6..server16, cdn, download)
    return bool(_MP3QURAN_SUBDOMAIN_RE.match(host))


_IPV4_COMPAT_NET = ipaddress.IPv6Network('::/96')
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network('64:ff9b::/96')
_NAT64_LOCAL_NET = ipaddress.IPv6Network('64:ff9b:1::/48')


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.sixtofour is not None or ip.teredo is not None:
            return False
        if ip.ipv4_mapped is not None and not _is_public_ip(ip.ipv4_mapped):
            return False
        if ip in _NAT64_LOCAL_NET:
            return False
        if ip in _IPV4_COMPAT_NET or ip in _NAT64_WELL_KNOWN_NET:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if not _is_public_ip(embedded_v4):
                return False
    return True


def is_public_audio_host(url: str) -> bool:
    """Resolve hostname via DNS and reject private, loopback, link-local, or unresolvable IPs."""
    try:
        hostname = (urlparse(url).hostname or '').lower()
    except (AttributeError, TypeError, ValueError):
        return False
    if not hostname:
        return False
    try:
        infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        ip_str = sockaddr[0].split('%', 1)[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if not _is_public_ip(ip):
            return False
    return True
