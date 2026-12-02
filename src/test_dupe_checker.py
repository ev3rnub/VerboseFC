"""F9 coverage: duplicates.py — find_duplicate_groups + check_group_copies.

The F-wave shipped these as ONE query path behind three consumers (the
Duplicates tab, the VPL `dedupe`/`duplicates` stages, and the watch loop's
drift check) but only tested them through VPL (test_vpl §22/23). This suite
exercises the module API directly: group keys (full vs fast mode), the
''/ERROR hash exclusions, md5 fallback, scoping, limits, and the cross-copy
drift checker's present/missing/new semantics against real temp files.
"""
import os
import tempfile
import time

from db import SearchDatabase
from duplicates import has_hash_data, find_duplicate_groups, check_group_copies
from vpl_parser import parse_vpl, run_vpl

# (full_path, size_bytes, md5, sha256) — seeded rows, no disk files needed
# for find_duplicate_groups (it is pure SQL over the index).
def seed(db, path, size, md5, sha256, content="quarterly report"):
    db.insert_file(dict(
        name=os.path.basename(path), full_path=path, size_bytes=size,
        size_human=f"{size} B", md5=md5, sha256=sha256,
        hash_mode="full", hash_limit_bytes=0,
        extension=os.path.splitext(path)[1],
        file_type="application/octet-stream", file_category="data",
        created_at_epoch=time.time(), modified_at_epoch=time.time(),
        content=content, content_preview=content[:20]))


def fresh_db():
    d = tempfile.mkdtemp(prefix="vfc_dupe_")
    return SearchDatabase(os.path.join(d, "dup.db"))


