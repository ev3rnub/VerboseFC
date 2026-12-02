"""DB-backed duplicate detection — one query path for every duplicate view.

Duplicate grouping used to be a by-product of a single scan: the Duplicates
tab re-grouped the in-session results frame on every rerun, so the answer
reset at restart, and nothing could ever ask whether a known group had gained
or lost a copy. Everything needed to answer that already lives in the index
database — every indexed row carries its size and its md5/sha256 digest — so
grouping moved into SQL (F9).

Semantics mirrored from the old DataFrame grouping (verboseFC.py):
  * rows with an empty or "ERROR" hash never group: '' means hashing was off
    for the scan, and 'ERROR' is the literal every unreadable file shares
    (reading its bytes failed) — grouping on those fabricated hundreds of
    "duplicate" groups of files with nothing in common;
  * the group key is the hash column alone in full-hash mode, and
    (hash, size_bytes) in fast-hash mode, where the digest only covers the
    first 1 MB + file size, so size must join the key to keep prefix-equal
    files of different sizes apart;
  * a key is a group only when more than one file shares it (HAVING > 1);
  * sha256 is preferred; md5 is consulted only when no row has a usable
    sha256 (a sha256-less scan) — same pick order the UI used to make.

`scope` is a VPL-engine FROM/WHERE fragment (plus its bound params, the exact
shape vpl_parser._build_base returns), so `search … | dedupe` groups exactly
the pipeline's matched file set, while the Duplicates tab — which passes no
scope — queries the whole index through the same function.

check_group_copies() is the cross-copy checker the F10 watchlist will
consume: give it a stored group (hash + member paths, as returned here) and
it reports which copies are still present, which went missing, and which new
indexed path now shares the content.

Pure engine module: no Streamlit import, no pandas — safe to reuse from
scheduled_runner.py and the VPL engine.
"""

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# Values in the hash columns that mean "no content digest" (see module
# docstring). 'ERROR' is written by FileIndexer for every unreadable file.
_BAD_HASHES = ("", "ERROR")

# A scope is (FROM...WHERE fragment, bound params). Without one, the whole
# `files` table is the grouped set — what the Duplicates tab queries.
_FULL_SCOPE = ("FROM files f WHERE 1=1", ())

# Bound for the member-fetch IN lists (kept well under SQLite's
# SQLITE_MAX_VARIABLE_NUMBER on every build we support).
_IN_CHUNK = 400


def _bad_sql() -> str:
    return ", ".join(f"'{h}'" for h in _BAD_HASHES)


def _usable_hash_col(cursor, prefer: Optional[str] = None) -> Optional[str]:
    """The hash column to group by — the preferred one, or the first with data."""
    if prefer is not None:
        if prefer not in ("sha256", "md5"):
            raise ValueError(f"no such hash column: {prefer!r}")
        candidates: Tuple[str, ...] = (prefer,)
    else:
        candidates = ("sha256", "md5")          # sha256 preferred, as before
    for col in candidates:
        cursor.execute(
            f"SELECT 1 FROM files WHERE COALESCE({col}, '') "
            f"NOT IN ({_bad_sql()}) LIMIT 1")
        if cursor.fetchone():
            return col
    return None


def has_hash_data(db) -> bool:
    """True while the index holds at least one usable hash (duplicate
    detection is meaningful; without hashing every file hashes to ''/ERROR)."""
    conn = db._get_connection()
    return _usable_hash_col(conn.cursor()) is not None


