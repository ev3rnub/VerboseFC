"""Regression tests for the 11/05 production fixes.

Run from src/:  python test_regressions.py

Covers the behaviours that were broken (or unguarded) before the fixes:
  1. FTS5 no longer indexes file_id, so numeric queries cannot match an id.
  2. An index written with the old FTS table is rebuilt in place, keeping rows.
  3. The content-size cap is enforced and counted (content_skipped).
  4. Archive members are read with a cap, and the member count is capped.
  5. A single file read is bounded, so a huge text file cannot balloon memory.
  6. duplicate_mover_targets refuses to move every copy when the kept copy is
     unknown (the old duplicate tool treated "no selection" as "move all").
  7. get_all_files_meta returns listing columns without the content blob.
  8. The events-tab preview is a ±50-char window centred on the first term hit,
     read from the FULL stored content (F12) — not a head-truncated dump.
  9. The CSV and JSON exports beside a result page carry the same rows, and the
     four dead export/preview helpers in verboseFC.py stay deleted (F12).
 10. HTML/XML dispatch through BeautifulSoup before the plain-text path (F3):
     script/style/attribute noise is stripped when bs4 is installed, and
     a successful parse returns stripped text, including empty for script-only and style-only pages. Raw source is only the read/parse-failure fallback.
 11. The retired Phase-3 schema (search_cache/index_state/index_versions and the
     search_history.category column) is dropped/renamed when an old index file
     is opened, and db_stats still renders on old and new files alike (F7).
 12. The events-tab snippet centres on search-stage terms only. The term list
     is the one `_execute` stores (`out['terms']`), not a hand-built list, so
     a `where` field name cannot pull the window off a later search hit.
 13. read_query refuses every write, including WITH-prefixed DML.
"""

import csv
import io
import json
import sqlite3
import sys
import tempfile
import zipfile
from pathlib import Path

try:
    import bs4  # noqa: F401  (markup path vs raw-text fallback is chosen by env)
    HAVE_BS4 = True
except ImportError:
    HAVE_BS4 = False

from content_extractor import (ARCHIVE_MEMBER_READ_BYTES, MAX_ARCHIVE_ENTRIES,
                               MAX_CONTENT_CHARS, ContentExtractor)
from db import SearchDatabase
from db_stats import collect_db_stats
from enhanced_features import SearchHistory
from file_actions import duplicate_mover_targets
from indexer import FileIndexer

FAILURES = []


def check(name, condition, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else '  <- ' + detail}")
    if not condition:
        FAILURES.append(name)


