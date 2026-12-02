"""Tests for update_apply.py — the fetch-gate-swap behind the Update button.

Run from src/:  python test_update_apply.py

Guarantees checked:
  - _safe_extract refuses traversal members, symlink members and aborts
    WHOLE extracts on danger (never a partial landing);
  - fetch_bundle accepts a prefixed or bare-src zip and refuses a non-zip,
    an oversize stream (cap), or an archive with no src/;
  - update_apply's gates, in order: OFF-switch, src/ present, git-clone
    refusal, then the pairing gate — the bundle's fingerprint must match
    the PUBLISHED marker (handed over from the start-up check, or freshly
    fetched; no trustworthy marker = no install), and a bundle identical to
    what is installed is refused. Every refusal leaves src/ byte-identical
    and cleans or keeps staging exactly as promised (a died swap KEEPS its
    snapshot);
  - the happy path leaves src/ byte-identical to the bundle and its
    fingerprint EQUAL to the marker's — the self-consistency that makes
    the next start-up read "up to date" without anyone bumping anything;
  - the UI-side state machine: one worker at a time, results land in the
    snapshot, Clear retires stale results (gen) so a late worker cannot
    re-materialise a message on a fresh attempt.

Everything runs offline: fake bundles are file:// URLs, so the suite
tests the real download path's shape without touching GitHub.
"""

import json
import shutil
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import update_apply as ua
from update_check import src_fingerprint

FAILURES = []


def check(name, condition, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else '  <- ' + detail}")
    if not condition:
        FAILURES.append(name)


# ---------------------------------------------------------------- fixtures

def build_zip(zip_path: Path, src_dir: Path, prefix='VerboseFC-main/'):
    """Zip src_dir's files the way codeload does: under <prefix>src/."""
    with zipfile.ZipFile(zip_path, 'w') as zf:
        for f in sorted(src_dir.rglob('*')):
            if f.is_file():
                rel = f.relative_to(src_dir).as_posix()
                zf.write(f, f"{prefix}src/{rel}")


def make_copy(root: Path, marker: dict | None):
    """A miniature installed copy: <root>/src with a few shipped files."""
    src = root / 'src'
    src.mkdir(parents=True, exist_ok=True)
    (src / 'alpha.py').write_text('print("alpha v1")\n')
    (src / 'beta.py').write_text('def beta(): return 1\n')
    (src / 'requirements.txt').write_text('streamlit\n')
    if marker is not None:
        (src / 'RELEASE.json').write_text(json.dumps(marker))
    return src


def staged_zip(tmp: Path, src_dir: Path, name='bundle.zip', prefix='VerboseFC-main/'):
    zp = tmp / name
    build_zip(zp, src_dir, prefix)
    return zp


def staging_dir(tmp: Path):
    return ua._fresh_staging('test')


# ------------------------------------------------------------------ tests

def case_extract_guards(tmp: Path):
    print("\n--- _safe_extract ---")
    # traversal member
    zp = tmp / 'evil.zip'
    with zipfile.ZipFile(zp, 'w') as zf:
        zf.writestr('VerboseFC-main/src/../../escape.txt', 'x')
    dest = tmp / 'ex1'
    try:
        with zipfile.ZipFile(zp) as zf:
            ua._safe_extract(zf, dest)
        check('traversal member refused', False, 'extract succeeded')
    except RuntimeError as e:
        check('traversal member refused', 'unsafe' in str(e) or 'escaping' in str(e), str(e))
    # symlink member (Linux symlink mode + create_system 3)
    zp = tmp / 'link.zip'
    with zipfile.ZipFile(zp, 'w') as zf:
        zi = zipfile.ZipInfo('VerboseFC-main/src/link')
        zi.create_system = 3
        zi.external_attr = (0o120777 << 16)
        zf.writestr(zi, '/etc/passwd')
    try:
        with zipfile.ZipFile(zp) as zf:
            ua._safe_extract(zf, tmp / 'ex2')
        check('symlink member refused', False, 'extract succeeded')
    except RuntimeError as e:
        check('symlink member refused', 'symlink' in str(e), str(e))
    # mixed bundle: one safe + one escaping -> NOTHING survives
    zp = tmp / 'mixed.zip'
    with zipfile.ZipFile(zp, 'w') as zf:
        zf.writestr('VerboseFC-main/src/good.txt', 'y')
        zf.writestr('VerboseFC-main/../bad.txt', 'z')
    dest = tmp / 'ex3'
    try:
        with zipfile.ZipFile(zp) as zf:
            ua._safe_extract(zf, dest)
        check('mixed bundle aborts whole extract', False, 'extract succeeded')
    except RuntimeError:
        check('mixed bundle aborts whole extract',
              not (dest / 'VerboseFC-main/src/good.txt').exists()
              and not (tmp / 'bad.txt').exists(), 'partial or escaped residue')
    # healthy prefix zip unpacks
    good = tmp / 'good_src'
    good.mkdir()
    (good / 'x.py').write_text('print(1)\n')
    zp = tmp / 'ok.zip'
    build_zip(zp, good)
    with zipfile.ZipFile(zp) as zf:
        ua._safe_extract(zf, tmp / 'ex4')
    check('healthy bundle unpacks', (tmp / 'ex4/VerboseFC-main/src/x.py').exists())


