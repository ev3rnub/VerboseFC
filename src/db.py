"""
Database operations module for Phase 1.
Handles SQLite database creation and operations for the search index.
"""

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import threading
from safe_fs_integrity import secure_database_path


def _auth_code(name: str, literal: int) -> int:
    """Authorizer action code, read from the sqlite3 module when it exposes
    the constant (3.12+), otherwise the stable C value from sqlite3.h."""
    value = getattr(sqlite3, name, literal)
    return int(getattr(value, 'value', value))


# Write / schema-change authorizer action codes. A WITH-prefixed DML statement
# fires at least one of these while SQLite plans it, which is what lets the
# per-call authorizer in read_query() refuse writes that a prefix check misses.
# Read-side codes (READ 20, SELECT 21, PRAGMA 19, FUNCTION 31, RECURSIVE 33 —
# FTS5 MATCH/bm25 fire them, and FTS also probes shadow tables via READ) are
# deliberately NOT denied here: denying them would break every FTS5 read.
_DENY_ACTIONS = frozenset(_auth_code(name, code) for name, code in (
    ('SQLITE_CREATE_INDEX', 1), ('SQLITE_CREATE_TABLE', 2),
    ('SQLITE_CREATE_TEMP_INDEX', 3), ('SQLITE_CREATE_TEMP_TABLE', 4),
    ('SQLITE_CREATE_TEMP_TRIGGER', 5), ('SQLITE_CREATE_TEMP_VIEW', 6),
    ('SQLITE_CREATE_TRIGGER', 7), ('SQLITE_CREATE_VIEW', 8),
    ('SQLITE_DELETE', 9), ('SQLITE_DROP_INDEX', 10), ('SQLITE_DROP_TABLE', 11),
    ('SQLITE_DROP_TEMP_INDEX', 12), ('SQLITE_DROP_TEMP_TABLE', 13),
    ('SQLITE_DROP_TEMP_TRIGGER', 14), ('SQLITE_DROP_TEMP_VIEW', 15),
    ('SQLITE_DROP_TRIGGER', 16), ('SQLITE_DROP_VIEW', 17),
    ('SQLITE_INSERT', 18), ('SQLITE_UPDATE', 23), ('SQLITE_ALTER_TABLE', 26),
    ('SQLITE_ATTACH', 24), ('SQLITE_DETACH', 25),
    ('SQLITE_CREATE_VTABLE', 29), ('SQLITE_DROP_VTABLE', 30),
))
_SQLITE_DENY = 1  # authorizer result that aborts the statement ("not authorized")

# Fallback word gate for Pythons without Connection.set_authorizer (< 3.12),
# used when the statement passed the SELECT/WITH prefix check: refuses writes.
_WRITE_WORDS = re.compile(
    r'\b(?:INSERT|UPDATE|DELETE|REPLACE|DROP|CREATE|ALTER|ATTACH|DETACH)\b',
    re.IGNORECASE)