def find_duplicate_groups(db, scope: Optional[Tuple[str, Sequence]] = None, *,
                          fast_hash: bool = False,
                          hash_col: Optional[str] = None,
                          limit: Optional[int] = None,
                          return_files: bool = False) -> List[Dict]:
    """Every duplicate group currently inside `scope` (default: the whole index).

    Returns one dict per group — biggest group first, then biggest file — each
    carrying the group key and its members:

        {'hash': digest, 'count': n, 'size': size_bytes, 'name': first name,
         'size_human': first size, 'paths': [indexed path, ...],
         'mode': 'full' | 'fast', 'hash_col': 'sha256' | 'md5'
         [, 'files': [per-copy dict, ...]]}   (files only if return_files=True)

    `paths` is sorted and every display field is derived from the members, so
    two identical index states produce identical group dicts — that stable
    identity is what the Duplicates tab keys its widgets on, and what
    check_group_copies() below consumes as the "stored group key". In 'fast'
    mode a member only belongs to the group while BOTH hash and size match,
    hence size is part of the key there and merely informational in 'full'
    mode.
    """
    conn = db._get_connection()
    cur = conn.cursor()
    hash_col = _usable_hash_col(cur, hash_col)
    if hash_col is None:
        return []          # nothing hashed → nothing to group (callers decide)

    if scope is None:
        from_where, scope_params = _FULL_SCOPE
    else:
        from_where, scope_params = scope
    if " WHERE " not in from_where.upper():
        raise ValueError(f"scope fragment must carry its WHERE clause: {from_where!r}")
    # Scope is scoped: a move/delete that dropped a row from the search
    # results also drops it from the grouped set (mirrors how the Duplicates
    # tab used to filter the results DataFrame before regroupping).

    # -- query 1: which keys hold more than one file? ------------------------
    # Unknown legacy digests remain candidates, never "full" duplicates.
    # Prefix lengths must agree as well: SHA256(prefix_1) and
    # SHA256(prefix_2) are not interchangeable provenance.
    size_key = "f.size_bytes" if fast_hash else (
        "CASE WHEN f.hash_mode='full' THEN -1 ELSE f.size_bytes END")
    group_cols = [f"f.{hash_col}", "f.hash_mode", "f.hash_limit_bytes", size_key]
    sql1 = (f"SELECT f.{hash_col} AS h, MAX(f.size_bytes) AS s, "
            f"{size_key} AS sk, f.hash_mode AS hm, f.hash_limit_bytes AS hl, COUNT(*) AS cnt "
            f"{from_where} AND f.{hash_col} NOT IN ({_bad_sql()}) "
            f"GROUP BY {', '.join(group_cols)} HAVING cnt > 1 "
            f"ORDER BY cnt DESC, s DESC, h ASC")
    params: List = list(scope_params)
    if limit:
        sql1 += " LIMIT ?"
        params.append(limit)
    cur.execute(sql1, params)
    keys: List[tuple] = [(r['h'], r['hm'], r['hl'], r['sk'])
                         for r in cur.fetchall()]
    if not keys:
        return []

    # -- query 2: fetch each group's member rows (two shared queries, one
    # shared scope — the pipeline's search/where filters survive into both) --
    members: Dict[tuple, List[Dict]] = {k: [] for k in keys}
    hashes = sorted({k[0] for k in keys})
    for i in range(0, len(hashes), _IN_CHUNK):
        chunk = hashes[i:i + _IN_CHUNK]
        where2 = f"AND f.{hash_col} IN ({', '.join('?' * len(chunk))})"
        bind = list(scope_params) + chunk
        cur.execute(f"SELECT f.* {from_where} {where2}", bind)
        for r in cur.fetchall():
            key = (r[hash_col], r['hash_mode'], r['hash_limit_bytes'],
                   r['size_bytes'] if fast_hash or r['hash_mode'] != 'full' else -1)
            bucket = members.get(key)
            if bucket is not None:
                bucket.append(dict(r))

    groups = []
    for key in keys:
        rows = members.get(key) or []
        if len(rows) < 2:
            # The key grouped across the whole index but holds only one file
            # inside the scoped set (search|where filters, or a time range) —
            # not a duplicate *of the scoped set*, so it is not reported.
            continue
        rows.sort(key=lambda r: r['full_path'])    # stable group identity
        first = rows[0]
        g = {'hash': key[0], 'count': len(rows), 'size': first['size_bytes'],
             'name': first['name'], 'size_human': first['size_human'],
             'paths': [r['full_path'] for r in rows],
             'mode': ('fast' if fast_hash or key[1] == 'prefix'
                      else 'full' if key[1] == 'full' else 'unknown'),
             'hash_mode': key[1], 'hash_limit_bytes': key[2],
             'hash_col': hash_col}
        if return_files:
            g['files'] = [{'full_path': r['full_path'], 'name': r['name'],
                           'size_bytes': r['size_bytes'],
                           'size_human': r['size_human'],
                           'modified_at': r['modified_at'],
                           'modified_at_epoch': r['modified_at_epoch'],
                           'hash': r[hash_col], 'hash_mode': r['hash_mode'],
                           'hash_limit_bytes': r['hash_limit_bytes']} for r in rows]
        groups.append(g)
    return groups


def check_group_copies(db, group: Dict) -> Dict[str, List[str]]:
    """Cross-copy check for one stored group — the content-drift detector.

    `group` is a group as stored when first seen (find_duplicate_groups output
    or any reload of it): `hash` (+ `size` when `mode == 'fast'`) is the
    content key and `paths` the indexed paths that held a copy then.

    Returns {'present', 'missing', 'new'}:
      present — stored paths still indexed *and* still on disk (a copy that
                kept its place);
      missing — stored paths that lost their file or their index row;
      new     — other indexed paths that now share the content and exist on
                disk (a copy the group gained).
    Empty lists mean no drift. Trusts the stored digests (nothing is
    re-hashed here) — a file whose bytes changed since indexing still reads
    as a copy until the next scan refreshes its hash, exactly like every
    other query that reads the files table.
    """
    conn = db._get_connection()
    cur = conn.cursor()
    hash_col = group.get('hash_col') or 'sha256'
    if hash_col not in ('sha256', 'md5'):
        raise ValueError("Invalid hash column")
    sql = f"SELECT full_path FROM files WHERE {hash_col} = ?"
    params: list = [group['hash']]
    if 'hash_mode' in group:
        sql += " AND hash_mode = ? AND hash_limit_bytes = ?"
        params += [group['hash_mode'], group.get('hash_limit_bytes', 0)]
    if group.get('mode') in ('fast', 'unknown'):
        sql += " AND size_bytes = ?"
        params.append(group.get('size'))
    indexed = {r['full_path'] for r in cur.execute(sql, params)}
    stored = list(group.get('paths') or [])
    present = [p for p in stored if p in indexed and Path(p).is_file()]
    missing = [p for p in stored if p not in present]
    new = sorted(p for p in indexed if p not in set(stored) and Path(p).is_file())
    return {'present': present, 'missing': missing, 'new': new}
