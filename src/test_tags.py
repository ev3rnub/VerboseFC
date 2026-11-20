"""DB-layer tests for file tags (F11).

Run from src/:  python test_tags.py

Guarantees under test, all below the UI:
  - SearchDatabase tag CRUD — add_tag / remove_tag / tags_for / search_by_tag:
    UNIQUE(file_id, tag) makes re-adds no-ops, tags are stored trimmed and
    case-folded, and no write can seed an orphan tag (foreign_keys is ON and
    INSERT OR IGNORE drops FK violations — the FK is a real constraint, not
    decoration).
  - Cascade honesty — a deleted file takes its tags with it, through every
    path that removes file rows: delete_file, delete_file_by_path (the purge
    path the File List's move/delete action and the watch indexer use, via
    file_actions), and clear_all.
"""

import sys
import tempfile
from pathlib import Path

from db import SearchDatabase
from file_actions import move_files_out

FAILURES = []


def check(name, condition, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else '  <- ' + detail}")
    if not condition:
        FAILURES.append(name)


def orphans(db):
    """Tag rows whose file is gone — the shape of a broken cascade."""
    cur = db._get_connection().cursor()
    cur.execute('SELECT COUNT(*) AS n FROM tags WHERE file_id NOT IN '
                '(SELECT id FROM files)')
    return cur.fetchone()['n']


def main():
    tmp = Path(tempfile.mkdtemp(prefix='vfc_tags_'))
    db = SearchDatabase(str(tmp / 'idx.db'))

    def add(name, content=None):
        p = tmp / name
        return db.insert_file(dict(
            name=name, full_path=str(p), size_bytes=10, size_human='10 B',
            md5='x', sha256='X', extension=p.suffix, file_type='text/plain',
            file_category='text', content=content, content_preview=content))

    # --- 1. add / tags_for round-trip ---------------------------------------
    id_a = add('a.txt', 'alpha notes')
    id_b = add('b.txt', 'beta notes')
    check('add_tag stores on id and accepts path',
          db.add_tag(id_a, 'work') and db.add_tag(str(tmp / 'b.txt'), 'work'))
    check('re-adding the same tag is a no-op (case/space normalized)',
          not db.add_tag(id_a, 'work') and not db.add_tag(id_a, ' WORK '))
    check('add_tag refuses to tag a nonexistent file', not db.add_tag(4242, 'ghost'))
    check('tags_for reads back by id and by path, sorted',
          db.tags_for(id_a) == ['work'] and db.tags_for(str(tmp / 'a.txt')) == ['work'])
    check('tags_for on unknown path is empty, not an error',
          db.tags_for('/nope/gone.txt') == [])

    # --- 2. remove_tag -------------------------------------------------------
    db.add_tag(id_a, 'quarterly')
    check('remove_tag strips one tag, leaves the rest',
          db.remove_tag(id_a, 'QUARTERLY') and db.tags_for(id_a) == ['work'])
    check('removing an absent tag reports False', not db.remove_tag(id_a, 'nope'))

    # --- 3. search_by_tag ----------------------------------------------------
    db.add_tag(id_b, 'Work')  # stored folded -> lookup must find it
    rows, total = db.search_by_tag('work')
    check('search_by_tag is case-folded and returns (rows, total)',
          total == 2 and {r['full_path'] for r in rows} ==
          {str(tmp / 'a.txt'), str(tmp / 'b.txt')}, repr((total, rows)))
    rows, total = db.search_by_tag('WORK', limit=1)
    check('search_by_tag honours limit and folds case on lookup',
          total == 2 and len(rows) == 1, repr((total, rows)))
    check('empty tag searches come back empty instead of matching all',
          db.search_by_tag('') == ([], 0))

    # --- 4. cascade: delete_file takes the tags with the file ----------------
    id_c = add('c.txt')
    db.add_tag(id_c, 'temp')
    check('delete_file leaves no orphan tags',
          db.delete_file(id_c) and orphans(db) == 0
          and db.tags_for(id_c) == [])

    # --- 5. cascade: the File List purge path (file_actions + by_path) -------
    # Mirrors what the File List tab does on \"Move / Delete Selected Files\":
    # move_files_out empties the file on disk, delete_file_by_path drops its
    # index row — tags must go with the row.
    f_d = tmp / 'd.txt'
    f_d.write_text('delta')
    id_d = add('d.txt', 'delta')
    db.add_tag(id_d, 'archive')
    res = move_files_out([str(f_d)], 'backup', str(tmp / 'backup'), str(tmp))
    check('fixture: file left the disk via move_files_out',
          res[0][1] == 'moved' and not f_d.exists(), repr(res))
    check('delete_file_by_path leaves no orphan tags',
          db.delete_file_by_path(str(f_d)) and orphans(db) == 0
          and db.tags_for(id_d) == [])

    # --- 6. clear_all empties tags too ---------------------------------------
    db.clear_all()
    cur = db._get_connection().cursor()
    cur.execute('SELECT COUNT(*) AS n FROM tags')
    check('clear_all empties tags with files', cur.fetchone()['n'] == 0)

    db.close()
    print()
    if FAILURES:
        print(f'{len(FAILURES)} TAG TEST(S) FAILED: {", ".join(FAILURES)}')
        return 1
    print('ALL TAG TESTS PASSED')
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