def check_read_only(tmp):
    """8. read_query is a real read boundary (the F15 QA finding).

    A WITH-prefixed DELETE/UPDATE/INSERT used to pass the prefix guard, run,
    and commit through the shared thread-local connection. Now a per-call
    SQLite authorizer refuses write/DDL action codes instead, and the
    shared connection must stay writable for the next indexing write on
    the same thread (insert_file/delete_file share it).
    """
    ro_path = str(tmp / 'ro.db')
    ro = SearchDatabase(ro_path)
    ro.read_query('SELECT 1')  # opens the thread-local conn; builds the schema
    seed = sqlite3.connect(ro_path)
    seed.execute(
        "INSERT INTO files (name, full_path, size_bytes, size_human, md5, sha256,"
        " extension, file_type, file_category)"
        " VALUES ('keep.txt', '/t/keep.txt', 4, '4 B', 'm', 's', '.txt', 'Text', 'text')")
    seed.commit()
    seed.close()

    def left_behind():
        conn = sqlite3.connect(ro_path)
        try:
            return conn.execute('SELECT COUNT(*), GROUP_CONCAT(name) FROM files').fetchone()
        finally:
            conn.close()

    def refuses(label, sql):
        try:
            rows = ro.read_query(sql)
        except (ValueError, sqlite3.Error):
            return True
        check(label, False, f'read_query ran it and returned {rows!r}')
        return False

    if refuses('WITH DELETE raises', 'WITH d AS (SELECT 1) DELETE FROM files'):
        check('WITH DELETE keeps the row', left_behind() == (1, 'keep.txt'),
              repr(left_behind()))
    if refuses('WITH UPDATE raises',
               "WITH d AS (SELECT 1) UPDATE files SET name = 'pwned' WHERE id = 1"):
        check('WITH UPDATE keeps the name', left_behind() == (1, 'keep.txt'),
              repr(left_behind()))
    if refuses('WITH INSERT raises',
               "WITH d AS (SELECT 'new.txt' AS n, '/t/new.txt' AS p)"
               " INSERT INTO files (name, full_path, size_bytes, size_human, md5,"
               " sha256, extension, file_type, file_category)"
               " SELECT n, p, 4, '4 B', 'm', 's', '.txt', 'Text', 'text' FROM d"):
        check('WITH INSERT keeps the count at one', left_behind()[0] == 1,
              repr(left_behind()))
    for sql in ('DELETE FROM files',
                "UPDATE files SET name = 'pwned' WHERE id = 1",
                'INSERT INTO files (name, full_path, size_bytes, size_human, md5, sha256,'
                ' extension, file_type, file_category)'
                " VALUES ('x.txt', '/t/x.txt', 1, '1 B', 'm', 's', '.txt', 'Text', 'text')",
                'DROP TABLE content'):
        refuses('plain write raises: ' + sql[:20], sql)
    check('plain writes keep the row', left_behind() == (1, 'keep.txt'),
          repr(left_behind()))

    got = ro.read_query('SELECT name FROM files WHERE name = ?', ('keep.txt',))
    check('dict rows on select', got == [{'name': 'keep.txt'}], repr(got))
    # the one production caller (_test_regex in ingestion_page) reads this shape:
    # the FTS5 join must keep working with the authorizer installed.
    check('FTS join readable through the authorizer',
          isinstance(ro.read_query('SELECT f.name, c.full_content FROM files f'
                                   ' JOIN content c ON c.file_id = f.id LIMIT 2000'), list))
    check('WITH ... SELECT read still works',
          ro.read_query('WITH s AS (SELECT name FROM files) SELECT name FROM s')
          == [{'name': 'keep.txt'}],
          'read-only CTEs must not be collateral damage of the DML refusal')

    # and the authorizer must not stay installed for the next writer on the
    # same thread-local connection (writers share it with readers):
    conn = ro._get_connection()
    try:
        conn.execute("INSERT INTO files (name, full_path, size_bytes, size_human, md5,"
                     " sha256, extension, file_type, file_category)"
                     " VALUES ('writer.txt', '/t/w.txt', 1, '1 B', 'm', 's', '.txt',"
                     " 'Text', 'text')")
        conn.rollback()
        check('shared conn writable again after read_query', True)
    except Exception as exc:
        check('shared conn writable again after read_query', False, repr(exc))
    ro.close()