def main():
    # --- 1. full-hash mode: key is the hash column alone --------------------
    db = fresh_db()
    seed(db, "/dup/a1.bin", 5 * 1024**2, "a1", "A1")
    seed(db, "/dup/b1.bin", 5 * 1024**2, "b1", "A1")      # same content, equal size
    seed(db, "/dup/b2.bin", 6 * 1024**2, "b2", "A1")      # same content, bigger
    seed(db, "/dup/pa.bin", 2 * 1024**2, "p1", "F1")      # prefix-equal pair…
    seed(db, "/dup/pb.bin", 3 * 1024**2, "p2", "F1")      # …same hash, diff size
    seed(db, "/dup/e1.bin", 1024, "", "")                 # hashing was off
    seed(db, "/dup/e2.bin", 2048, "ERROR", "ERROR")       # unreadable files
    seed(db, "/dup/solo.bin", 4 * 1024**2, "s9", "S9")    # unique hash

    groups = find_duplicate_groups(db)
    by_hash = {g["hash"]: g for g in groups}
    assert set(by_hash) == {"A1", "F1"}, by_hash          # ''/ERROR never group
    assert by_hash["A1"]["count"] == 3 and by_hash["F1"]["count"] == 2, by_hash
    assert by_hash["A1"]["mode"] == "full" and by_hash["A1"]["hash_col"] == "sha256"
    assert by_hash["A1"]["paths"] == sorted(by_hash["A1"]["paths"])
    assert all(g["count"] > 1 for g in groups), groups
    # biggest group first, then biggest file (stable display order)
    assert [(g["hash"], g["count"]) for g in groups] == [("A1", 3), ("F1", 2)], groups
    print("1. full-hash grouping + ordering ok")

    # limit caps the GROUP count
    assert len(find_duplicate_groups(db, limit=1)) == 1
    # return_files adds the per-copy detail the Duplicates tab lists
    g0 = find_duplicate_groups(db, return_files=True)[0]
    assert len(g0["files"]) == g0["count"], g0
    assert all({"name", "size_bytes", "size_human", "modified_at",
                "modified_at_epoch", "hash"} <= set(f) for f in g0["files"])
    assert "files" not in find_duplicate_groups(db)[0]    # default: no detail
    print("2. limit / return_files ok")

    # --- 3. fast mode: key is (hash, size); prefix-equal sizes split -------
    fast = find_duplicate_groups(db, fast_hash=True)
    keys = {(g["hash"], g["size"], tuple(g["paths"])) for g in fast}
    assert len(fast) == 1 and keys == {("A1", 5 * 1024**2,
                                        ("/dup/a1.bin", "/dup/b1.bin"))}, fast
    assert fast[0]["mode"] == "fast"
    print("3. fast-mode key (hash, size) ok")

    # --- 4. md5 fallback + has_hash_data ------------------------------------
    db_md5 = fresh_db()
    seed(db_md5, "/dup/x.bin", 2 * 1024**2, "m2", "")      # sha256-less scan
    seed(db_md5, "/dup/y.bin", 2 * 1024**2, "m2", "")
    g = find_duplicate_groups(db_md5)[0]
    assert g["hash"] == "m2" and g["hash_col"] == "md5" and g["count"] == 2, g
    assert has_hash_data(db_md5) and has_hash_data(db)
    db_none = fresh_db()
    seed(db_none, "/dup/n1.bin", 1024, "", "")
    seed(db_none, "/dup/n2.bin", 2048, "ERROR", "ERROR")
    assert not has_hash_data(db_none)
    assert find_duplicate_groups(db_none) == []
    print("4. md5 fallback + has_hash_data ok")

    # --- 5. scoping: groups are computed over the scoped set only -----------
    db_sc = fresh_db()
    seed(db_sc, "/dup/q1.bin", 4 * 1024**2, "k1", "K1")
    seed(db_sc, "/else/q2.bin", 4 * 1024**2, "k2", "K1")   # the only pair's twin
    seed(db_sc, "/dup/m1.bin", 3 * 1024**2, "n1", "N1")
    seed(db_sc, "/dup/m2.bin", 3 * 1024**2, "n2", "N1")    # pair fully inside /dup
    # K1 groups across the whole index, but a scope that sees only one of
    # its two copies must NOT report it (scoped-singleton exclusion).
    try:
        find_duplicate_groups(db_sc, scope=("FROM files f", ()))
        raise AssertionError("scope fragment without WHERE must raise")
    except ValueError:
        pass
    # A scope whose fragment has no usable WHERE (no WHERE keyword) is a bug
    # in the caller, and must say so loudly (same rule as the VPL engine).
    scoped_dup = find_duplicate_groups(
        db_sc, scope=("FROM files f WHERE f.full_path LIKE '%/dup/%'", ()))
    assert {g["hash"] for g in scoped_dup} == {"N1"}, scoped_dup  # K1 lost a member
    whole = find_duplicate_groups(db_sc)
    assert {g["hash"] for g in whole} == {"K1", "N1"}, whole      # unscoped sees both
    print("5. scope fragment scoping + bad-scope rejection ok")

    # --- 6. bad hash_col -----------------------------------------------------
    try:
        find_duplicate_groups(db, hash_col="sha512")
        raise AssertionError("unknown hash column must raise")
    except ValueError:
        pass
    print("6. bad hash_col raises ok")

    # --- 7. check_group_copies: cross-copy drift checker ---------------------
    # Real temp files + index rows sharing one digest, so present/missing/new
    # drive the checker's INDEX-and-disk comparison for real.
    tmp = tempfile.mkdtemp(prefix="vfc_copies_")
    db_f = SearchDatabase(os.path.join(tempfile.mkdtemp(prefix="vfc_f9db_"), "f9.db"))
    stored_paths = []
    for n in ("a1.bin", "b1.bin", "b2.bin", "err1.bin", "err2.bin"):
        p = os.path.join(tmp, n)
        with open(p, "wb") as fh:
            fh.write(b"quarterly report")
        seed(db_f, p, 1024, "e", "E1")           # indexed copy: row + file
        stored_paths.append(p)
    stored = {"hash": "E1", "count": 5, "size": 1024, "name": "a1.bin",
              "size_human": "1 KB", "paths": list(stored_paths),
              "mode": "full", "hash_col": "sha256"}
    # every copy still indexed + on disk → no drift
    r = check_group_copies(db_f, stored)
    assert r == {"present": list(stored_paths), "missing": [], "new": []}, r
    # a lost copy (file AND row gone) reports as missing…
    b1 = os.path.join(tmp, "b1.bin")
    os.remove(b1)
    db_f.delete_file_by_path(b1)
    r = check_group_copies(db_f, stored)
    assert r["missing"] == [b1], r
    assert sorted(r["present"]) == sorted(p for p in stored_paths if p != b1), r
    # …a gained copy (indexed, on disk, outside the stored snapshot) as new…
    gain = os.path.join(tmp, "gain.bin")
    with open(gain, "wb") as fh:
        fh.write(b"quarterly report")
    seed(db_f, gain, 1024, "e", "E1")
    # …and a file on disk that was NEVER indexed stays invisible (the checker
    # compares against the index, not the filesystem).
    ghost = os.path.join(tmp, "ghost.bin")
    with open(ghost, "wb") as fh:
        fh.write(b"quarterly report")
    r = check_group_copies(db_f, stored)
    assert r["new"] == [gain], r
    assert ghost not in sum(r.values(), []), r
    # fast-mode groups key on (hash, size): a same-hash copy of the WRONG
    # size is neither new nor present (the stored group key excludes it).
    wrongp = os.path.join(tmp, "wrong.bin")
    with open(wrongp, "wb") as fh:
        fh.write(b"quarterly report")
    seed(db_f, wrongp, 7 * 1024**2, "e", "E1")
    r = check_group_copies(db_f, dict(stored, mode="fast", size=1024))
    assert r["new"] == [gain], r                 # wrong-size copy excluded
    assert wrongp not in r["new"] and ghost not in r["new"], r
    print("7. check_group_copies present/missing/new ok")

    # --- 8. VPL passthrough sanity (same function behind `dedupe`) ----------
    res = run_vpl(db_sc, parse_vpl("dedupe"))         # K1 + N1 groups, unscoped
    assert res.total == 2 and res.total == len(res.df), res.df
    assert "count" in res.df.columns and res.df["count"].tolist() == [2, 2]
    assert run_vpl(db_sc, parse_vpl("search milk | dedupe")).total == 0  # empty scope
    resf = run_vpl(db_sc, parse_vpl("search quarterly | dedupe fast"))
    assert resf.total == 2 and set(resf.df["count"]) == {2}, resf.df
    print("8. VPL dedupe passthrough ok")

    print("ALL DUPE-CHECKER TESTS PASSED")


def run():
    main()


def test_script():
    run()


if __name__ == "__main__":
    main()
