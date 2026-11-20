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
     malformed or bs4-less environments fall back to raw text without raising.
 11. The retired Phase-3 schema (search_cache/index_state/index_versions and the
     search_history.category column) is dropped/renamed when an old index file
     is opened, and db_stats still renders on old and new files alike (F7).
 12. The events-tab snippet centres on search-stage terms only. The term list
     is the one `_execute` stores (`out['terms']`), not a hand-built list, so
     a `where` field name cannot pull the window off a later search hit.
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

    # --- 10. HTML/XML go through BeautifulSoup, not raw tag text --------------
    html_fix = tmp / 'page.html'
    html_fix.write_text(
        '<!DOCTYPE html><html><head>'
        '<style>body { font: stylenoise27 serif; }</style>'
        '<script>var beacon = "scripthash27";</script>'
        '</head><body data-customer="attrtoken27">'
        '<p>lighthouse27 inspection notes</p>'
        '<a href="/x/blink">blink</a></body></html>',
        encoding='utf-8')
    full_h, preview_h = ContentExtractor().extract_content(html_fix)
    if HAVE_BS4:
        check('html markup stripped: script/style absent',
              full_h is not None and 'scripthash27' not in full_h and 'stylenoise27' not in full_h,
              repr(full_h)[:120])
        check('html markup stripped: attribute noise absent',
              full_h is not None and 'attrtoken27' not in full_h, repr(full_h)[:120])
    else:
        check('html raw-text fallback keeps file searchable (no bs4)',
              full_h is not None and 'lighthouse27' in full_h and 'scripthash27' in full_h,
              repr(full_h)[:120])

    db8 = SearchDatabase(str(tmp / 'markup.db'))
    indexer8 = FileIndexer(db8)
    html_id = indexer8.index_file(html_fix)
    row_h = db8.get_file_by_id(html_id)
    check('html file indexed with content', row_h['content_available'] == 1, repr(row_h))
    _r, n_body = db8.search_files('lighthouse27')     # term present as body text
    _r, n_noise = db8.search_files('scripthash27')    # term present only in markup noise
    check('body text searchable through markup path', n_body == 1, f'{n_body} rows')
    if HAVE_BS4:
        check('script-only token gone from stored content and index', n_noise == 0,
              f'{n_noise} rows')

    xml_fix = tmp / 'widget.xml'
    xml_fix.write_text('<?xml version="1.0"?><widget label="attrtoken27"><part name="gearbox77"/>'
                       '</widget>', encoding='utf-8')
    full_x, _px = ContentExtractor().extract_content(xml_fix)
    check('pure-markup XML falls back to raw text (stays searchable)',
          full_x is not None and 'gearbox77' in full_x, repr(full_x)[:120])
    indexer8.index_file(xml_fix)
    _r, n_xml = db8.search_files('gearbox77')
    check('XML attribute-only term stays searchable', n_xml == 1, f'{n_xml} rows')

    # (c) oversized and malformed markup must degrade cleanly, never raise
    big_html = tmp / 'big.html'
    big_html.write_text('<html><body>' + ('filler paragraph text ' * (MAX_CONTENT_CHARS // 18))
                        + '</body></html>', encoding='utf-8')   # ~630 KB, over the read cap
    full_b, _pb = ContentExtractor().extract_content(big_html)
    check('oversized HTML stays inside the content budget',
          full_b is not None and len(full_b) <= MAX_CONTENT_CHARS + 60, f'{len(full_b or "")} chars')

    bad_html = tmp / 'broken.html'
    bad_html.write_bytes(b'<html><div class="x"><p>unclosed \x81\xff <scrIpt>x = scripthash27')
    result_bad = ContentExtractor().extract_content(bad_html)
    check('malformed HTML returns a valid contract tuple, never raises',
          result_bad == (None, None) or (isinstance(result_bad[0], str) and result_bad[0]
                                         and isinstance(result_bad[1], str)),
          repr(result_bad)[:120])

    db8.close()

    # --- 12. centre on the search stage, not where-clause field names (F12) --
    # The app's own example. `ext`/`log`/`size` sit at the head of the file;
    # the search hit `error` is at char 650. `_events_tab` does not build a
    # term list — it passes the list `_execute` stores on `out['terms']`.
    q10 = 'error | where ext==log and size>1mb | sort -size'
    head10 = 'ext log size header '
    # Space at 649 so FTS sees a word, and `error` itself starts at char 650.
    text10 = head10 + ('x' * (649 - len(head10))) + ' error' + (' filler' * 30)
    assert text10.find('error') == 650 and text10.find('log') < 20
    db10 = SearchDatabase(str(tmp / 'center.db'))
    db10.insert_file(dict(
        name='app.log', full_path=str(tmp / 'app.log'),
        size_bytes=2 * 1024 ** 2, size_human='2 MB', md5='c10', sha256='C10',
        extension='.log', file_type='text/plain', file_category='text',
        created_at_epoch=1_700_000_000, modified_at_epoch=1_700_000_000,
        content=text10, content_preview=text10[:40]))
    out10 = _execute(db10, q10, 'Any time', None, None)
    check('example query returns the log',
          len(out10['df']) == 1 and out10['df'].iloc[0]['name'] == 'app.log',
          f"terms={out10['terms']!r} rows={len(out10['df'])}")
    # Same call `_events_tab` makes: the stored list, not a hand-built one.
    snip10 = _page_previews(db10, out10['df'], out10['terms']) if len(out10['df']) else []
    got10 = snip10[0] if snip10 else ''
    check('snippet centres on the search-stage hit, not where-field names',
          '**error**' in got10
          and '**ext**' not in got10 and '**log**' not in got10
          and '**size**' not in got10,
          f"terms={out10['terms']!r} snip={got10[:90]!r}")
    db10.close()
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
