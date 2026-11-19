"""Regression tests for the search-suggestions paths (task F1 fix).

Run from src/:  python test_ux.py

Guards the dead-path fixes in search_engine.py:
  1. The lazy manager accessor suggestions_manager() is reachable and cached
     (it used to be shadowed by the second, same-named keyword completer,
     which was renamed to get_keyword_suggestions).
  2. get_keyword_suggestions() still completes date/size/file-type words.
  3. get_search_suggestions_for_prefix() reaches the indexed-content branch
     (SearchSuggestions.get_from_indexed_content) — dead before the fix:
     the TypeError from the shadowed accessor was swallowed by `except: pass`.
  4. Popular-term suggestions are reachable, and search() now feeds
     add_popular_term with the query's keywords (upsert counts per term);
     previously nothing called add_popular_term, so the table stayed empty.
  5. A failing suggestions source is logged (with traceback) instead of
     hidden by `except: pass`, and the prefix lookup degrades gracefully.
"""

import logging
import sys
import tempfile
from pathlib import Path

import search_engine
from db import SearchDatabase
from search_engine import SearchEngine

FAILURES = []


def check(name, condition, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else '  <- ' + detail}")
    if not condition:
        FAILURES.append(name)


def seed_file(db, name, path, content=''):
    """Insert a minimal files row (and FTS row) directly, no indexer needed."""
    return db.insert_file({
        'name': name, 'full_path': path, 'size_bytes': 12, 'size_human': '12 B',
        'md5': 'x', 'sha256': 'y', 'extension': Path(path).suffix,
        'file_type': 'Text', 'file_category': 'text',
        'created_at': '0', 'modified_at': '0', 'accessed_at': '0',
        'created_at_epoch': 0, 'modified_at_epoch': 0, 'accessed_at_epoch': 0,
        'content': content, 'content_preview': content,
    })


def main():
    tmp = Path(tempfile.mkdtemp(prefix='vfc_ux_'))

    # --- 1. manager accessor: callable + cached ------------------------------
    db1 = SearchDatabase(str(tmp / 'accessor.db'))
    engine = SearchEngine(db1)
    mgr = engine.suggestions_manager()
    check('suggestions_manager() returns SearchSuggestions',
          type(mgr).__name__ == 'SearchSuggestions', type(mgr).__name__)
    check('manager accessor is cached', engine.suggestions_manager() is mgr)

    # --- 2. renamed keyword completer still works ----------------------------
    kw = engine.get_keyword_suggestions('large')
    check('get_keyword_suggestions completes size words',
          any(s['text'] == 'large' and s['type'] == 'size' for s in kw), repr(kw))

    # --- 3. indexed-content branch (was unreachable) -------------------------
    db2 = SearchDatabase(str(tmp / 'content.db'))
    engine2 = SearchEngine(db2)
    seed_file(db2, 'kettle_notes.md', str(tmp / 'kettle_notes.md'),
              'project kettle budget summary')
    sugg = engine2.get_search_suggestions_for_prefix('kettle')
    check('content suggestion from filename',
          any(s['text'] == 'kettle_notes.md' and s['type'] == 'content'
              and s['category'] == 'filename' for s in sugg), repr(sugg))
    check('content suggestion from preview',
          any(s['text'] == 'project kettle budget summary' and s['type'] == 'content'
              and s['category'] == 'preview' for s in sugg), repr(sugg))
    db2.close()

    # --- 4. popular-terms branch reachable (direct seed) ---------------------
    db3 = SearchDatabase(str(tmp / 'popular.db'))
    engine3 = SearchEngine(db3)
    engine3.suggestions_manager().add_popular_term('metasyntactic')
    sugg = engine3.get_search_suggestions_for_prefix('meta')
    check('popular-term suggestion reaches prefix lookup',
          any(s['text'] == 'metasyntactic' and s['type'] == 'popular'
              and s['category'] == 'general' for s in sugg), repr(sugg))
    db3.close()

    # --- 5. search() wires add_popular_term + history branch intact ----------
    db4 = SearchDatabase(str(tmp / 'wire.db'))
    engine4 = SearchEngine(db4)
    engine4.search('frobnicate widget', 100, 0)
    engine4.search('frobnicate widget', 100, 0)
    terms = {t['term']: t['count'] for t in engine4.suggestions_manager().get_popular_terms(10)}
    check('search() counts query keywords as popular terms (upsert)',
          terms.get('frobnicate') == 2 and terms.get('widget') == 2, repr(terms))
    sugg = engine4.get_search_suggestions_for_prefix('frob')
    by_text = {s['text']: s['type'] for s in sugg}
    check('history branch still works',
          by_text.get('frobnicate widget') == 'history', repr(sugg))
    check('popular branch reaches prefix lookup after search()',
          by_text.get('frobnicate') == 'popular', repr(sugg))
    db4.close()

    # --- 6. a failing suggestions source is logged, not swallowed ------------
    db5 = SearchDatabase(str(tmp / 'raise.db'))
    engine5 = SearchEngine(db5)

    def _boom():
        raise ValueError('simulated manager failure')

    engine5.suggestions_manager = _boom

    class ListHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(record)

    handler = ListHandler()
    module_logger = logging.getLogger(search_engine.__name__)
    module_logger.addHandler(handler)
    out = engine5.get_search_suggestions_for_prefix('zzz')
    module_logger.removeHandler(handler)

    check('prefix lookup degrades gracefully on failure', out == [], repr(out))
    msgs = [(r.getMessage(), r.exc_info) for r in handler.records]
    check('content failure logged with traceback',
          any('indexed-content' in m and exc is not None for m, exc in msgs), repr(msgs))
    check('popular-term failure logged with traceback',
          any('popular-term' in m and exc is not None for m, exc in msgs), repr(msgs))
    db5.close()
    db1.close()

    print()
    if FAILURES:
        print(f'{len(FAILURES)} UX TEST(S) FAILED: {", ".join(FAILURES)}')
        return 1
    print('ALL UX TESTS PASSED')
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
