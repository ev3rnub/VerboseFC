"""SEC-03/06 bounded fixtures; runnable as a script and through pytest."""

import os
from pathlib import Path
import re
import tempfile
import time
from unittest.mock import patch
import zipfile

import content_extractor as ce
import ingestion
import parser_isolation as isolation


def _raises(call, message):
    started = time.monotonic()
    try:
        call()
    except (ingestion.IngestionError, isolation.IsolationError) as exc:
        assert message in str(exc), str(exc)
    else:
        raise AssertionError(f'expected {message}')
    assert time.monotonic() - started < 3.0, 'hard deadline did not bound execution'


def _spreadsheet_checks(root, extractor):
    try:
        import openpyxl
    except ImportError:
        print('SKIP spreadsheet parser fixtures: openpyxl unavailable')
        return
    workbook = openpyxl.Workbook()
    workbook.active['A1'] = 'first'
    workbook.active['B2'] = 'last'
    ordinary = root / 'ordinary.xlsx'
    workbook.save(ordinary)
    workbook.close()
    text, _ = extractor.extract_content(ordinary)
    assert text and 'first' in text and 'last' in text

    # Tiny compressed sparse sheets previously generated 1.6M padded chars,
    # and a spoofed one-column dimension could iterate over a million rows.
    for name, dimension in [('sparse', 'A1:XFD100'), ('rows', 'A1:A1000001')]:
        hostile = root / f'{name}.xlsx'
        with zipfile.ZipFile(ordinary) as source, zipfile.ZipFile(
                hostile, 'w', compression=zipfile.ZIP_DEFLATED) as target:
            for item in source.infolist():
                data = source.read(item)
                if item.filename == 'xl/worksheets/sheet1.xml':
                    data = re.sub(rb'<dimension ref="[^"]+"',
                                  f'<dimension ref="{dimension}"'.encode(), data)
                target.writestr(item.filename, data)
        assert hostile.stat().st_size < 20_000
        assert extractor.extract_content(hostile) == (None, None)

    # Large output without large compressed/decompressed input.
    workbook = openpyxl.Workbook()
    for i in range(25):
        workbook.active.cell(i + 1, 1, 'x' * 30_000)
    many = root / 'output.xlsx'
    workbook.save(many)
    workbook.close()
    text, preview = extractor.extract_content(many)
    assert text and len(text) == ce.MAX_CONTENT_CHARS
    assert len(preview) <= 503

    class TooWide:
        max_column = 16_384
        max_row = 100

    class TrackedWorkbook:
        closed = False

        def __iter__(self):
            return iter([TooWide()])

        def close(self):
            self.closed = True

    tracked = TrackedWorkbook()
    with patch.object(openpyxl, 'load_workbook', return_value=tracked):
        assert extractor._extract_content(ordinary) == (None, None)
    assert tracked.closed, 'budget failures must close workbooks'


