"""Tests for the mini VPL parser/executor."""
import json
import os
import tempfile
import time

from db import SearchDatabase
from vpl_parser import (SearchStage, VplError, WhereStage, add_time_range,
                       parse_vpl, run_vpl, vpl_count, vpl_field_counts,
                       vpl_timeline)

NOW = time.time()


def make_db() -> SearchDatabase:
    path = os.path.join(tempfile.mkdtemp(prefix="vfc_spl_"), "spl.db")
    db = SearchDatabase(path)
    files = [
        dict(name="q1.pdf", full_path="/r/reports/q1.pdf", size_bytes=5 * 1024**2,
             size_human="5 MB", md5="a1", sha256="A1", extension=".pdf",
             file_type="application/pdf", file_category="document",
             created_at_epoch=NOW - 86400 * 2, modified_at_epoch=NOW - 86400 * 2,
             content="quarterly report 2025 revenue", content_preview="quarterly report"),
        dict(name="q2.pdf", full_path="/r/reports/q2.pdf", size_bytes=2 * 1024**2,
             size_human="2 MB", md5="a2", sha256="A2", extension=".pdf",
             file_type="application/pdf", file_category="document",
             created_at_epoch=NOW - 86400 * 40, modified_at_epoch=NOW - 86400 * 40,
             content="quarterly report draft", content_preview="quarterly draft"),
        dict(name="todo.txt", full_path="/r/notes/todo.txt", size_bytes=1024,
             size_human="1 KB", md5="a3", sha256="A3", extension=".txt",
             file_type="text/plain", file_category="text",
             created_at_epoch=NOW - 3600, modified_at_epoch=NOW - 3600,
             content="buy milk", content_preview="buy milk"),
        dict(name="app.log", full_path="/r/data/logs/app.log", size_bytes=10 * 1024**2,
             size_human="10 MB", md5="a4", sha256="A4", extension=".log",
             file_type="text/plain", file_category="text",
             created_at_epoch=NOW - 86400 * 3, modified_at_epoch=NOW - 86400 * 3,
             content="error connection failed error timeout", content_preview="error log"),
        dict(name="photo.png", full_path="/r/photo.png", size_bytes=3 * 1024**2,
             size_human="3 MB", md5="a5", sha256="A5", extension=".png",
             file_type="image/png", file_category="image",
             created_at_epoch=NOW - 86400 * 10, modified_at_epoch=NOW - 86400 * 10),
    ]
    for f in files:
        f.update(hash_mode="full", hash_limit_bytes=0)
        db.insert_file(f)
    return db


def names(res):
    return sorted(res.df['name'].tolist()) if not res.df.empty else []