def main():
    tmp = Path(tempfile.mkdtemp(prefix='vfc_regress_'))

    # --- 1. fresh index: numeric term must not match the row id --------------
    db = SearchDatabase(str(tmp / 'fresh.db'))
    indexer = FileIndexer(db)
    doc = tmp / 'report.txt'
    doc.write_text('quarterly revenue for the kettle project', encoding='utf-8')
    fid = indexer.index_file(doc)
    check('fixture indexed', bool(fid), repr(fid))
    _rows, total = db.search_files(str(fid))
    check('numeric query does not match file_id', total == 0, f'{total} rows for "{fid}"')
    _rows, total = db.search_files('kettle')
    check('word query still matches content', total == 1, f'{total} rows')

    # --- 2. legacy index is migrated in place --------------------------------
    legacy_path = str(tmp / 'legacy.db')
    db2 = SearchDatabase(legacy_path)
    doc2 = tmp / 'legacy_note.txt'
    doc2.write_text('archaeopteryx legacy migration marker', encoding='utf-8')
    fid2 = db2.insert_file({
        'name': doc2.name, 'full_path': str(doc2), 'size_bytes': doc2.stat().st_size,
        'size_human': '1 KB', 'md5': 'x', 'sha256': 'y', 'extension': '.txt',
        'file_type': 'Text', 'file_category': 'text', 'created_at': '0', 'modified_at': '0',
        'accessed_at': '0', 'created_at_epoch': 0, 'modified_at_epoch': 0, 'accessed_at_epoch': 0,
        'content': 'archaeopteryx legacy migration marker',
        'content_preview': 'archaeopteryx legacy migr…', 'content_available': 1})
    conn2 = db2._get_connection()
    # Rewrite the FTS table the way the old code created it: file_id indexed.
    conn2.execute('DROP TABLE content')
    conn2.execute('''
        CREATE VIRTUAL TABLE content USING fts5(
            file_id, preview, full_content, tokenize='porter unicode61'
        )
    ''')
    conn2.execute("INSERT INTO content (file_id, preview, full_content) VALUES (?, ?, ?)",
                  (fid2, 'archaeopteryx legacy migr…', 'archaeopteryx legacy migration marker'))
    conn2.commit()
    check('legacy index has the false positive',
          conn2.execute("SELECT COUNT(*) FROM content WHERE content MATCH '1'").fetchone()[0] == 1,
          'expected the old table to match the numeric id')
    db2.close()

    db3 = SearchDatabase(legacy_path)          # opening it must migrate
    conn3 = db3._get_connection()
    schema = conn3.execute("SELECT sql FROM sqlite_master WHERE name='content'").fetchone()[0]
    check('legacy FTS table rebuilt with UNINDEXED file_id', 'unindexed' in schema.lower(), schema)
    kept = conn3.execute('SELECT file_id, full_content FROM content').fetchall()
    check('legacy rows preserved by the migration',
          len(kept) == 1 and kept[0]['full_content'].startswith('archaeopteryx'), repr(kept))
    _r, total = db3.search_files('archaeopteryx')
    check('migrated index still searches', total == 1, f'{total} rows')
    _r, total = db3.search_files(str(fid2))
    check('migrated index loses the numeric false positive', total == 0, f'{total} rows')
    db3.close()

    # --- 3. size cap enforced and counted ------------------------------------
    big = tmp / 'huge.log'
    big.write_text('needle in a very large haystack ' * 4000, encoding='utf-8')  # ~116 KB
    db4 = SearchDatabase(str(tmp / 'cap.db'))
    capped = FileIndexer(db4, max_content_size=10_000)
    big_id = capped.index_file(big)
    row = db4.get_file_by_id(big_id)
    stats = capped.get_stats()
    check('oversized file stored without content',
          row['content_available'] == 0, repr(row['content_available']))
    check('oversized file counted as content_skipped',
          stats['content_skipped'] == 1, repr(stats))
    small = tmp / 'small.log'
    small.write_text('needle in a small haystack', encoding='utf-8')
    small_id = capped.index_file(small)
    check('file under the cap still gets content',
          db4.get_file_by_id(small_id)['content_available'] == 1)

    # --- 4. archive members: count and read size both capped ------------------
    archive = tmp / 'many.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        for i in range(MAX_ARCHIVE_ENTRIES + 150):
            zf.writestr(f'member_{i}.txt', f'marker_{i} ' + 'z' * 20000)
    full, preview = ContentExtractor().extract_archive_content(archive)
    members = [ln for ln in full.split('\n') if ln.endswith('.txt:')]
    check('archive member count capped', len(members) <= MAX_ARCHIVE_ENTRIES, f'{len(members)} members')
    check('archive text bounded', len(full) <= MAX_ARCHIVE_ENTRIES * 1000 + 200 * len(members),
          f'{len(full)} chars')
    single = tmp / 'one.zip'
    with zipfile.ZipFile(single, 'w') as zf:
        zf.writestr('big_member.txt', 'q' * 500_000)
    full_one, _p = ContentExtractor().extract_archive_content(single)
    check('single archive member read capped',
          len(full_one) <= ARCHIVE_MEMBER_READ_BYTES, f'{len(full_one)} chars')

    # --- 5. plain file read bounded ------------------------------------------
    huge_text = tmp / 'huge_text.txt'
    huge_text.write_text('lorem ipsum dolor sit amet ' * (MAX_CONTENT_CHARS // 9), encoding='utf-8')
    db5 = SearchDatabase(str(tmp / 'huge.db'))
    loose = FileIndexer(db5, max_content_size=0)   # 0 disables the size gate
    huge_id = loose.index_file(huge_text)
    check('oversized text file is indexed',
          db5.get_file_by_id(huge_id)['content_available'] == 1)
    stored = db5._get_connection().execute(
        'SELECT full_content FROM content WHERE file_id = ?', (huge_id,)).fetchone()[0]
    check('stored text is capped per file',
          len(stored) <= MAX_CONTENT_CHARS + 60, f'{len(stored)} chars stored')
    _r, total = db5.search_files('lorem')
    check('bounded extraction keeps the file searchable', total == 1, f'{total} rows')
    db5.close()

    # --- 6. duplicate mover refuses to move everything ------------------------
    paths = ['/x/a.txt', '/x/b.txt', '/x/c.txt']
    targets, skip = duplicate_mover_targets(paths, None)
    check('no keeper selected -> nothing moved', targets == [] and skip, repr((targets, skip)))
    targets, skip = duplicate_mover_targets(paths, '/x/gone.txt')
    check('keeper not in group -> nothing moved', targets == [] and skip, repr((targets, skip)))
    targets, skip = duplicate_mover_targets(paths, '/x/b.txt')
    check('keeper kept, others moved', skip is None and targets == ['/x/a.txt', '/x/c.txt'],
          repr(targets))

    # --- 7. listing query stays light -----------------------------------------
    metas = db.get_all_files_meta()
    check('listing query omits content_preview',
          metas and 'content_preview' not in metas[0] and 'full_path' in metas[0],
          repr(sorted(metas[0])) if metas else 'no rows')

    # --- 8. match-centred previews (F12) --------------------------------------
    from search_page import _execute, _export_payloads, _match_snippet, _page_previews
    from vpl_parser import parse_vpl, run_vpl

    text8 = 'a' * 200 + ' needle here' + 'b' * 300
    win8 = text8[151:257].replace('needle', '**needle**')
    check('preview window is ±50 chars centred on the first hit',
          _match_snippet(text8, ['needle']) == '…' + win8 + '…',
          repr(_match_snippet(text8, ['needle'])[:48]))
    check('no hit -> no preview', _match_snippet(text8, ['milk']) == '')
    check('empty text or terms -> no preview',
          _match_snippet(text8, []) == '' and _match_snippet('', ['needle']) == '')

    # End to end through the pipeline: memo.txt keeps `kettle` at char 630,
    # past the stored preview's head, where the old events tab could not show it.
    memo = tmp / 'memo.txt'
    memo.write_text('filler ' * 90 + 'kettle' + ' filler' * 90, encoding='utf-8')
    db6 = SearchDatabase(str(tmp / 'preview.db'))
    FileIndexer(db6).index_file(memo)
    res8 = run_vpl(db6, parse_vpl('search kettle'))
    memo_text = memo.read_text(encoding='utf-8')
    p8 = memo_text.find('kettle')
    want8 = ('…' + memo_text[p8 - 50:p8 + 56].replace('kettle', '**kettle**') + '…')
    snips8 = _page_previews(db6, res8.df, ['kettle'])
    check('page previews read full content and centre on the match',
          len(snips8) == len(res8.df) and snips8[0] == want8, repr(snips8)[:110])
    res9 = run_vpl(db6, parse_vpl('search kettle | fields name'))
    check('projection without `id` degrades to empty previews',
          _page_previews(db6, res9.df, ['kettle']) == [''] * len(res9.df))

    # --- 9. one row set for both export formats (F12) -------------------------
    csv_b, json_b = _export_payloads(res8.df)
    n_csv = len(list(csv.reader(io.StringIO(csv_b.decode('utf-8'))))) - 1
    n_json = len(json.loads(json_b.decode('utf-8')))
    check('JSON export carries the same rows as the CSV export',
          n_json == n_csv == len(res8.df),
          f'{n_json} json vs {n_csv} csv vs {len(res8.df)} df')
    src8 = (Path(__file__).resolve().parent / 'verboseFC.py').read_text(encoding='utf-8')
    check('dead export/preview helpers stay gone from verboseFC',
          not any(f'def {n}' in src8 for n in ('export_results_csv', 'export_results_json',
                                                'show_pdf_preview', 'show_file_preview')),
          'a dead helper survived in verboseFC.py')

    db6.close()

    # --- 8. markup pages: script/CSS bodies must not be indexed ---------------
    # .html/.htm/.xml also sit in TEXT_EXTENSIONS, and the plain-text branch
    # used to win: a script-only page indexed the JavaScript body, a
    # style-only page the CSS. A successful BeautifulSoup parse must now
    # return the stripped text, even when it is empty.
    try:
        import bs4  # noqa: F401
        have_bs4 = True
    except ImportError:
        have_bs4 = False
    if have_bs4:
        script_page = tmp / 'script_only.html'   # fixture: script-only page
        script_page.write_text(
            '<script>var trackerId = "MK-script-body-42"; function track(ev) {}</script>\n',
            encoding='utf-8')
        style_page = tmp / 'style_only.html'     # fixture: style-only page
        style_page.write_text(
            '<html><head><style>body { background: #fff; color: MKcssmarker; }</style></head></html>\n',
            encoding='utf-8')
        mixed_page = tmp / 'mixed_page.html'
        mixed_page.write_text(
            '<html><head><style>body{color:MKcssmarker}</style></head>'
            '<body><p>secret sauce recipe</p><script>var x = "MKscriptbody";</script></body></html>',
            encoding='utf-8')
        ex2 = ContentExtractor()
        s_content, _s_prev = ex2.extract_content(script_page)
        y_content, _y_prev = ex2.extract_content(style_page)
        m_content, _m_prev = ex2.extract_content(mixed_page)
        check('script-only page extracts to whitespace-only text',
              s_content is not None and s_content.strip() == '', repr(s_content))
        check('style-only page extracts to whitespace-only text',
              y_content is not None and y_content.strip() == '', repr(y_content))
        check('markup with real text keeps it and drops script/style',
              m_content is not None and 'secret sauce recipe' in m_content
              and 'MKscriptbody' not in m_content and 'MKcssmarker' not in m_content,
              repr(m_content))
        # end-to-end: after a full index, the script body is not searchable
        db6 = SearchDatabase(str(tmp / 'markup.db'))
        markup_indexer = FileIndexer(db6)
        script_id = markup_indexer.index_file(script_page)
        stored_row = db6._get_connection().execute(
            'SELECT full_content FROM content WHERE file_id = ?', (script_id,)).fetchone()
        stored = stored_row[0] if stored_row else ''
        check('indexed script-only page stores no raw script body',
              'MK-script-body-42' not in (stored or ''), repr(stored)[:120])
        db6.close()
    else:
        print('skip markup extraction checks (beautifulsoup4 not installed)')

    # --- 12. centre on the search stage, not where-clause field names (F12) --
    # The app's own example. `ext`/`log`/`size` sit at the head of the file;
    # the search hit `error` is at char 650. `_events_tab` passes the list
    # `_execute` stores on `out['terms']`.
    from search_page import _execute, _page_previews
    q12 = 'error | where ext==log and size>1mb | sort -size'
    head12 = 'ext log size header '
    text12 = head12 + ('x' * (649 - len(head12))) + ' error' + (' filler' * 30)
    assert text12.find('error') == 650 and text12.find('log') < 20
    db12 = SearchDatabase(str(tmp / 'center.db'))
    db12.insert_file(dict(
        name='app.log', full_path=str(tmp / 'app.log'),
        size_bytes=2 * 1024 ** 2, size_human='2 MB', md5='c12', sha256='C12',
        extension='.log', file_type='text/plain', file_category='text',
        created_at_epoch=1_700_000_000, modified_at_epoch=1_700_000_000,
        content=text12, content_preview=text12[:40]))
    out12 = _execute(db12, q12, 'Any time', None, None)
    check('example query returns the log',
          len(out12['df']) == 1 and out12['df'].iloc[0]['name'] == 'app.log',
          f"terms={out12['terms']!r} rows={len(out12['df'])}")
    snip12 = _page_previews(db12, out12['df'], out12['terms']) if len(out12['df']) else []
    got12 = snip12[0] if snip12 else ''
    check('snippet centres on the search-stage hit, not where-field names',
          '**error**' in got12
          and '**ext**' not in got12 and '**log**' not in got12
          and '**size**' not in got12,
          f"terms={out12['terms']!r} snip={got12[:90]!r}")
    db12.close()

    # --- 13. read_query refuses WITH-prefixed writes (F15) -------------------
    check_read_only(tmp)

    db4.close()
    db.close()

    # --- 11. legacy schema migrated down to the retired shape (F7) -------------
    legacy2_path = str(tmp / 'legacy2.db')
    db8 = SearchDatabase(legacy2_path)
    doc8 = tmp / 'legacy2_note.txt'
    doc8.write_text('archaeopteryx reserved table marker', encoding='utf-8')
    db8.insert_file({
        'name': doc8.name, 'full_path': str(doc8), 'size_bytes': doc8.stat().st_size,
        'size_human': '1 KB', 'md5': 'x', 'sha256': 'y', 'extension': '.txt',
        'file_type': 'Text', 'file_category': 'text', 'created_at': '0', 'modified_at': '0',
        'accessed_at': '0', 'created_at_epoch': 0, 'modified_at_epoch': 0, 'accessed_at_epoch': 0,
        'content': 'archaeopteryx reserved table marker',
        'content_preview': 'archaeopteryx reserved…', 'content_available': 1})
    # Rewrite the file into the pre-F7 shape: seeded reserved tables and a
    # search_history whose 'category' column holds the query kind.
    conn8 = db8._get_connection()
    conn8.executescript('''
        DROP TABLE search_history;
        CREATE TABLE search_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            result_count INTEGER DEFAULT 0,
            category TEXT,
            query_hash TEXT UNIQUE
        );
        CREATE TABLE index_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT UNIQUE NOT NULL,
            file_hash TEXT NOT NULL,
            last_indexed TEXT NOT NULL,
            indexed_version INTEGER DEFAULT 1
        );
        CREATE INDEX idx_state_hash ON index_state(file_hash);
        CREATE TABLE index_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            version INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            file_count INTEGER NOT NULL
        );
        CREATE TABLE search_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query_hash TEXT NOT NULL,
            query_type TEXT NOT NULL,
            results_json TEXT NOT NULL,
            total_count INTEGER NOT NULL,
            cached_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE INDEX idx_cache_hash ON search_cache(query_hash);
        CREATE INDEX idx_cache_expires ON search_cache(expires_at);
        INSERT INTO search_cache (query_hash, query_type, results_json, total_count,
                                 cached_at, expires_at)
        VALUES ('h0', 'fts', '[]', 0, '2026-01-01T00:00:00', '2026-01-02T00:00:00');
        INSERT INTO search_history (query, timestamp, result_count, category, query_hash)
        VALUES ('legacyquery', '2026-01-01T00:00:00', 3, 'fts', 'h1');
    ''')
    conn8.commit()
    db8.close()

    db8 = SearchDatabase(legacy2_path)          # reopen: migration must clean up
    conn8 = db8._get_connection()
    gone = [r[0] for r in conn8.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('index_state','index_versions','search_cache')").fetchall()]
    check('reserved tables dropped on open', not gone, repr(gone))
    cols8 = [c[1] for c in conn8.execute('PRAGMA table_info(search_history)').fetchall()]
    check('search_history category renamed',
          'query_type' in cols8 and 'category' not in cols8, repr(cols8))
    hist8 = SearchHistory(db8)
    kept8 = hist8.get_recent(10)
    check('legacy history row survives rename',
          len(kept8) == 1 and kept8[0]['query_type'] == 'fts', repr(kept8))
    hist8.add('newquery', 2)
    check('history add works on renamed column', len(hist8.get_recent(10)) == 2)
    _r, total8 = db8.search_files('archaeopteryx')
    check('search still works on migrated file', total8 == 1, f'{total8} rows')
    try:
        db8.clear_all()                         # used to clear the dropped tables
        cleared8 = True
    except sqlite3.Error:
        cleared8 = False
    check('clear_all skips dropped tables', cleared8)
    db8.close()

    # The Database tab (collect_db_stats) must cope with old and new index files.
    stats_migrated = collect_db_stats(legacy2_path)
    check('db_stats renders migrated legacy file',
          stats_migrated and 'search_cache' not in stats_migrated['row_counts']
          and stats_migrated['integrity'] == 'ok', repr(stats_migrated.get('row_counts')))
    stats_new = collect_db_stats(str(tmp / 'cap.db'))
    check('db_stats renders new-schema file',
          stats_new and 'search_cache' not in stats_new['row_counts']
          and stats_new['integrity'] == 'ok', repr(stats_new.get('row_counts')))

    print()
    if FAILURES:
        print(f'{len(FAILURES)} REGRESSION TEST(S) FAILED: {", ".join(FAILURES)}')
        return 1
    print('ALL REGRESSION TESTS PASSED')
    return 0


def run():
    """F14 harness wrapper: ONE call-through point for this suite.

    main() prints the FAILURES list itself and returns 1 when there are
    any; asserting on its return code makes `python -m pytest src/` fail
    on a suite that failed, exactly like the plain-script path.
    """
    failed = main()
    assert not failed, f"{len(FAILURES)} check(s) failed: {FAILURES}"


def test_script():
    run()


if __name__ == '__main__':
    sys.exit(main())
