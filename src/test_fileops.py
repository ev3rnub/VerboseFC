"""Tests for the File List tab's "Move / Delete Selected Files" engine path.

Run from src/:  python test_fileops.py

The UI section is a thin shell over two guarantees that live below the UI:
  - file_actions.move_files_out — batch-move selected files (Trash or
    backup). A file that is already gone reports "missing" instead of
    moving or failing, one bad file never aborts the batch, and a missing
    backup destination refuses to move anything.
  - db.delete_file_by_path — when the File List applies a move, the search
    index drops the file's row (and its FTS text), so ghosts stop
    haunting the Search tab and the Duplicates view.
"""

import os
import sys
import tempfile
from pathlib import Path

from db import SearchDatabase
from file_actions import move_files_out, picker_options
from indexer import FileIndexer

FAILURES = []


def check(name, condition, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else '  <- ' + detail}")
    if not condition:
        FAILURES.append(name)


def main():
    tmp = Path(tempfile.mkdtemp(prefix='vfc_fileops_'))
    scan = tmp / 'scan'
    (scan / 'docs' / 'deep').mkdir(parents=True)
    backup = tmp / 'backup'

    # --- 1. backup move mirrors the scan-root path ------------------------
    f1 = scan / 'readme.md'
    f1.write_text('notes body\n' * 40)
    res = move_files_out([str(f1)], 'backup', str(backup), str(scan))
    check('backup move mirrors the relative path and empties the source',
          res[0][1] == 'moved' and not f1.exists()
          and (backup / 'readme.md').exists(), repr(res))

    # --- 2. an already-missing file is reported, never "moved" ------------
    res = move_files_out([str(scan / 'ghost.txt')], 'trash', str(backup), str(scan))
    check('missing file reports "missing"', res[0][1] == 'missing', repr(res))

    # --- 3. one unreadable file cannot abort the batch ---------------------
    bad, good = scan / 'locked.txt', scan / 'free.txt'
    bad.write_text('locked\n')
    good.write_text('free\n')
    if os.name == 'posix' and os.geteuid() != 0:   # root would bypass chmod 000
        os.chmod(bad, 0o000)
        res = move_files_out([str(bad), str(good)], 'backup',
                             str(backup), str(scan))
        os.chmod(bad, 0o644)
        check('batch continues past an unreadable file',
              res[0][1] == 'failed' and res[1][1] == 'moved' and not good.exists(),
              repr(res))

    # --- 4. no backup destination means nothing moves ---------------------
    stay = scan / 'docs' / 'deep' / 'stay.txt'
    stay.write_text('stay\n')
    res = move_files_out([str(stay)], 'backup', None, str(scan))
    check('empty backup destination refuses to move',
          res[0][1] == 'failed' and stay.exists(), repr(res))

    # --- 5. trash action where the platform supports it --------------------
    try:
        import send2trash  # noqa: F401
        have_trash = True
    except ImportError:
        have_trash = False
    if have_trash:
        trashed = scan / 'trashme.txt'
        trashed.write_text('bye\n')
        res = move_files_out([str(trashed)], 'trash', str(backup), str(scan))
        # Either the file left (moved) or the platform refused (failed) —
        # what must never happen is a silent half-move.
        check('trash action empties the source or fails cleanly',
              (res[0][1] == 'moved' and not trashed.exists())
              or (res[0][1] == 'failed' and trashed.exists()), repr(res))

    # --- 6. a moved file leaves the search index too -----------------------
    (scan / 'notes.txt').write_text('quadrilateral report draft\n' * 10)
    (scan / 'still_here.txt').write_text('file on a volume that stayed mounted\n' * 10)
    db = SearchDatabase(str(tmp / 'idx.db'))
    idx = FileIndexer(db)
    stats = idx.index_files([scan / 'notes.txt', scan / 'still_here.txt'])
    check('fixture indexed both files', stats.get('indexed', 0) == 2, repr(stats))

    # The UI contract: a moved file's index row is purged with it; a file
    # that merely errored (or vanished) keeps its row.
    res = move_files_out([str(scan / 'notes.txt')], 'backup', str(backup), str(scan))
    removed = db.delete_file_by_path(res[0][0])
    paths_left = [m['full_path'] for m in db.get_all_files_meta()]
    check('moved file leaves the index (row purged after move)',
          removed and not any(p.endswith('notes.txt') for p in paths_left),
          repr(paths_left))
    check('index keeps a file that is still on disk',
          any(p.endswith('still_here.txt') for p in paths_left), repr(paths_left))

    # --- 7. picker_options: the cap + filter behind the file pickers -------
    # React widgets receive EVERY option in the browser and render it, so
    # the File List pickers now get a capped + filtered Python-side view of
    # the index: six-figure option lists overflowed the frontend JS stack
    # (RangeError: Maximum call stack size exceeded) and killed the section.
    whole = ['/root/f%06d.txt' % i for i in range(250_000)]

    shown, note = picker_options(whole, '')
    check('capped default + count in the note',
          len(shown) == 200 and shown == whole[:200] and note and '250000' in note,
          f'{len(shown)} opts, note={note!r}')

    small = ['/root/a.txt', '/root/b.txt']
    shown, note = picker_options(small, '')
    check('small list passes through untouched', shown == small and note is None)

    needle = whole[-1]  # a path far beyond the capped prefix
    shown, note = picker_options(whole, needle)
    check('filter matches reach past the capped prefix',
          shown == [needle] and note is None, repr(shown[:3]))

    shown, _ = picker_options(['/Root/Quarterly.PDF', '/root/other.txt'], 'quarterly')
    check('filter is case-insensitive', shown == ['/Root/Quarterly.PDF'], repr(shown))

    shown, note = picker_options(whole, 'f0')
    check('too many matches stay capped with a note',
          len(shown) == 200 and note and 'Keep typing' in note, repr(note))

    picked = whole[123_456]
    shown, _ = picker_options(whole, 'zzz-nothing-matches', keep=[picked])
    check('a pick stays selectable when the filter stops matching it',
          shown == [picked], repr(shown))

    db.close()
    print()
    if FAILURES:
        print(f'{len(FAILURES)} FILEOPS TEST(S) FAILED: {", ".join(FAILURES)}')
        return 1
    print('ALL FILEOPS TESTS PASSED')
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