def main():
    db = make_db()

    def run(q):
        return run_vpl(db, parse_vpl(q))

    r = run('search "quarterly report" not draft')
    assert names(r) == ["q1.pdf"], names(r)
    print("1. search phrase NOT ok")

    r = run('search quarterly | where ext==pdf and size>3mb')
    assert names(r) == ["q1.pdf"], names(r)
    print("2. search + where (ext, size) ok")

    r = run('search quarterly | where modified>7d')
    assert names(r) == ["q1.pdf"], names(r)
    print("3. relative time filter ok")

    r = run('where ext==log and size>5mb')
    assert names(r) == ["app.log"], names(r)
    print("4. where-only pipeline ok")

    r = run('search error | sort -size | head 5')
    assert names(r) == ["app.log"], names(r)
    print("5. sort/head ok")

    r = run('stats count by ext')
    got = dict(zip(r.df['ext'], r.df['count']))
    assert got == {'.pdf': 2, '.txt': 1, '.log': 1, '.png': 1}, got
    print("6. stats count by ext ok")

    r = run('where name contains todo')
    assert names(r) == ["todo.txt"], names(r)
    print("7. contains ok")

    r = run('search quarterly | stats sum(size) as total by ext')
    assert list(r.df['total']) == [7 * 1024**2], list(r.df['total'])
    print("8. stats sum(size) as total ok")

    r = run('where ext==pdf | fields name, size_human')
    assert list(r.df.columns) == ['name', 'size_human'], list(r.df.columns)
    print("9. fields ok")

    r = run('search quarterly OR milk')
    assert names(r) == ["q1.pdf", "q2.pdf", "todo.txt"], names(r)
    print("10. OR ok")

    r = run('search quarterly | where ext==md | sort -date | head 20 | fields name, size_human')
    assert names(r) == [], names(r)  # no .md files in fixture, but query must parse & run
    r = run('search quarterly | sort -date')
    assert names(r) == ["q1.pdf", "q2.pdf"], names(r)  # date alias = modified, newest first
    r = run('where file contains q1')
    assert names(r) == ["q1.pdf"], names(r)
    print("12. date/file aliases ok")

    r = run('where ext==pdf | where category==document')
    assert names(r) == ["q1.pdf", "q2.pdf"], names(r)
    print("12. category field ok")

    stages = parse_vpl('search quarterly')
    assert vpl_count(db, stages) == 2
    got = dict(vpl_field_counts(db, stages, 'ext'))
    assert got == {'.pdf': 2}, got
    got = dict(vpl_field_counts(db, stages, 'category'))
    assert got == {'document': 2}, got
    print("13. vpl_count / vpl_field_counts ok")

    tl = vpl_timeline(db, parse_vpl('where name contains .'))
    assert tl and sum(n for _, n in tl) == 5, tl
    assert all(b % 60 == 0 for b, _ in tl)  # bucketed on a clean ladder width
    print("14. vpl_timeline ok")

    ranged = add_time_range(parse_vpl('search quarterly'), NOW - 86400 * 10, None)
    assert names(run_vpl(db, ranged)) == ["q1.pdf"], names(run_vpl(db, ranged))
    print("15. add_time_range ok")

    st_df = run_vpl(db, parse_vpl('sourcetypes'))
    rows = st_df.df.to_dict('records')
    assert len(rows) == 4, rows  # (.pdf,.txt,.log,.png) x file_type groups
    assert rows[0]['count'] == 2 and rows[0]['extension'] == '.pdf', rows
    scoped = run_vpl(db, parse_vpl('search quarterly | sourcetypes'))
    assert scoped.df['count'].sum() == 2, scoped.df  # only the 2 quarterly pdfs
    print("16. sourcetypes ok")

    fs = run_vpl(db, parse_vpl('fieldsummary 3'))
    assert list(fs.df['field']) == ['name', 'full_path', 'extension'], fs.df
    assert fs.df.iloc[0]['distinct'] == 5 and fs.df.iloc[0]['coverage'] == '100%'
    print("17. fieldsummary ok")

    ix = run_vpl(db, parse_vpl('index list'))
    assert ix.df.iloc[0]['files'] == 5, ix.df  # first row: the index db itself
    roots = {r['index']: r['files'] for _, r in ix.df.iterrows()}
    assert roots.get('/r/reports') == 2, roots
    print("18. index list ok")

    # --- F13: bucket / timechart / tail / top ---------------------------------
    # Every F13 section below is READ-ONLY over the pristine 5-file fixture, so
    # they run BEFORE the sections that add rows (quote.txt, the dedupe copies),
    # whose count-sensitive assertions were written against the pristine set.

    # 19. bucket <span>: fixed-width bucketing on hand-computed ladder bounds
    r = run('search quarterly | bucket 1d')
    got = dict(zip(r.df['bucket'], r.df['count']))
    want = {int((NOW - 86400 * 2) // 86400) * 86400: 1,   # q1.pdf @ NOW-2d
            int((NOW - 86400 * 40) // 86400) * 86400: 1}  # q2.pdf @ NOW-40d
    assert got == want, got
    assert list(r.df.columns) == ['bucket', 'count'] and r.total == 2

    # 20. timechart: auto ladder width (40d span / 1d <= 40 buckets → width 1d),
    # default limit + shape; `by` adds a series column (long-form chart data)
    r = run('timechart count')
    assert sum(r.df['count']) == 5, r.df
    assert all(b % 86400 == 0 for b in r.df['bucket']), r.df  # hand-picked auto width
    assert r.total == len(r.df)  # report rows counted, default limit (500) not hit
    b1 = run('bucket 1d')  # explicit 1d == auto width on this fixture
    assert dict(zip(b1.df['bucket'], b1.df['count'])) == \
        dict(zip(r.df['bucket'], r.df['count'])), 'timechart != bucket 1d'
    r = run('timechart count by ext')
    assert list(r.df.columns) == ['bucket', 'series', 'count'] and sum(r.df['count']) == 5
    r = run('search quarterly | timechart count by ext')  # scoped to the 2 quarterly pdfs
    assert sum(r.df['count']) == 2 and set(r.df['series']) == {'.pdf'}, r.df
    print("19. bucket + timechart ok")

    # 21. tail N = last N of the ordered set (file rows)
    r = run('search quarterly | sort -size | tail 1')
    assert names(r) == ['q2.pdf'] and r.total == 2, (names(r), r.total)  # smallest of 2
    r = run('where ext==pdf | sort size | tail 1')
    assert names(r) == ['q1.pdf'], names(r)  # size ASC → last = biggest
    r = run('search quarterly | tail 5')
    assert names(r) == ['q1.pdf', 'q2.pdf'] and r.total == 2  # total < n → everything
    print("20. tail ok")

    # 22. top N [field] = alias for sort -<field> | head N; composes with search/where/stats
    assert names(run('search quarterly | top 1')) == ['q1.pdf']  # biggest (sort -size)
    assert names(run('search quarterly | top 1')) == \
        names(run('search quarterly | sort -size | head 1'))  # alias ≡ explicit pair
    assert names(run('search quarterly | top 1 name')) == ['q2.pdf']  # name DESC
    r = run('search quarterly | where size>3mb | top 1')
    assert names(r) == ['q1.pdf'], names(r)  # only q1 (5 MB) survives the >3mb filter
    print("21. top alias ok")

    # 23. window stages slice a REPORT's rows too (stats output is ordered by its
    # aggregate; head/tail take its first/last N groups — never silently ignored)
    r = run('stats sum(size) as total by ext | tail 1')
    assert list(r.df['ext']) == ['.txt'], r.df  # total DESC: .log, .pdf, .png, .txt
    r = run('stats sum(size) as total by ext | head 1')
    assert list(r.df['ext']) == ['.log'], r.df
    print("22. report + window slicing ok")

    # 23. tag round-trip (F11) — CRUD, tag: filter, stats by tags, facets.
    # Also pristine-fixture-sensitive: the coverage-% assertion counts fixture rows.
    assert db.add_tag(1, 'work') and db.add_tag(4, 'work') and db.add_tag(3, 'inbox')
    assert not db.add_tag(1, 'work')      # UNIQUE(file_id, tag): re-add is a no-op
    assert not db.add_tag(999, 'ghost')   # FK: a tag can never orphan onto nothing
    assert names(run('search tag:"work"')) == ["app.log", "q1.pdf"]
    assert names(run('search tag:work')) == ["app.log", "q1.pdf"]  # bare value too
    assert names(run('where tag=="work"')) == ["app.log", "q1.pdf"]
    assert names(run('search milk | where tag=="inbox"')) == ["todo.txt"]
    assert names(run('where tag!="work" and ext==pdf')) == ["q2.pdf"]
    assert names(run('search milk tag:inbox')) == ["todo.txt"]  # tag AND text
    tl = vpl_timeline(db, parse_vpl('search milk tag:inbox'))  # UI calls this on base stages
    assert tl and sum(n for _, n in tl) == 1, tl
    r = run('stats count by tags')
    assert dict(zip(r.df['tags'], r.df['count'])) == {'work': 2, 'inbox': 1}, r.df
    r = run('search milk tag:inbox | stats count by tags')
    assert dict(zip(r.df['tags'], r.df['count'])) == {'inbox': 1}, r.df
    assert dict(vpl_field_counts(db, parse_vpl('search tag:work'), 'tags')) == {'work': 2}
    fs = run_vpl(db, parse_vpl('fieldsummary', db))
    trow = fs.df[fs.df['field'] == 'tags'].iloc[0]
    assert trow['distinct'] == 2 and trow['coverage'] == '60%', fs.df.to_dict('records')
    assert db.remove_tag(1, 'work') and not db.remove_tag(1, 'work')
    assert names(run('search tag:"work"')) == ["app.log"]
    print("19. tag round-trip ok")

    # --- quote-aware pipe splitting (F4) -------------------------------------
    # content chosen so an escaped-quote / literal-pipe regex can be verified
    db.insert_file(dict(name="quote.txt", full_path="/r/data/quote.txt",
                        size_bytes=2048, size_human="2 KB", md5="b1", sha256="B1",
                        extension=".txt", file_type="text/plain", file_category="text",
                        created_at_epoch=NOW, modified_at_epoch=NOW,
                        content='tag "a|b" end', content_preview='tag "a|b" end'))

    # `\"` and `\|` inside a quoted run stay literal: the whole extract-add
    # query survives splitting as one segment (escaped quotes neither open nor
    # close the quote run), and `| head 50` after the closed quote still splits.
    r = run(r'extract add pair "\"([a-z]+\|[a-z]+)\"" | head 50')
    assert 'applied 1' in r.summary, r.summary
    r = run('search tag | fields name, pair')
    assert names(r) == ["quote.txt"], names(r)
    assert list(r.df['pair']) == ['a|b'], r.df   # unescaped regex matched content
    print("19. escaped-quote round-trip through extract add ok")

    # An unterminated quote must raise VplError (message names the quote char)
    # instead of silently swallowing the rest of the pipeline.
    for bad, why in [
        ('search "foo | where size>1mb', 'unterminated " swallowed the pipe'),
        ("search 'foo | where size>1mb", "unterminated ' swallowed the pipe"),
    ]:
        try:
            run(bad)
            raise AssertionError(f"'{bad}' should have raised VplError ({why})")
        except VplError as e:
            assert 'unclosed' in str(e) and bad[7] in str(e), (bad, e)
    # a *closed* quoted run keeps '|' literal: single search stage + head, runs clean
    assert names(run('search "tag|end" | head 5')) == []  # no match; must only parse+run
    print("20. unterminated-quote VplError + quoted-pipe-literal ok")

    # 21. sourcetype/extract rm: config commands, not silent report fall-through (F5)
    r = run_vpl(db, parse_vpl('sourcetype add pngtype exts=png', db))
    assert 'applied 1' in r.summary, r.summary
    assert names(run_vpl(db, parse_vpl('where sourcetype==pngtype', db))) == ['photo.png']
    r = run_vpl(db, parse_vpl('sourcetype rm pngtype', db))
    assert list(r.df['action']) == ['sourcetype rm pngtype'], r.df
    assert names(run_vpl(db, parse_vpl('where sourcetype==pngtype', db))) == []
    assert names(run_vpl(db, parse_vpl('where sourcetype==image', db))) == ['photo.png']
    # duplicate-add (the table has no unique constraint): rm must clear EVERY
    # rule row with the name — pre-fix it deleted only the first row, leaving
    # the duplicate rule active so `where sourcetype==…` still found the file.
    run_vpl(db, parse_vpl('sourcetype add dupetype exts=png', db))
    run_vpl(db, parse_vpl('sourcetype add dupetype exts=png', db))
    r = run_vpl(db, parse_vpl('sourcetype rm dupetype', db))
    assert names(run_vpl(db, parse_vpl('where sourcetype==dupetype', db))) == [], \
        names(run_vpl(db, parse_vpl('where sourcetype==dupetype', db)))
    assert names(run_vpl(db, parse_vpl('where sourcetype==image', db))) == ['photo.png']
    r = run_vpl(db, parse_vpl('extract add errtag "(error) timeout"', db))
    r = run_vpl(db, parse_vpl('search error | fields name, errtag', db))
    assert list(r.df['errtag']) == ['error'], r.df  # derived column while rule lives
    r = run_vpl(db, parse_vpl('extract rm errtag', db))
    r = run_vpl(db, parse_vpl('search error | fields name', db))
    assert names(r) == ['app.log'], names(r)
    st2 = run_vpl(db, parse_vpl('sourcetype 2', db))
    assert len(st2.df) == 2, st2.df  # `sourcetype <N>` is still the report form
    print("21. sourcetype/extract rm + report form ok")

    # 22. dedupe (F9): DB-backed duplicate groups. Clone the A1 content to one
    # equal-size and one bigger copy, plus a prefix-equal pair and two hashless
    # rows, so the query path itself is exercised, not just the parser.
    def add(path, size, content, h):
        db.insert_file(dict(name=os.path.basename(path), full_path=path,
                            size_bytes=size, size_human=f"{size // 1024**2} MB",
                            hash_mode="full", hash_limit_bytes=0,
                            md5=h[0], sha256=h[1], extension=os.path.splitext(path)[1],
                            file_type="application/octet-stream", file_category="data",
                            created_at_epoch=NOW, modified_at_epoch=NOW,
                            content=content, content_preview=content[:20]))

    add("/r/backups/q1-copy.pdf", 5 * 1024**2, "quarterly report 2025 revenue", ("a1", "A1"))
    add("/r/backups/q1-back.pdf", 6 * 1024**2, "BACKUP quarterly report", ("a1", "A1"))
    add("/r/big/prefix-a.bin", 2 * 1024**2, "x" * 80, ("f1", "F1"))
    add("/r/big/prefix-b.bin", 3 * 1024**2, "x" * 80, ("f1", "F1"))
    add("/r/big/err1.bin", 1024, "", ("", "ERROR"))
    add("/r/big/err2.bin", 2048, "", ("", "ERROR"))

    r = run('dedupe')
    g = {row['hash']: (row['count'], json.loads(row['paths'])) for _, row in r.df.iterrows()}
    assert list(r.df.columns) == ['hash', 'count', 'size', 'paths', 'mode'], list(r.df.columns)
    assert g['A1'][0] == 3 and g['A1'][1] == ["/r/backups/q1-back.pdf",
                                             "/r/backups/q1-copy.pdf", "/r/reports/q1.pdf"]
    assert g['F1'][0] == 2, g          # full mode keys on the hash alone: size may differ
    assert 'ERROR' not in g and '' not in g   # unreadable/hashless rows never group
    print("22. dedupe full-hash groups ok")

    # 23. ...the same query path behind the Duplicates tab, scoped (search|dedupe),
    # alias-named, and in fast mode where size joins the key.
    r = run('search quarterly | dedupe')          # whole matched set is A1×3 + q2
    assert list(r.df['count']) == [3], r.df
    r = run('search BACKUP | dedupe')             # only ONE copy inside scope → no group
    assert r.df.empty, r.df
    r = run('duplicates fast')                    # alias; fast keys on (hash, size)
    g = {row['hash']: (row['count'], json.loads(row['paths'])) for _, row in r.df.iterrows()}
    assert g['A1'] == (2, ["/r/backups/q1-copy.pdf", "/r/reports/q1.pdf"]), g
    assert 'F1' not in g, g                       # prefix pair split by its size gap
    assert run('duplicates fast 1').total == 1     # N caps the group count
    print("23. dedupe scope / alias / fast-mode ok")

    # 20. tag: not at column 0 must keep the terms on both sides (F11 follow-up).
    # Match.end() is an absolute index. `i += m.end()` swallows the tail:
    # `milk tag:inbox quarterly` became FTS `milk terly`, and
    # `quarterly tag:"work" report` dropped `report`.
    def _fts(q):
        return [s.match for s in parse_vpl(q) if isinstance(s, SearchStage)]

    def _tag_params(q):
        return [p for s in parse_vpl(q) if isinstance(s, WhereStage) for p in s.params]

    bare = 'search milk tag:inbox quarterly'
    quoted = 'search quarterly tag:"work" report'
    assert _fts(bare) == ['milk quarterly'], _fts(bare)
    assert _tag_params(bare) == ['inbox'], _tag_params(bare)
    assert _fts(quoted) == ['quarterly report'], _fts(quoted)
    assert _tag_params(quoted) == ['work'], _tag_params(quoted)

    def add(name, content, tag):
        fid = db.insert_file(dict(
            name=name, full_path=f'/r/notes/{name}', size_bytes=128,
            size_human='128 B', md5=name, sha256=name.upper(), extension='.txt',
            file_type='text/plain', file_category='text',
            created_at_epoch=NOW, modified_at_epoch=NOW,
            content=content, content_preview=content[:40]))
        if tag:
            assert db.add_tag(fid, tag)
        return fid

    add('span.txt', 'buy milk then quarterly leftovers', 'inbox')
    add('terly.txt', 'milk terly', 'inbox')          # the eaten-tail token
    add('naked.txt', 'buy milk then quarterly leftovers', None)
    add('qonly.txt', 'quarterly revenue only', 'work')
    add('final.txt', 'quarterly report final', 'work')
    add('naked-report.txt', 'quarterly report naked', None)
    assert names(run(bare)) == ['span.txt'], names(run(bare))
    assert names(run(quoted)) == ['final.txt'], names(run(quoted))
    print("20. tag: mid-stage keeps both sides ok")

    for bad, why in [
        ('frobnicate x', 'unknown command'),
        ('where color==red', 'unknown field'),
        ('where size>banana', 'bad size'),
        ('search', 'empty search'),
        ('head 5', 'needs search/where'),
        ('index frobnicate', 'bad index subcommand'),
        ('sourcetypes abc', 'bad limit'),
        ('sourcetype frobnicate x', 'bad sourcetype subcommand'),
        ('extract drop x', 'bad extract subcommand'),
        ('sourcetype rm', 'sourcetype rm without a name'),
        ('extract rm', 'extract rm without a name'),
        ('sourcetype rm nosuch', 'unknown sourcetype name'),
        ('extract rm nosuch', 'unknown extraction name'),
        ('dedupe rapid', 'bad dedupe mode'),
        ('sort -tags', 'tags not sortable'),
        ('stats sum(tags)', 'tags not numeric'),
        ('bucket week', 'bad bucket span'),
        ('timechart sum(size) by ext', 'timechart takes count only'),
        ('stats count by ext | timechart count',
         'stats + timechart must not half-apply'),
        ('timechart count | stats count by ext',
         'two report stages in any order'),
        ('search quarterly | head 5 | tail 2', 'head and tail do not combine'),
        ('tail 5', 'tail without a source stage'),
        ('search quarterly | stats count by ext | top 1',
         'sort (via top) cannot follow a report stage'),
    ]:
        try:
            run(bad)
            raise AssertionError(f"'{bad}' should have raised ({why})")
        except VplError:
            pass
    print("23. error handling ok")

    print("ALL VPL TESTS PASSED")


def run():
    """F14 harness wrapper: ONE call-through point for this suite.

    The checks are assert-based, so calling main() here propagates any
    failed assertion to pytest exactly as it aborts the plain-script run.
    """
    main()


def test_script():
    run()


if __name__ == "__main__":
    main()