def _document_checks(root):
    extractor = ce.ContentExtractor()
    plain = root / 'large.txt'
    plain.write_text('x' * (ce.MAX_CONTENT_CHARS + 100))
    assert len(extractor.extract_content(plain)[0]) == ce.MAX_CONTENT_CHARS
    message = root / 'large.eml'
    message.write_text('Content-Type: text/plain\n\n' + 'x' * (ce.MAX_CONTENT_CHARS + 100))
    assert len(extractor.extract_content(message)[0]) == ce.MAX_CONTENT_CHARS
    assert len(extractor._join_bounded(['x' * ce.MAX_CONTENT_CHARS, 'ignored'])) == ce.MAX_CONTENT_CHARS

    bomb = root / 'expanded.xlsx'
    with zipfile.ZipFile(bomb, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('xl/sharedStrings.xml', b'x' * (ce.MAX_DOCUMENT_MEMBER_BYTES + 1))
    assert bomb.stat().st_size < 20_000
    assert extractor.extract_content(bomb) == (None, None)
    try:
        extractor._check_document_zip(bomb)
        raise AssertionError('expanded member accepted')
    except ValueError as exc:
        assert 'expansion budget' in str(exc)
    small_zip = root / 'aggregate.xlsx'
    with zipfile.ZipFile(small_zip, 'w') as archive:
        archive.writestr('one.xml', b'x' * 80)
        archive.writestr('two.xml', b'y' * 80)
    with patch.object(ce, 'MAX_DOCUMENT_ZIP_BYTES', 100):
        try:
            extractor._check_document_zip(small_zip)
            raise AssertionError('aggregate expansion accepted')
        except ValueError as exc:
            assert 'expansion budget' in str(exc)
    with patch.object(ce, 'MAX_DOCUMENT_ZIP_MEMBERS', 1):
        try:
            extractor._check_document_zip(small_zip)
            raise AssertionError('excess document members accepted')
        except ValueError as exc:
            assert 'member budget' in str(exc)

    _spreadsheet_checks(root, extractor)
    before = set(Path(tempfile.gettempdir()).glob('verbosefc-parser-*'))
    with patch.object(isolation, 'DOCUMENT_TIMEOUT_SECONDS', 0.001):
        started = time.monotonic()
        assert extractor.extract_content(plain) == (None, None)
        assert time.monotonic() - started < 2
    assert set(Path(tempfile.gettempdir()).glob('verbosefc-parser-*')) == before

    if os.name == 'posix':
        fifo = root / 'input.txt'
        os.mkfifo(fifo)
        started = time.monotonic()
        assert extractor.extract_content(fifo) == (None, None)
        assert time.monotonic() - started < 2
        link = root / 'link.txt'
        link.symlink_to(plain)
        assert extractor.extract_content(link) == (None, None)
    print('document output, sparse dimensions, expansion, deadline and cleanup checks passed')


def _regex_checks():
    from test_vpl import make_db
    from ingestion_page import _test_regex
    import ingestion_page
    hostile = 'a' * 35 + '!'
    launched = []
    real_popen = isolation.subprocess.Popen

    def track(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        launched.append(child)
        return child

    with patch.object(isolation.subprocess, 'Popen', side_effect=track):
        _raises(lambda: ingestion.bounded_regex('(a+)+$', hostile), 'deadline exceeded')
    assert launched and all(child.poll() is not None for child in launched)
    _raises(lambda: ingestion.bounded_regex('(x)', 'x' * (
        isolation.MAX_REGEX_INPUT_CHARS + 1)), 'input limit')
    _raises(lambda: ingestion.bounded_regex('x' * (
        isolation.MAX_REGEX_PATTERN_CHARS + 1)), 'pattern limit')
    assert ingestion.bounded_regex(r'user=(\w+)', 'user=alice')['match']['value'] == 'alice'
    with patch.object(isolation, '_resident_bytes', return_value=isolation.WORKER_MEMORY_BYTES + 1):
        _raises(lambda: ingestion.bounded_regex('(a+)+$', hostile), 'memory limit')

    db = make_db()
    try:
        store = ingestion.IngestionStore(db)
        conn = db._get_connection()
        conn.execute('UPDATE content SET full_content = ?', (hostile,))
        conn.execute("INSERT INTO ingest_fields(name, regex, created_at) VALUES "
                     "('bad', '(a+)+$', '2026-12-02')")
        conn.commit()
        _raises(store.reindex_all, 'deadline exceeded')
        conn.rollback()
        conn.execute('DELETE FROM ingest_fields')
        conn.execute("INSERT INTO ingest_sourcetypes(name, content_regex, created_at) "
                     "VALUES ('badtype', '(a+)+$', '2026-12-02')")
        conn.execute('UPDATE files SET file_type = ?', (hostile,))
        conn.commit()
        _raises(store.reindex_all, 'deadline exceeded')
        conn.rollback()
        conn.execute('DELETE FROM ingest_sourcetypes')
        conn.commit()

        class FakeStreamlit:
            session_state = {'ingest_test_hits': [{'stale': 'result'}]}

            def rerun(self):
                pass

        fake = FakeStreamlit()
        with patch.object(ingestion_page, 'st', fake):
            _test_regex(db, '(a+)+$')
        assert 'deadline exceeded' in fake.session_state['ingest_msg']
        assert 'ingest_test_hits' not in fake.session_state
        conn.execute('UPDATE content SET full_content = ?', ('x' * (
            isolation.MAX_REGEX_INPUT_CHARS + 1),))
        conn.commit()
        _raises(lambda: ingestion.test_regex_matches(db, '(x)'), 'input limit')
    finally:
        db.close()
    print('persisted field/sourcetype and tester regex hard-deadline checks passed')


def run():
    with tempfile.TemporaryDirectory(prefix='verbosefc-parser-tests-') as temporary:
        _document_checks(Path(temporary))
        _regex_checks()
    print('ALL PARSER SAFETY TESTS PASSED')


def test_script():
    run()


if __name__ == '__main__':
    run()