class SearchDatabase:
    """Manages SQLite database for file search indexing with FTS5 support."""
    
    def __init__(self, db_path: str = None):
        """Initialize database connection. Uses in-memory if no path provided."""
        self.db_path = db_path or ":memory:"
        self._local = threading.local()  # Thread-local storage for connections
        
    def _connect(self) -> sqlite3.Connection:
        """Create a thread-local connection with the pragmas every query expects.

        foreign_keys=ON makes the tags FK (ON DELETE CASCADE) live: deleting a
        file row takes its tags with it, and INSERT OR IGNORE into tags cannot
        seed an orphan tag (the constraint error is ignored, not deferred).
        It is a per-connection pragma, so the read-only side connections
        (db_stats) keep their own defaults.
        """
        if self.db_path != ":memory:":
            self.db_path = secure_database_path(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        return conn

    def _get_connection(self) -> sqlite3.Connection:
        """Get or create a thread-local database connection."""
        if not hasattr(self._local, 'connection') or self._local.connection is None:
            self._local.connection = self._connect()
            self._initialize_schema()
        return self._local.connection

    def read_query(self, sql: str, params: Tuple = ()) -> List[Dict]:
        """Public read-only helper: run a SELECT/WITH read on the thread-local
        connection and return rows as plain dicts.

        Prefer this over `_get_connection()` when a caller only needs to read:
        the connection is shared with the indexing writers, so this keeps raw
        connection handling in one place and refuses anything but reads. The
        prefix check alone is not the decision-maker — SQLite lets `WITH`
        stand in front of DELETE/UPDATE/INSERT (CTE-wrapped DML), which would
        slip past a startswith guard and write durably. While the statement
        runs, a connection authorizer denies write/DDL action codes, so such
        statements raise instead of committing. It is installed per call and
        cleared in `finally`: leaving it installed would break the next
        indexing write on this shared thread-local connection.
        """
        stmt = sql.lstrip()
        if not stmt.upper().startswith(("SELECT", "WITH")):
            raise ValueError("read_query only accepts SELECT/WITH statements, "
                             f"got: {stmt[:40]!r}")
        conn = self._get_connection()
        cursor = conn.cursor()
        if not hasattr(conn, 'set_authorizer'):  # Python < 3.12 has no authorizer
            if _WRITE_WORDS.search(' ' + stmt):
                raise ValueError('read_query only accepts read-only statements, '
                                 f'got: {stmt[:40]!r}')
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]

        def _authorizer(action, arg1, arg2, database, trigger):
            if getattr(action, 'value', action) in _DENY_ACTIONS:
                return _SQLITE_DENY
            return 0  # read-side codes (READ/SELECT/PRAGMA/FUNCTION/...) pass

        try:
            conn.set_authorizer(_authorizer)
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.set_authorizer(None)  # re-arm writers on the shared connection

    _fts_migration_lock = threading.Lock()

    def _migrate_fts_file_id(self, conn):
        """Rebuild the FTS table once if file_id is still an indexed column.

        Indexes written before file_id became UNINDEXED return false positives
        for numeric terms (the file's own id matched). Rows are copied into a
        rebuilt table, so an existing index survives the upgrade instead of
        being thrown away.
        """
        with SearchDatabase._fts_migration_lock:
            try:
                row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='content'"
                ).fetchone()
                if not row or 'unindexed' in (row[0] or '').lower():
                    return
                conn.execute('''
                    CREATE VIRTUAL TABLE IF NOT EXISTS content_v2 USING fts5(
                        file_id UNINDEXED,
                        preview,
                        full_content,
                        tokenize='porter unicode61'
                    )
                ''')
                conn.execute('''
                    INSERT INTO content_v2 (file_id, preview, full_content)
                    SELECT file_id, preview, full_content FROM content
                ''')
                conn.execute('DROP TABLE content')
                conn.execute('ALTER TABLE content_v2 RENAME TO content')
                conn.commit()
            except sqlite3.OperationalError:
                # Another connection already rebuilt it; this one can carry on.
                conn.rollback()

    def _drop_reserved_tables(self, conn):
        """Drop the reserved-but-unused tables that older schemas created.

        index_state, index_versions and search_cache were reserved "for future
        use" from Phase 1, but nothing ever wrote them: query results are
        served live from FTS5, and per-file freshness rides on
        files.modified_at_epoch. A JSON result cache keyed on query+time-range
        would go stale on every re-scan unless it tracked re-derived
        ingestion rules too, and index_state only re-expressed what the files
        table already knows — so all three are retired instead of adopted.
        Dropping a table takes its indexes (idx_state_hash, idx_cache_hash,
        idx_cache_expires) with it. No-op on fresh databases, since the
        schema below no longer creates them.
        """
        try:
            names = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND "
                "name IN ('index_state', 'index_versions', 'search_cache')"
            ).fetchall()]
            if not names:
                return
            for name in names:
                conn.execute(f'DROP TABLE IF EXISTS "{name}"')
            conn.commit()
        except sqlite3.OperationalError:
            # Another connection already dropped them; this one can carry on.
            conn.rollback()

    def _rename_history_category(self, conn):
        """Rename search_history.category to query_type in older index files.

        The column always stored query kinds ('fts', …) — SearchHistory.add
        writes its query_type argument there — so the old name was a misnomer
        that read as "file category". Rename in place (SQLite >= 3.25) rather
        than reusing the slot for a second meaning; existing rows survive.
        """
        try:
            cols = [row[1] for row in
                    conn.execute('PRAGMA table_info(search_history)').fetchall()]
            if 'category' in cols and 'query_type' not in cols:
                conn.execute(
                    'ALTER TABLE search_history RENAME COLUMN category TO query_type')
                conn.commit()
        except sqlite3.OperationalError:
            # Another connection already renamed it; this one can carry on.
            conn.rollback()

    def _initialize_schema(self):
        """Create database schema if it doesn't exist."""
        conn = self._get_connection()
        cursor = conn.cursor()
        
        # Set busy timeout for concurrent access (without WAL to avoid locking issues)
        cursor.execute('PRAGMA busy_timeout=10000')
        # Note: Using default rollback journal mode for thread safety
        # WAL mode can cause locking issues with multiple threads
        
        # Files table - core file metadata
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                full_path TEXT UNIQUE NOT NULL,
                size_bytes INTEGER NOT NULL,
                size_human TEXT NOT NULL,
                md5 TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                extension TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_category TEXT NOT NULL,
                created_at TEXT,
                modified_at TEXT,
                accessed_at TEXT,
                content_available INTEGER DEFAULT 0,
                content_preview TEXT,
                created_at_epoch REAL,
                modified_at_epoch REAL,
                accessed_at_epoch REAL
            )
        ''')
        
        # Old digests lack coverage information: force a rescan before
        # treating them as full-content matches.
        with SearchDatabase._fts_migration_lock:
            columns = {row[1] for row in cursor.execute('PRAGMA table_info(files)')}
            for name, declaration in (
                    ('hash_mode', "TEXT NOT NULL DEFAULT 'unknown'"),
                    ('hash_limit_bytes', "INTEGER NOT NULL DEFAULT 0"),
                    ('hash_signature', "TEXT NOT NULL DEFAULT ''")):
                if name not in columns:
                    cursor.execute(f'ALTER TABLE files ADD COLUMN {name} {declaration}')
            conn.commit()

        # Create FTS5 virtual table for full-text search
        # Using 'porter' tokenizer for stemming and 'unicode61' for proper tokenization
        cursor.execute('''
            CREATE VIRTUAL TABLE IF NOT EXISTS content USING fts5(
                file_id UNINDEXED,
                preview,
                full_content,
                tokenize='porter unicode61'
            )
        ''')
        # file_id is UNINDEXED on purpose: while it was an indexed column, a
        # numeric query matched the internal row id ("1" returned whatever file
        # happened to have id 1). Older index files are migrated below.
        self._migrate_fts_file_id(conn)
        
        # Tags table for user-defined or auto-generated tags
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                tag TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (file_id) REFERENCES files(id) ON DELETE CASCADE,
                UNIQUE(file_id, tag)
            )
        ''')
        
        # Search history table for Phase 3
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                query TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                result_count INTEGER DEFAULT 0,
                query_type TEXT,
                query_hash TEXT UNIQUE
            )
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_history_timestamp 
            ON search_history(timestamp DESC)
        ''')
        
        # index_state, index_versions and search_cache used to be created here
        # as "reserved for future use" tables that nothing ever wrote (see
        # _drop_reserved_tables). They are no longer created on fresh
        # databases, and older index files get them dropped on open.
        # _rename_history_category fixes the same file's search_history.
        self._drop_reserved_tables(conn)
        self._rename_history_category(conn)
        
        # Search suggestions table for Phase 5
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS search_suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                term TEXT NOT NULL,
                category TEXT NOT NULL,
                suggestion_type TEXT NOT NULL,
                count INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_suggestions_term 
            ON search_suggestions(term)
        ''')
        
        # Watch alerts table for folder-change monitoring dashboard
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS watch_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                path TEXT NOT NULL,
                name TEXT NOT NULL,
                watch_path TEXT,
                acknowledged INTEGER DEFAULT 0
            )
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_alerts_created
            ON watch_alerts(created_at DESC)
        ''')

        # Index for faster queries
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_files_path ON files(full_path)
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_files_extension ON files(extension)
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_files_category ON files(file_category)
        ''')
        cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_files_modified ON files(modified_at_epoch)
        ''')
        
        conn.commit()
    
    def _ensure_connection(self):
        """Ensure we have a valid connection (for multi-threading scenarios)."""
        self._get_connection()  # same creation path (row_factory, pragmas, schema)
    
    def insert_file(self, file_data: Dict) -> int:
        """Atomically replace metadata, hash provenance and searchable text."""
        with self._get_connection():
            return self._insert_file(file_data)

    def _insert_file(self, file_data: Dict) -> int:
        """
        Insert or update a file record.
        Returns the file ID.
        """
        conn = self._get_connection()
        cursor = conn.cursor()
        
        # Check if file already exists
        cursor.execute('SELECT id FROM files WHERE full_path = ?', (file_data['full_path'],))
        existing = cursor.fetchone()
        
        if existing:
            # Update existing record
            cursor.execute('''
                UPDATE files SET
                    name = ?,
                    size_bytes = ?,
                    size_human = ?,
                    md5 = ?,
                    sha256 = ?,
                    extension = ?,
                    file_type = ?,
                    file_category = ?,
                    created_at = ?,
                    modified_at = ?,
                    accessed_at = ?,
                    content_available = ?,
                    content_preview = ?,
                    created_at_epoch = ?,
                    modified_at_epoch = ?,
                    accessed_at_epoch = ?
                WHERE id = ?
            ''', (
                file_data['name'],
                file_data['size_bytes'],
                file_data['size_human'],
                file_data['md5'],
                file_data['sha256'],
                file_data['extension'],
                file_data['file_type'],
                file_data['file_category'],
                file_data.get('created_at'),
                file_data.get('modified_at'),
                file_data.get('accessed_at'),
                1 if file_data.get('content') else 0,
                file_data.get('content_preview'),
                file_data.get('created_at_epoch'),
                file_data.get('modified_at_epoch'),
                file_data.get('accessed_at_epoch'),
                existing['id']
            ))
            file_id = existing['id']
        else:
            # Insert new record
            cursor.execute('''
                INSERT INTO files (
                    name, full_path, size_bytes, size_human, md5, sha256,
                    extension, file_type, file_category, created_at, modified_at,
                    accessed_at, content_available, content_preview,
                    created_at_epoch, modified_at_epoch, accessed_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                file_data['name'],
                file_data['full_path'],
                file_data['size_bytes'],
                file_data['size_human'],
                file_data['md5'],
                file_data['sha256'],
                file_data['extension'],
                file_data['file_type'],
                file_data['file_category'],
                file_data.get('created_at'),
                file_data.get('modified_at'),
                file_data.get('accessed_at'),
                1 if file_data.get('content') else 0,
                file_data.get('content_preview'),
                file_data.get('created_at_epoch'),
                file_data.get('modified_at_epoch'),
                file_data.get('accessed_at_epoch')
            ))
            file_id = cursor.lastrowid
        
        cursor.execute('''UPDATE files SET hash_mode=?, hash_limit_bytes=?,
                          hash_signature=? WHERE id=?''',
                       (file_data.get('hash_mode', 'unknown'),
                        file_data.get('hash_limit_bytes', 0),
                        file_data.get('hash_signature', ''), file_id))
        # Replacement metadata and FTS text belong to the same transaction.
        content = file_data.get('content')
        if not content:
            cursor.execute('DELETE FROM content WHERE file_id = ?', (file_id,))
        if content:
            # Check if FTS5 record exists
            cursor.execute('SELECT file_id FROM content WHERE file_id = ?', (file_id,))
            if cursor.fetchone():
                # Update existing FTS5 record
                cursor.execute('''
                    UPDATE content SET preview = ?, full_content = ? WHERE file_id = ?
                ''', (file_data.get('content_preview', ''), content, file_id))
            else:
                # Insert new FTS5 record
                cursor.execute('''
                    INSERT INTO content (file_id, preview, full_content) VALUES (?, ?, ?)
                ''', (file_id, file_data.get('content_preview', ''), content))
        
        conn.commit()
        return file_id
    
    def get_file_by_id(self, file_id: int) -> Optional[Dict]:
        """Retrieve a file record by ID."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM files WHERE id = ?', (file_id,))
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None
    
    def get_file_by_path(self, full_path: str) -> Optional[Dict]:
        """Retrieve a file record by full path."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM files WHERE full_path = ?', (full_path,))
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None
    
    def delete_file_by_path(self, full_path: str) -> bool:
        """Delete a file record by full path and its FTS5 content."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        # Get file ID
        cursor.execute('SELECT id FROM files WHERE full_path = ?', (full_path,))
        row = cursor.fetchone()
        if not row:
            return False
        
        file_id = row['id']
        
        # Delete FTS5 content and tags first (cascade via FK plus a belt for
        # connections that predate the foreign_keys pragma).
        cursor.execute('DELETE FROM content WHERE file_id = ?', (file_id,))
        cursor.execute('DELETE FROM tags WHERE file_id = ?', (file_id,))
        
        # Delete file record
        cursor.execute('DELETE FROM files WHERE id = ?', (file_id,))
        
        conn.commit()
        return cursor.rowcount > 0
    
    def search_files(self, query: str, limit: int = 100, offset: int = 0) -> Tuple[List[Dict], int]:
        """
        Search files using FTS5.
        Returns (results, total_count).
        """
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        # FTS5 search - use bm25() for ranking (ASC = best matches first)
        cursor.execute('''
            SELECT f.*, content.rank
            FROM files f
            JOIN content ON f.id = content.file_id
            WHERE content MATCH ?
            ORDER BY bm25(content) ASC
            LIMIT ? OFFSET ?
        ''', (query, limit, offset))
        
        results = [dict(row) for row in cursor.fetchall()]
        
        # Get total count
        cursor.execute('''
            SELECT COUNT(*) as count FROM content WHERE content MATCH ?
        ''', (query,))
        total = cursor.fetchone()['count']
        
        return results, total
    
    def get_all_files(self, limit: int = None, offset: int = 0) -> List[Dict]:
        """Retrieve all files with optional pagination."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        if limit:
            cursor.execute('SELECT * FROM files ORDER BY modified_at_epoch DESC LIMIT ? OFFSET ?', (limit, offset))
        else:
            cursor.execute('SELECT * FROM files ORDER BY modified_at_epoch DESC')
        
        return [dict(row) for row in cursor.fetchall()]
    
    def get_all_files_meta(self) -> List[Dict]:
        """Every indexed row except content_preview.

        The dashboard dataframes load the whole index; dropping the preview text
        keeps them from carrying a few hundred characters of text for every file
        in the index.
        """
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, name, full_path, size_bytes, size_human, md5, sha256,
                   extension, file_type, file_category, created_at, modified_at,
                   accessed_at, content_available, created_at_epoch,
                   modified_at_epoch, accessed_at_epoch, hash_mode,
                   hash_limit_bytes, hash_signature
            FROM files ORDER BY modified_at_epoch DESC
        ''')
        return [dict(row) for row in cursor.fetchall()]

    def get_file_count(self) -> int:
        """Get total number of indexed files."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) as count FROM files')
        return cursor.fetchone()['count']
    
    def get_content_count(self) -> int:
        """Number of files with extracted full-text content (FTS index)."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) as count FROM content')
        return cursor.fetchone()['count']

    def delete_file(self, file_id: int) -> bool:
        """Delete a file record and its FTS5 content (and its tags)."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        # Delete FTS5 content and tags first (FK cascade is enforced via the
        # foreign_keys pragma, but these explicit deletes keep the purge
        # honest on any connection that never set the pragma).
        cursor.execute('DELETE FROM content WHERE file_id = ?', (file_id,))
        cursor.execute('DELETE FROM tags WHERE file_id = ?', (file_id,))
        
        # Delete file record
        cursor.execute('DELETE FROM files WHERE id = ?', (file_id,))
        
        conn.commit()
        return cursor.rowcount > 0
    
    def clear_all(self):
        """Clear all indexed data."""
        self._ensure_connection()
        conn = self._get_connection()
        cursor = conn.cursor()
        
        cursor.execute('DELETE FROM content')
        cursor.execute('DELETE FROM tags')
        cursor.execute('DELETE FROM files')
        cursor.execute('DELETE FROM search_history')
        cursor.execute('DELETE FROM search_suggestions')
        
        conn.commit()
    
    # --- Tags ---
    #
    # Tag writes are deliberately single-statement transactions (one INSERT or
    # DELETE, then commit) so the UI never holds the write lock across a read:
    # one file at a time keeps the file watcher's writer ahead in the queue
    # instead of starving it behind a batching transaction. With
    # foreign_keys=ON an insert against a missing file id is an error, not a
    # quiet write — add_tag probes first and returns False instead.

    @staticmethod
    def _norm_tag(tag: str) -> str:
        """Tags are stored trimmed and case-folded, so chip add/remove and
        search agree on one spelling."""
        return (tag or '').strip().lower()

    def _resolve_file_id(self, path_or_id) -> Optional[int]:
        """Accept a file id, or a full path that gets looked up."""
        if isinstance(path_or_id, str):
            row = self._get_connection().execute(
                'SELECT id FROM files WHERE full_path = ?', (path_or_id,)).fetchone()
            return row['id'] if row else None
        return path_or_id

    def add_tag(self, file_id, tag: str) -> bool:
        """Attach a tag to a file (id or full path). True if the tag was new.

        Unknown files and re-adds both report False: the existence probe
        turns "no such file" into a plain miss (foreign_keys would raise on
        that insert, and ON CONFLICT clauses do not paper over FK errors),
        while UNIQUE(file_id, tag) makes the re-add a no-op.
        """
        file_id = self._resolve_file_id(file_id)
        tag = self._norm_tag(tag)
        if file_id is None or not tag:
            return False
        conn = self._get_connection()
        cursor = conn.cursor()
        if not cursor.execute('SELECT 1 FROM files WHERE id = ?', (file_id,)).fetchone():
            return False
        cursor.execute(
            'INSERT OR IGNORE INTO tags (file_id, tag) VALUES (?, ?)',
            (file_id, tag))
        conn.commit()
        return cursor.rowcount > 0

    def remove_tag(self, file_id, tag: str) -> bool:
        """Detach a tag from a file (id or full path). True if it was set."""
        file_id = self._resolve_file_id(file_id)
        tag = self._norm_tag(tag)
        if file_id is None or not tag:
            return False
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM tags WHERE file_id = ? AND tag = ?',
                       (file_id, tag))
        conn.commit()
        return cursor.rowcount > 0

    def tags_for(self, path_or_id) -> List[str]:
        """Tags of one file, alphabetical. Accepts a file id or a full path."""
        self._ensure_connection()
        file_id = self._resolve_file_id(path_or_id)
        if file_id is None:
            return []
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT tag FROM tags WHERE file_id = ? ORDER BY tag',
                       (file_id,))
        return [row['tag'] for row in cursor.fetchall()]

    def search_by_tag(self, tag: str, limit: int = 100,
                      offset: int = 0) -> Tuple[List[Dict], int]:
        """Files carrying a tag (any file tagged exactly `tag`).

        Returns (results, total_count) like the other search helpers; the
        join drives off the LOWER(tag) expression the tag filter in the VPL
        engine uses, so both entry points see the same rows.
        """
        self._ensure_connection()
        tag = self._norm_tag(tag)
        if not tag:
            return [], 0
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT f.* FROM files f
            JOIN tags t ON f.id = t.file_id
            WHERE LOWER(t.tag) = ?
            ORDER BY f.modified_at_epoch DESC
            LIMIT ? OFFSET ?
        ''', (tag, limit, offset))
        results = [dict(row) for row in cursor.fetchall()]
        cursor.execute(
            'SELECT COUNT(*) as count FROM tags WHERE LOWER(tag) = ?', (tag,))
        total = cursor.fetchone()['count']
        return results, total

    # --- Watch alerts ---

    def add_alert(self, event_type: str, path: str, name: str, watch_path: str = None) -> int:
        """Record a folder-change alert. Returns the alert id."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO watch_alerts (created_at, event_type, path, name, watch_path)
            VALUES (?, ?, ?, ?, ?)
        ''', (datetime.now().isoformat(timespec='seconds'), event_type, path, name, watch_path))
        # Keep the table bounded
        cursor.execute('''
            DELETE FROM watch_alerts WHERE id NOT IN (
                SELECT id FROM watch_alerts ORDER BY created_at DESC LIMIT 5000
            )
        ''')
        conn.commit()
        return cursor.lastrowid

    def get_alerts(self, limit: int = 200, include_acknowledged: bool = True) -> List[Dict]:
        """Retrieve recent watch alerts, newest first."""
        conn = self._get_connection()
        cursor = conn.cursor()
        query = 'SELECT * FROM watch_alerts'
        if not include_acknowledged:
            query += ' WHERE acknowledged = 0'
        query += ' ORDER BY created_at DESC, id DESC LIMIT ?'
        cursor.execute(query, (limit,))
        return [dict(row) for row in cursor.fetchall()]

    def get_unacknowledged_alert_count(self) -> int:
        """Count alerts the user has not acknowledged yet."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) as count FROM watch_alerts WHERE acknowledged = 0')
        return cursor.fetchone()['count']

    def acknowledge_alert(self, alert_id: int) -> bool:
        """Mark a single alert as acknowledged."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('UPDATE watch_alerts SET acknowledged = 1 WHERE id = ?', (alert_id,))
        conn.commit()
        return cursor.rowcount > 0

    def acknowledge_all_alerts(self) -> int:
        """Mark all pending alerts as acknowledged. Returns count updated."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('UPDATE watch_alerts SET acknowledged = 1 WHERE acknowledged = 0')
        conn.commit()
        return cursor.rowcount

    def clear_alerts(self) -> int:
        """Delete all alerts. Returns count deleted."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM watch_alerts')
        conn.commit()
        return cursor.rowcount

    def get_indexed_mtime(self, full_path: str) -> Optional[float]:
        """Return the stored modified_at_epoch for a path, or None if not indexed."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT modified_at_epoch FROM files WHERE full_path = ?', (full_path,))
        row = cursor.fetchone()
        if row:
            return row['modified_at_epoch']
        return None

    def close(self):
        """Close all database connections."""
        if hasattr(self._local, 'connection') and self._local.connection:
            self._local.connection.close()
            self._local.connection = None
    
    def __del__(self):
        """Destructor to ensure connection cleanup."""
        try:
            self.close()
        except Exception:
            pass


# Convenience function for single-use scenarios
def get_database(db_path: str = None) -> SearchDatabase:
    """Get a new database instance."""
    return SearchDatabase(db_path)
