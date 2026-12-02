"""Tests for update_check.py — the "is this copy current?" checker.

Run from src/:  python test_update_check.py

Guarantees checked:
  - the fingerprint reacts to any shipped-file change and ignores test/
    helper files, so "differs from the repo" is true by construction;
  - marker fetch works from a path, a local URL and unreachable hosts
    (timeouts return quickly and read as unreachable, never as differs);
  - check_update statuses: same / differs / unreachable / no_marker;
  - start_update_check fires ONCE per process and lands in "done" on the
    daemon thread (lock-guarded snapshot stays consistent);
  - the shipped src/RELEASE.json is FRESH for the current src/ — a suite
    failing here means "you changed shipped code but forgot to bump the
    marker" (run: python update_check.py --bump).
"""

import json
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import update_check as uc

FAILURES = []


def check(name, condition, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else '  <- ' + detail}")
    if not condition:
        FAILURES.append(name)


# ---------------------------------------------------------------- fixtures

def make_tree(d: Path, poison: str = 'print("a")\n'):
    """A miniature src/ payload: two shipped files + one test file."""
    d.mkdir(parents=True, exist_ok=True)
    (d / 'alpha.py').write_text('print("a")\n')
    (d / 'beta.py').write_text('print("b")\n')
    (d / 'test_alpha.py').write_text('def test_a(): pass\n')
    (d / 'requirements.txt').write_text('pandas>=2.0.0\n')
    return d


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/good'):
            body = json.dumps({"version": "9", "fingerprint": "f" * 16,
                              "notes": "server answer"}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, format=None, *args):  # silence
        pass


# ------------------------------------------------------------------ suite