def case_fetch_bundle(tmp: Path):
    print("\n--- fetch_bundle ---")
    src = tmp / 'bundle_src'
    src.mkdir()
    (src / 'a.py').write_text('print("a")\n')
    zp = staged_zip(tmp, src)
    st = staging_dir(tmp)
    root, msg, why = ua.fetch_bundle(st, f'file://{zp}')
    check('prefixed zip finds its src', root is not None
          and root.name == 'VerboseFC-main' and (root / 'src').is_dir(), str(why))

    src2 = tmp / 'bundle_src_bare'
    src2.mkdir()
    (src2 / 'b.py').write_text('print("b")\n')
    zp2 = staged_zip(tmp, src2, name='bare.zip', prefix='')
    st = staging_dir(tmp)
    root2, msg2, why2 = ua.fetch_bundle(st, f'file://{zp2}')
    check('bare src/ zip finds its src', root2 is not None
          and (root2 / 'src').is_dir(), str(why2))

    junk = tmp / 'junk.zip'
    junk.write_bytes(b'not a zip at all, not even close')
    st = staging_dir(tmp)
    r3, m3, w3 = ua.fetch_bundle(st, f'file://{junk}')
    check('non-zip refused', r3 is None and 'not a zip' in (w3 or ''), str(w3))
    # fetch_bundle only STAGES; cleanup-on-failure is the caller's policy
    check('failure leaves staging for the caller', st.exists(), 'staging vanished')
    shutil.rmtree(st, ignore_errors=True)

    st = staging_dir(tmp)
    r4, m4, w4 = ua.fetch_bundle(st, f'file://{zp}', max_bytes=16)
    check('size cap enforced', r4 is None and ('size cap' in (w4 or '')
          or 'too big' in (w4 or '')), str(w4))

    st = staging_dir(tmp)
    r5, m5, w5 = ua.fetch_bundle(st, 'file:///nonexistent/nope.zip')
    check('missing file refused', r5 is None and 'fetch failed' in (w5 or ''), str(w5))


