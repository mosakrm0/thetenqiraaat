import json
import logging
import sqlite3
from pathlib import Path

from config import DATA_DIR, DB_PATH

logger = logging.getLogger(__name__)


def get_db_connection(db_path: Path | str | None = None):
    target = str(db_path or DB_PATH)
    conn = sqlite3.connect(target, timeout=15.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=15000;')
        conn.execute('PRAGMA synchronous=NORMAL;')
        return conn
    except Exception:
        conn.close()
        raise


def _migrate_db(conn: sqlite3.Connection):
    """Idempotent schema migrations tracked via PRAGMA user_version."""
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version < 2:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('DROP TABLE IF EXISTS feedback_messages')
            conn.execute('DROP TABLE IF EXISTS translations_local_ayahs')
            conn.execute('DROP TABLE IF EXISTS translations_local_meta')

            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='qiraat_variants'"
            ).fetchone()
            if row and row[0] and 'UNIQUE(surah, ayah, qiraa, hafs_word, variant_text)' in row[0]:
                conn.execute('''CREATE TABLE qiraat_variants_new (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    surah        INTEGER NOT NULL,
                    ayah         INTEGER NOT NULL,
                    qiraa        TEXT NOT NULL,
                    hafs_word    TEXT,
                    variant_text TEXT NOT NULL,
                    note         TEXT,
                    rule_type    TEXT DEFAULT 'farsh',
                    source       TEXT DEFAULT 'curated',
                    UNIQUE(surah, ayah, qiraa, hafs_word, variant_text, note)
                )''')
                conn.execute('''INSERT OR IGNORE INTO qiraat_variants_new
                    (id, surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
                    SELECT id, surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source
                    FROM qiraat_variants''')
                conn.execute('DROP TABLE qiraat_variants')
                conn.execute('ALTER TABLE qiraat_variants_new RENAME TO qiraat_variants')
                conn.execute('CREATE INDEX IF NOT EXISTS idx_variants_surah_qiraa ON qiraat_variants(surah, qiraa)')

            conn.execute('PRAGMA user_version = 2')
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    if version < 3:
        conn.execute('BEGIN IMMEDIATE')
        try:
            ayahs_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='ayahs'"
            ).fetchone()
            if ayahs_row and ayahs_row[0] and 'NOT NULL' not in ayahs_row[0]:
                conn.execute('''CREATE TABLE ayahs_new (
                    id    INTEGER PRIMARY KEY AUTOINCREMENT,
                    surah INTEGER NOT NULL,
                    ayah  INTEGER NOT NULL,
                    qiraa TEXT NOT NULL,
                    text  TEXT NOT NULL,
                    UNIQUE(surah, ayah, qiraa)
                )''')
                conn.execute('''INSERT OR IGNORE INTO ayahs_new (id, surah, ayah, qiraa, text)
                    SELECT id, surah, ayah, qiraa, text FROM ayahs
                    WHERE surah IS NOT NULL AND ayah IS NOT NULL AND qiraa IS NOT NULL AND text IS NOT NULL''')
                conn.execute('DROP TABLE ayahs')
                conn.execute('ALTER TABLE ayahs_new RENAME TO ayahs')
                conn.execute('CREATE INDEX IF NOT EXISTS idx_ayahs_surah_qiraa ON ayahs(surah, qiraa)')

            has_notes = conn.execute(
                "SELECT 1 FROM qiraat_variants WHERE source = 'shatibiyyah_durrah' LIMIT 1"
            ).fetchone()
            if has_notes:
                from services.qiraat import _match_riwayat_in_note

                rows = conn.execute(
                    '''SELECT DISTINCT surah, ayah, hafs_word, variant_text, note, rule_type
                       FROM qiraat_variants
                       WHERE source = 'shatibiyyah_durrah' '''
                ).fetchall()
                to_insert = []
                for r in rows:
                    matched = _match_riwayat_in_note(r[4] or '')
                    if not matched:
                        continue
                    target_keys = (
                        ['_all']
                        if len(matched) >= 10
                        else [rk for rk in matched if rk in ('ishaq', 'idris')]
                    )
                    to_insert.extend(
                        (r[0], r[1], rk, r[2], r[3], r[4], r[5], 'shatibiyyah_durrah')
                        for rk in target_keys
                    )
                if to_insert:
                    conn.executemany(
                        '''INSERT OR IGNORE INTO qiraat_variants
                           (surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                        to_insert,
                    )

            conn.execute('PRAGMA user_version = 3')
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    if version < 4:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('''CREATE TABLE qiraat_variants_v4 (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                surah        INTEGER NOT NULL,
                ayah         INTEGER NOT NULL,
                qiraa        TEXT NOT NULL,
                hafs_word    TEXT NOT NULL DEFAULT '',
                variant_text TEXT NOT NULL,
                note         TEXT NOT NULL DEFAULT '',
                rule_type    TEXT DEFAULT 'farsh',
                source       TEXT DEFAULT 'curated',
                UNIQUE(surah, ayah, qiraa, hafs_word, variant_text, note)
            )''')
            conn.execute('''INSERT OR IGNORE INTO qiraat_variants_v4
                (id, surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
                SELECT id, surah, ayah, qiraa, COALESCE(hafs_word, ''), variant_text,
                       COALESCE(note, ''), rule_type, source
                FROM qiraat_variants''')
            conn.execute('DROP TABLE qiraat_variants')
            conn.execute('ALTER TABLE qiraat_variants_v4 RENAME TO qiraat_variants')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_variants_surah_qiraa ON qiraat_variants(surah, qiraa)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_variants_surah_qiraa_ayah ON qiraat_variants(surah, qiraa, ayah, id)')

            conn.execute('''CREATE TABLE ayah_count_notes_v4 (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                surah           INTEGER NOT NULL,
                kufi_ayah       INTEGER NOT NULL,
                counting_system TEXT NOT NULL,
                boundary_type   TEXT NOT NULL,
                anchor_word     TEXT NOT NULL DEFAULT '',
                note            TEXT NOT NULL DEFAULT '',
                UNIQUE(surah, kufi_ayah, counting_system, boundary_type, anchor_word)
            )''')
            conn.execute('''INSERT OR IGNORE INTO ayah_count_notes_v4
                (id, surah, kufi_ayah, counting_system, boundary_type, anchor_word, note)
                SELECT id, surah, kufi_ayah, counting_system, boundary_type,
                       COALESCE(anchor_word, ''), COALESCE(note, '')
                FROM ayah_count_notes''')
            conn.execute('DROP TABLE ayah_count_notes')
            conn.execute('ALTER TABLE ayah_count_notes_v4 RENAME TO ayah_count_notes')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_count_notes_surah ON ayah_count_notes(surah)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_count_notes_surah_ayah ON ayah_count_notes(surah, kufi_ayah, id)')

            has_notes = conn.execute(
                "SELECT 1 FROM qiraat_variants WHERE source = 'shatibiyyah_durrah' LIMIT 1"
            ).fetchone()
            if has_notes:
                from services.qiraat import _match_riwayat_in_note

                rows = conn.execute(
                    '''SELECT DISTINCT surah, ayah, hafs_word, variant_text, note, rule_type
                       FROM qiraat_variants
                       WHERE source = 'shatibiyyah_durrah' '''
                ).fetchall()
                to_insert = []
                for r in rows:
                    matched = _match_riwayat_in_note(r[4] or '')
                    if not matched:
                        continue
                    target_keys = ['_all'] if len(matched) >= 10 else matched
                    to_insert.extend(
                        (r[0], r[1], rk, r[2], r[3], r[4], r[5], 'shatibiyyah_durrah')
                        for rk in target_keys
                    )
                conn.execute("DELETE FROM qiraat_variants WHERE source = 'shatibiyyah_durrah'")
                if to_insert:
                    conn.executemany(
                        '''INSERT OR IGNORE INTO qiraat_variants
                           (surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                        to_insert,
                    )

            conn.execute('PRAGMA user_version = 4')
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    if version < 5:
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('DROP INDEX IF EXISTS idx_variants_surah_qiraa')
            conn.execute('DROP INDEX IF EXISTS idx_variants_surah_qiraa_ayah')
            conn.execute('DROP INDEX IF EXISTS idx_count_notes_surah')
            conn.execute('DROP INDEX IF EXISTS idx_ayahs_surah_qiraa')

            conn.execute('CREATE INDEX IF NOT EXISTS idx_ayahs_surah_qiraa_ayah ON ayahs(surah, qiraa, ayah)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_variants_surah_ayah_id ON qiraat_variants(surah, ayah, id)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_variants_source ON qiraat_variants(source)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_count_notes_surah_ayah ON ayah_count_notes(surah, kufi_ayah, id)')

            conn.execute('PRAGMA user_version = 5')
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def init_db(db_path: Path | str | None = None):
    target = str(db_path or DB_PATH)
    conn = sqlite3.connect(target, timeout=30.0)
    try:
        conn.execute('PRAGMA busy_timeout=30000;')
        conn.execute('PRAGMA journal_mode=WAL;')
        c = conn.cursor()

        existing_tables = {
            row[0]
            for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('ayahs', 'qiraat_variants', 'ayah_count_notes')"
            ).fetchall()
        }
        is_brand_new = len(existing_tables) == 0

        c.execute('''CREATE TABLE IF NOT EXISTS ayahs (
            id    INTEGER PRIMARY KEY,
            surah INTEGER NOT NULL CHECK(surah BETWEEN 1 AND 114),
            ayah  INTEGER NOT NULL CHECK(ayah >= 1),
            qiraa TEXT NOT NULL CHECK(length(trim(qiraa)) > 0),
            text  TEXT NOT NULL CHECK(length(trim(text)) > 0),
            UNIQUE(surah, ayah, qiraa)
        )''')

        c.execute('''CREATE TABLE IF NOT EXISTS qiraat_variants (
            id           INTEGER PRIMARY KEY,
            surah        INTEGER NOT NULL CHECK(surah BETWEEN 1 AND 114),
            ayah         INTEGER NOT NULL CHECK(ayah >= 1),
            qiraa        TEXT NOT NULL CHECK(length(trim(qiraa)) > 0),
            hafs_word    TEXT NOT NULL DEFAULT '',
            -- variant_text is intentionally '' for note-only shatibiyyah_durrah entries
            variant_text TEXT NOT NULL DEFAULT '',
            note         TEXT NOT NULL DEFAULT '',
            rule_type    TEXT NOT NULL DEFAULT 'farsh',
            source       TEXT NOT NULL DEFAULT 'curated',
            UNIQUE(surah, ayah, qiraa, hafs_word, variant_text, note)
        )''')

        c.execute('''CREATE TABLE IF NOT EXISTS ayah_count_notes (
            id              INTEGER PRIMARY KEY,
            surah           INTEGER NOT NULL CHECK(surah BETWEEN 1 AND 114),
            kufi_ayah       INTEGER NOT NULL CHECK(kufi_ayah >= 1),
            counting_system TEXT NOT NULL,
            boundary_type   TEXT NOT NULL,
            anchor_word     TEXT NOT NULL DEFAULT '',
            note            TEXT NOT NULL DEFAULT '',
            UNIQUE(surah, kufi_ayah, counting_system, boundary_type, anchor_word)
        )''')

        if is_brand_new:
            c.execute('CREATE INDEX IF NOT EXISTS idx_ayahs_surah_qiraa_ayah ON ayahs(surah, qiraa, ayah)')
            c.execute('CREATE INDEX IF NOT EXISTS idx_variants_surah_ayah_id ON qiraat_variants(surah, ayah, id)')
            c.execute('CREATE INDEX IF NOT EXISTS idx_variants_source ON qiraat_variants(source)')
            c.execute('CREATE INDEX IF NOT EXISTS idx_count_notes_surah_ayah ON ayah_count_notes(surah, kufi_ayah, id)')
            c.execute('PRAGMA user_version = 5')
            conn.commit()
        else:
            conn.commit()
            _migrate_db(conn)

        _seed_curated_tables_if_empty(conn)
    finally:
        conn.close()


def _seed_curated_tables_if_empty(conn: sqlite3.Connection):
    # Always run idempotent INSERT OR IGNORE so curated JSON additions propagate to existing DBs.
    seed_variants_from_file(conn)
    seed_count_notes_from_file(conn)


def seed_variants_from_file(conn: sqlite3.Connection, file_path: Path | None = None) -> int:
    path = file_path or (DATA_DIR / 'qiraat_variants_seed.json')
    if not path.exists():
        return 0
    try:
        rows = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        logger.warning('Failed to load variants seed file %s: %s', path, exc)
        return 0
    if not isinstance(rows, list):
        return 0

    tuples = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        surah = r.get('surah')
        ayah = r.get('ayah')
        raw_qiraa = r.get('qiraa')
        raw_variant_text = r.get('variant_text')
        if (
            type(surah) is not int
            or not (1 <= surah <= 114)
            or type(ayah) is not int
            or ayah < 1
            or not isinstance(raw_qiraa, str)
            or not isinstance(raw_variant_text, str)
        ):
            continue
        qiraa = raw_qiraa.strip()
        variant_text = raw_variant_text.strip()
        if not qiraa or not variant_text:
            continue
        rule_type = str(r.get('rule_type') or '').strip() or 'farsh'
        source = str(r.get('source') or '').strip() or 'curated'
        tuples.append((
            surah,
            ayah,
            qiraa,
            str(r.get('hafs_word') or '').strip(),
            variant_text,
            str(r.get('note') or '').strip(),
            rule_type,
            source,
        ))

    if not tuples:
        return 0
    before = conn.total_changes
    conn.executemany(
        '''INSERT OR IGNORE INTO qiraat_variants
           (surah, ayah, qiraa, hafs_word, variant_text, note, rule_type, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        tuples,
    )
    conn.commit()
    return conn.total_changes - before


def seed_count_notes_from_file(conn: sqlite3.Connection, file_path: Path | None = None) -> int:
    path = file_path or (DATA_DIR / 'ayah_count_notes_seed.json')
    if not path.exists():
        return 0
    try:
        rows = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        logger.warning('Failed to load count notes seed file %s: %s', path, exc)
        return 0
    if not isinstance(rows, list):
        return 0

    tuples = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        surah = r.get('surah')
        kufi_ayah = r.get('kufi_ayah')
        raw_counting_system = r.get('counting_system')
        raw_boundary_type = r.get('boundary_type')
        if (
            type(surah) is not int
            or not (1 <= surah <= 114)
            or type(kufi_ayah) is not int
            or kufi_ayah < 1
            or not isinstance(raw_counting_system, str)
            or not isinstance(raw_boundary_type, str)
        ):
            continue
        counting_system = raw_counting_system.strip()
        boundary_type = raw_boundary_type.strip()
        if not counting_system or not boundary_type:
            continue
        tuples.append((
            surah,
            kufi_ayah,
            counting_system,
            boundary_type,
            str(r.get('anchor_word') or '').strip(),
            str(r.get('note') or '').strip(),
        ))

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