def main():
    tmp = Path(tempfile.mkdtemp(prefix='vfc_update_'))

    # --- 1. fingerprint reacts to the SHIPPED payload only ---------------
    tree = make_tree(tmp / 'srcA')
    fp1 = uc.src_fingerprint(tree)
    check('fingerprint is stable', uc.src_fingerprint(tree) == fp1)

    (tree / 'alpha.py').write_text('print("changed")\n')
    check('edit to a shipped .py changes the fingerprint',
          uc.src_fingerprint(tree) != fp1, 'silent code edit would hide an update')

    (tree / 'alpha.py').write_text('print("a")\n')
    (tree / 'test_alpha.py').write_text('# touched tests only\n')
    check('test-file churn does NOT change the fingerprint',
          uc.src_fingerprint(tree) == fp1, 'tests must not mark an update')

    (tree / 'test_alpha.py').write_text('def test_a(): pass\n')
    (tree / 'requirements.txt').write_text('pandas>=3.0.0\n')
    check('requirements.txt belongs to the fingerprint',
          uc.src_fingerprint(tree) != fp1)

    # --- 2. marker load / fetch -------------------------------------------
    good = tmp / 'marker.json'
    good.write_text(json.dumps({"version": "1", "fingerprint": "a" * 16,
                               "notes": "n"}))
    check('load_local_marker reads a valid file',
          uc.load_local_marker(good) is not None)
    (tmp / 'corrupt.json').write_text('{not json')
    check('corrupt marker reads as None', uc.load_local_marker(tmp / 'corrupt.json') is None)
    check('missing marker reads as None',
          uc.load_local_marker(tmp / 'none.json') is None)

    check('fetch_remote from a path returns the marker',
          uc.fetch_remote(good) is not None)
    check('fetch_remote from a list (junk source) yields None',
          uc.fetch_remote(['not', 'a', 'source']) is None)
    check('fetch_remote from a missing path yields None',
          uc.fetch_remote(tmp / 'gone.json') is None)

    srv = HTTPServer(('127.0.0.1', 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        got = uc.fetch_remote(f'http://127.0.0.1:{port}/good/RELEASE.json')
        check('fetch_remote works over http', got and got['fingerprint'] == 'f' * 16, repr(got))
        check('fetch_remote reads 404 as unreachable',
              uc.fetch_remote(f'http://127.0.0.1:{port}/gone/RELEASE.json') is None)
        t0 = time.time()
        slow = uc.fetch_remote('http://10.255.255.1/x.json', timeout_s=0.2)
        el = time.time() - t0
        check('fetch_remote from a black-hole host yields None quickly',
              slow is None and el < 1.5, f'timeout {el:.2f}s')
    finally:
        srv.shutdown()
        srv.server_close()

    # --- 3. check_update statuses -------------------------------------------
    cur = make_tree(tmp / 'srcCur')
    mine = tmp / 'mine.json'          # marker describing THIS machine
    pub_same = tmp / 'pub_same.json'  # published marker, same fingerprint
    pub_diff = tmp / 'pub_diff.json'  # published marker, NEWER code (real edit)
    ver_m = tmp / 'versiononly.json'
    new_tree = make_tree(tmp / 'srcNew')
    (new_tree / 'alpha.py').write_text('print("a changed elsewhere")\n')
    mine.write_text(json.dumps({"version": "1",
                               "fingerprint": uc.src_fingerprint(cur)}))
    pub_same.write_text(json.dumps({"version": "2",
                                   "fingerprint": uc.src_fingerprint(cur)}))
    pub_diff.write_text(json.dumps({"version": "3",
                                   "fingerprint": uc.src_fingerprint(new_tree),
                                   "notes": "picker freeze fixed"}))
    ver_m.write_text(json.dumps({"version": "2026-12-31"}))

    r = uc.check_update(mine, pub_same)
    check('identical fingerprints -> same', r['status'] == 'same', repr(r))
    r = uc.check_update(mine, pub_diff)
    check('differing fingerprint -> differs with plain message',
          r['status'] == 'differs' and 'not the latest release' in r['message']
          and 'picker freeze fixed' in r['message'], repr(r))
    r = uc.check_update(ver_m, ver_m)
    check('marker without fingerprint falls back to the version string',
          r['status'] == 'same', repr(r))
    r = uc.check_update(tmp / 'gone.json', ver_m)
    check('missing local marker -> no_marker, quiet', r['status'] == 'no_marker')
    r = uc.check_update(mine, tmp / 'gone.json')
    check('unreachable remote -> unreachable, no update hint',
          r['status'] == 'unreachable' and 're-runs next start' in r['message'],
          repr(r))

    # --- 4. thread state machine --------------------------------------------
    uc._reset_for_tests()
    started = [uc.start_update_check(mine, pub_same),
               uc.start_update_check(mine, pub_same)]
    check('start_update_check fires once per process', started == [True, False],
          repr(started))
    check('snapshot while pending is consistent',
          uc.snapshot_update_check()['state'] in ('pending', 'done'))
    deadline = time.time() + 5
    while time.time() < deadline and uc.snapshot_update_check()['state'] != 'done':
        time.sleep(0.05)
    snap = uc.snapshot_update_check()
    check('daemon thread lands in done with a result',
          snap['state'] == 'done' and snap['result']['status'] == 'same', repr(snap))

    # --- 5. the SHIPPED marker must describe the SHIPPED code ---------------
    shipped = uc.load_local_marker(uc.MARKER_PATH)
    if shipped is None:
        check('shipped RELEASE.json exists', False,
              'missing src/RELEASE.json — run: python update_check.py --bump')
    else:
        fresh = (shipped.get('fingerprint')
                 == uc.src_fingerprint(uc.MARKER_PATH.parent))
        check('shipped RELEASE.json is fresh for this src/', fresh,
              'marker stale — bump it: python update_check.py --bump')

    print()
    if FAILURES:
        print(f'{len(FAILURES)} UPDATE-CHECK TEST(S) FAILED: {", ".join(FAILURES)}')
        return 1
    print('ALL UPDATE-CHECK TESTS PASSED')
    return 0


def run():
    """F14 harness wrapper: one call-through point (see test_fileops.py)."""
    failed = main()
    assert not failed, f"{len(FAILURES)} check(s) failed: {FAILURES}"


def test_script():
    run()


if __name__ == '__main__':
    import sys
    sys.exit(main())