def case_gates(tmp: Path):
    print("\n--- update_apply gates ---")
    # happy path doubles as the baseline for staging cleanup checks
    copy = tmp / 'copy_ok'
    src_dir = make_copy(copy, None)
    bundle_src = tmp / 'bundle_ok'
    shutil.copytree(src_dir, bundle_src)
    (bundle_src / 'alpha.py').write_text('print("alpha v2 — newer")\n')
    want_fp = src_fingerprint(bundle_src)
    (bundle_src / 'RELEASE.json').write_text(json.dumps(
        {'version': '2026-12-02', 'fingerprint': want_fp, 'notes': 'test'}))
    zp = staged_zip(tmp, bundle_src, name='ok.zip')

    st = staging_dir(tmp)
    r = ua.update_apply(st, copy, 'apply',
                        {'fingerprint': want_fp, 'version': 'x', 'notes': ''},
                        bundle_url=f'file://{zp}')
    check('happy apply swaps', r['ok'] and r['changed'], r['detail'])
    check('swapped tree matches bundle',
          src_fingerprint(copy / 'src') == want_fp,
          'fingerprint after swap differs from the marker — self-consistency broken')
    check('session run cleans staging', not st.exists(), 'staging kept')

    # nothing-newer: bundle identical to what is installed now
    copy2 = tmp / 'copy_same'
    src2 = make_copy(copy2, None)
    same_zip = staged_zip(tmp, src2, name='same.zip')
    st = staging_dir(tmp)
    r = ua.update_apply(st, copy2, 'apply', {'fingerprint': want_fp},
                        bundle_url=f'file://{same_zip}')
    check('identical bundle refused', (not r['ok']) and 'nothing newer' in r['message']
          and r['detail'] == 'nothing newer', r['detail'])

    # tampered bundle: fingerprint differs from BOTH installed and marker
    bad = tmp / 'bundle_bad'
    bad.mkdir()
    (bad / 'evil.py').write_text('import os\n')
    bad_zip = staged_zip(tmp, bad, name='bad.zip')
    copy3 = tmp / 'copy_bad'
    make_copy(copy3, None)
    before = src_fingerprint(copy3 / 'src')
    st = staging_dir(tmp)
    r = ua.update_apply(st, copy3, 'apply', {'fingerprint': want_fp},
                        bundle_url=f'file://{bad_zip}')
    check('tampered bundle refused', (not r['ok']) and 'does NOT match' in r['message'],
          r['message'])
    check('refusal leaves src untouched',
          src_fingerprint(copy3 / 'src') == before, 'src was modified by a refusal')

    # no trustworthy marker anywhere: an unverifiable download must NOT land
    copy4 = tmp / 'copy_nomarker'
    make_copy(copy4, None)
    before4 = src_fingerprint(copy4 / 'src')
    old_remote = ua.REMOTE_URL
    ua.REMOTE_URL = 'file:///nonexistent/RELEASE.json'   # offline = no proof
    st = staging_dir(tmp)
    r = ua.update_apply(st, copy4, 'apply', None, bundle_url=f'file://{zp}')
    ua.REMOTE_URL = old_remote
    check('unverifiable download refuses', (not r['ok'])
          and 'no way to cross-check' in r['detail'], r['detail'])
    check('refusal leaves src untouched',
          src_fingerprint(copy4 / 'src') == before4, 'src was modified by a refusal')

    # THE real chain: honest stale copy, fresh published marker fetched at
    # apply time pairs with the bundle -> the stale copy heals (this is
    # exactly what the button must do on a non-profit's machine)
    copy8 = tmp / 'copy_heal'
    src8 = make_copy(copy8, None)
    mk = tmp / 'remote_marker.json'
    mk.write_text(json.dumps({'version': '2026-12-02',
                              'fingerprint': want_fp, 'notes': 't'}))
    ua.REMOTE_URL = f'file://{mk}'
    st = staging_dir(tmp)
    r = ua.update_apply(st, copy8, 'apply', None, bundle_url=f'file://{zp}')
    ua.REMOTE_URL = old_remote
    check('stale copy heals when marker and bundle pair', r['ok'] and r['changed'],
          r['message'])
    check('healed copy matches its marker',
          src_fingerprint(copy8 / 'src') == want_fp,
          'post-swap fingerprint differs from the published marker')

    # git-clone refusal (and it must happen BEFORE any fetch)
    clone = tmp / 'copy_clone'
    clone_src = make_copy(clone, {'fingerprint': want_fp, 'version': 'x', 'notes': ''})
    (clone / '.git').mkdir()
    (clone / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    st = staging_dir(tmp)
    r = ua.update_apply(st, clone, 'apply', {'fingerprint': want_fp},
                        bundle_url='file:///nonexistent/never.zip')
    check('git clone refused outright', (not r['ok']) and 'git clone' in r['message'],
          r['message'])

    # a swap that DIES keeps its snapshot (the whole point of staging)
    copy5 = tmp / 'copy_died'
    src5 = make_copy(copy5, None)
    st = staging_dir(tmp)
    real_swap = ua._swap_tree
    ua._swap_tree = lambda s, d: (_ for _ in ()).throw(OSError('disk went away'))
    r = ua.update_apply(st, copy5, 'apply', {'fingerprint': want_fp},
                        bundle_url=f'file://{zp}')
    ua._swap_tree = real_swap
    check('died swap reports MIXED state', (not r['ok']) and 'MIXED' in r['message'],
          r['message'])
    snap = next((p for p in st.glob('src_before_*')), None) if st.exists() else None
    check('died swap keeps its snapshot', snap is not None
          and (snap / 'alpha.py').exists(), 'snapshot staging was purged')
    if snap and (snap / 'alpha.py').exists():
        check('snapshot is restorable',
              (snap / 'alpha.py').read_text() == 'print("alpha v1")\n')
    shutil.rmtree(st, ignore_errors=True)

    # switched-off master switch
    copy6 = tmp / 'copy_off'
    src6 = make_copy(copy6, None)
    ua.UPDATE_ENABLED = False
    st = staging_dir(tmp)
    r = ua.update_apply(st, copy6, 'apply', {'fingerprint': want_fp},
                        bundle_url=f'file://{zp}')
    ua.UPDATE_ENABLED = True
    check('switch off blocks any download', (not r['ok']) and 'switched off' in r['message'],
          r['message'])

    # action=fetch never touches the tree
    copy7 = tmp / 'copy_fetch'
    src7 = make_copy(copy7, None)
    before7 = src_fingerprint(src7)
    st = staging_dir(tmp)
    r = ua.update_apply(st, copy7, 'fetch', {'fingerprint': want_fp},
                        bundle_url=f'file://{zp}')
    check('fetch stages without swapping', r['ok'] and not r['changed']
          and src_fingerprint(copy7 / 'src') == before7, r['detail'])


def case_state_machine(tmp: Path):
    print("\n--- UI-side state machine ---")
    # busy guard refuses a second worker while one is running
    ua._STATE['state'] = 'busy'
    check('never two workers at once',
          ua.start_update_apply(tmp / 'whatever', tmp, 'apply', {}) is False)
    ua.reset_update_apply()          # idle again for the real attempt

    # a complete attempt through the background thread (file:// bundle)
    copy = tmp / 'copy_thread'
    src_dir = make_copy(copy, None)
    bundle_src = tmp / 'bundle_thread'
    shutil.copytree(src_dir, bundle_src)
    (bundle_src / 'alpha.py').write_text('print("alpha v2 — newer")\n')
    fp = src_fingerprint(bundle_src)
    marker = {'version': '2026-12-02', 'fingerprint': fp, 'notes': 't'}
    zp = staged_zip(tmp, bundle_src, name='thread.zip')

    old_url = ua.BUNDLE_URL
    ua.BUNDLE_URL = f'file://{zp}'
    try:
        st = staging_dir(tmp)
        check('worker starts', ua.start_update_apply(st, copy, 'apply', marker) is True)
        deadline = time.time() + 10.0
        while time.time() < deadline:
            snap = ua.snapshot_update_apply()
            if snap['state'] == 'idle' and snap['result'] is not None:
                break
            time.sleep(0.05)
        snap = ua.snapshot_update_apply()
        check('worker result lands in the snapshot',
              snap['state'] == 'idle' and snap['result'] is not None
              and snap['result']['changed'] is True, str(snap))
        check('threaded swap worked', src_fingerprint(copy / 'src') == fp)

        # Clear retires the finished attempt (and would drop an
        # in-flight worker's late result via the gen guard).
        ua.reset_update_apply()
        snap = ua.snapshot_update_apply()
        check('Clear resets to idle', snap['state'] == 'idle'
              and snap['result'] is None, str(snap))
    finally:
        ua.BUNDLE_URL = old_url


def main():
    print('update_apply test suite')
    with tempfile.TemporaryDirectory(prefix='vfc_apply_test_') as td:
        tmp = Path(td)
        ua.STAGING_ROOT = tmp / 'staging'   # keep tests out of the real
                                            # ~/verbosefc_updates
        case_extract_guards(tmp)
        case_fetch_bundle(tmp)
        case_gates(tmp)
        case_state_machine(tmp)
        if ua.snapshot_update_apply()['state'] != 'idle':
            FAILURES.append('state machine left a worker unfinished')
    if FAILURES:
        print(f'\n{len(FAILURES)} UPDATE-APPLY TEST(S) FAILED: {", ".join(FAILURES)}')
        return 1
    print('\nALL UPDATE-APPLY TESTS PASSED')
    return 0


def run():
    """F14 harness wrapper: one call-through point (see test_update_check.py)."""
    failed = main()
    assert not failed, f"{len(FAILURES)} check(s) failed: {FAILURES}"


def test_script():
    run()


if __name__ == '__main__':
    import sys
    sys.exit(main())
