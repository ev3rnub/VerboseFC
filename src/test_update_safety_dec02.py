"""Bounded offline updater security regressions; script and pytest compatible."""

import io
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import update_apply as ua
import update_check as uc


def _write(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _bundle(path, src):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(src.rglob("*")):
            if item.is_file():
                archive.write(item, "src/" + item.relative_to(src).as_posix())
    return path.as_uri()


def _refused_extract(archive, dest, expected, **budgets):
    try:
        ua._safe_extract(archive, dest, **budgets)
    except RuntimeError as exc:
        assert expected in str(exc), str(exc)
    else:
        raise AssertionError("unsafe archive was accepted")
    assert not dest.exists(), "partial extraction survived"
    assert not list(dest.parent.glob(dest.name + "_tmp*")), "temporary output survived"


def _case_manifest_and_shadowing(tmp):
    candidate = tmp / "candidate"
    _write(candidate, "update_check.py", b"VALUE = 'verified module'\n")
    _write(candidate, "requirements.txt", b"streamlit\n")
    _write(candidate, "pkg/__init__.py", b"VALUE = 1\n")
    _write(candidate, "pkg/assets/config.json", b'{"mode": "safe"}')
    marker = uc.build_marker(candidate)
    baseline = marker["fingerprint"]
    assert len(baseline) == 64
    assert marker["fingerprint_format"] == "sha256-manifest-v1"
    assert uc.src_fingerprint(candidate) == baseline

    for payload in ("update_check/__init__.py", "update_check.pyc",
                    "extensions/plugin.so", ".hidden/startup.pth",
                    "pkg/assets/additional.json"):
        _write(candidate, payload, b"unchecked payload\n")
        assert uc.src_fingerprint(candidate) != baseline, payload
        app = tmp / ("app_" + payload.replace("/", "_"))
        _write(app / "src", "old.py", b"VALUE = 'old'\n")
        before = uc.src_fingerprint(app / "src")
        staging = tmp / "rejected_stage"
        staging.mkdir()
        result = ua.update_apply(
            staging, app, "apply", marker,
            bundle_url=_bundle(tmp / "shadow.zip", candidate))
        assert not result["ok"], payload
        assert "gate failed" in result["detail"], result
        assert uc.src_fingerprint(app / "src") == before
        assert not staging.exists()
        (candidate / payload).unlink()
    _write(candidate, "pkg/assets/config.json", b'{"mode": "changed"}')
    assert uc.src_fingerprint(candidate) != baseline
    _write(candidate, "pkg/assets/config.json", b'{"mode": "safe"}')
    # Relative paths, not basenames or ambiguous concatenation, bind content.
    (candidate / "pkg/assets/config.json").rename(candidate / "pkg/config.json")
    assert uc.src_fingerprint(candidate) != baseline
    (candidate / "pkg/config.json").rename(candidate / "pkg/assets/config.json")

    # Excluded code/cache is neither authenticated nor installed.
    for payload in ("test_ignored.py", "pkg/test_ignored.py",
                    "tests/update_check/__init__.py",
                    "__pycache__/update_check.cpython-313.pyc",
                    "pkg/__pycache__/__init__.cpython-313.pyc",
                    ".pytest_cache/state"):
        _write(candidate, payload, b"not installed\n")
    _write(candidate, "RELEASE.json", b'{"fingerprint": "untrusted archive marker"}')
    assert uc.src_fingerprint(candidate) == baseline
    app = tmp / "clean_install"
    _write(app / "src", "old.py", b"old\n")
    _write(app / "src", "update_check/__init__.py", b"VALUE = 'old shadow'\n")
    staging = tmp / "accepted_stage"
    staging.mkdir()
    result = ua.update_apply(staging, app, "apply", marker,
                             bundle_url=_bundle(tmp / "clean.zip", candidate))
    assert result["ok"] and result["changed"], result
    installed = app / "src"
    assert uc.src_fingerprint(installed) == baseline
    assert set(uc.runtime_payload_files(installed)) == set(uc.runtime_payload_files(candidate))
    assert not (installed / "tests").exists()
    assert not list(installed.rglob("test_*.py"))
    assert not list(installed.rglob("__pycache__"))
    assert not (installed / "update_check").exists()
    assert json.loads((installed / "RELEASE.json").read_text()) == marker
    # A fresh import must choose the verified module, not an unchecked package.
    imported = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "import update_check; print(update_check.VALUE)", str(installed)],
        capture_output=True, text=True, timeout=5, check=True)
    assert imported.stdout.strip() == "verified module"

    if hasattr(Path, "symlink_to"):
        link = candidate / "linked.py"
        link.symlink_to(candidate / "update_check.py")
        try:
            try:
                uc.src_fingerprint(candidate)
            except ValueError:
                pass
            else:
                raise AssertionError("runtime symlink was fingerprinted")
        finally:
            link.unlink()


def _case_metadata_budgets(tmp):
    bomb = tmp / "compressible.zip"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("src/alpha.py", b"x" * (256 * 1024))
    assert bomb.stat().st_size < 4096, "fixture is not highly compressible"
    staging = tmp / "bomb_stage"
    staging.mkdir()
    root, _, reason = ua.fetch_bundle(
        staging, bomb.as_uri(), max_bytes=4096,
        max_member_bytes=128 * 1024, max_expanded_bytes=1024 * 1024)
    assert root is None and "per-member" in reason, reason
    assert list(staging.iterdir()) == [], "rejected bundle artifacts survived"

    aggregate = tmp / "aggregate.zip"
    with zipfile.ZipFile(aggregate, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("src/a.py", b"a" * 4096)
        archive.writestr("src/b.py", b"b" * 4096)
    with zipfile.ZipFile(aggregate) as archive:
        _refused_extract(archive, tmp / "aggregate_out", "aggregate",
                         max_member_bytes=8192, max_expanded_bytes=6144)
    with zipfile.ZipFile(aggregate) as archive:
        _refused_extract(archive, tmp / "count_out", "member-count", max_members=1)

    # Directory entries count too; zero-byte payloads cannot bypass the count.
    directories = tmp / "directories.zip"
    with zipfile.ZipFile(directories, "w") as archive:
        archive.writestr("src/", b"")
        archive.writestr("src/nested/", b"")
    with zipfile.ZipFile(directories) as archive:
        _refused_extract(archive, tmp / "dir_count_out", "member-count", max_members=1)

    # Exactly-at-budget valid archives still extract.
    with zipfile.ZipFile(aggregate) as archive:
        ua._safe_extract(archive, tmp / "boundary_ok", max_members=2,
                         max_member_bytes=4096, max_expanded_bytes=8192)
    assert (tmp / "boundary_ok/src/b.py").stat().st_size == 4096

    # No Content-Length: enforce the compressed download cap on actual reads
    # and close the file before removing it (also works on Windows).
    response = io.BytesIO(bomb.read_bytes())
    response.headers = {}
    response.status = 200
    with patch.object(ua.urllib.request, "urlopen", return_value=response):
        root, _, reason = ua.fetch_bundle(staging, bomb.as_uri(), max_bytes=16)
    assert root is None and "size cap" in reason, reason
    assert list(staging.iterdir()) == []


def _case_installed_verification(tmp):
    candidate = tmp / "postcopy_candidate"
    _write(candidate, "app.py", b"verified\n")
    marker = uc.build_marker(candidate)
    app = tmp / "postcopy_app"
    _write(app / "src", "old.py", b"old\n")
    staging = tmp / "postcopy_stage"
    staging.mkdir()
    real_swap = ua._swap_tree

    def corrupted_copy(source, target):
        real_swap(source, target)
        _write(target, "app/__init__.py", b"unverified package\n")

    with patch.object(ua, "_swap_tree", side_effect=corrupted_copy):
        result = ua.update_apply(
            staging, app, "apply", marker,
            bundle_url=_bundle(tmp / "postcopy.zip", candidate))
    assert not result["ok"] and "MIXED" in result["message"], result
    assert "failed verification" in result["detail"], result
    snapshots = list(staging.glob("src_before_*"))
    assert len(snapshots) == 1 and (snapshots[0] / "old.py").read_bytes() == b"old\n"
    assert not (staging / "repo.zip").exists()
    assert not (staging / "unzipped").exists()


class _LyingArchive:
    """Exercise output counters independently of zipfile's own size/CRC checks."""

    def __init__(self, data):
        self.info = zipfile.ZipInfo("src/a.py")
        self.info.file_size = 1
        self.data = data

    def infolist(self):
        return [self.info]

    def open(self, member):
        return io.BytesIO(self.data)


def _case_stream_budgets(tmp):
    _refused_extract(_LyingArchive(b"x" * 1024), tmp / "stream_member",
                     "streamed per-member", max_member_bytes=32,
                     max_expanded_bytes=2048)
    _refused_extract(_LyingArchive(b"x" * 1024), tmp / "stream_total",
                     "streamed aggregate", max_member_bytes=2048,
                     max_expanded_bytes=32)
    _refused_extract(_LyingArchive(b"xx"), tmp / "stream_size",
                     "declared size", max_member_bytes=32,
                     max_expanded_bytes=32)
    _refused_extract(_LyingArchive(b""), tmp / "stream_truncated",
                     "declared size", max_member_bytes=32,
                     max_expanded_bytes=32)

    # The declared totals fit, but actual aggregate output crosses the limit
    # after a previous member has already been written.
    class SeveralMembers(_LyingArchive):
        def __init__(self):
            super().__init__(b"x" * 64)
            self.first = zipfile.ZipInfo("src/first.py")
            self.first.file_size = 16

        def infolist(self):
            return [self.first, self.info]

        def open(self, member):
            return io.BytesIO(b"a" * 16 if member is self.first else self.data)

    _refused_extract(SeveralMembers(), tmp / "stream_accumulated",
                     "streamed aggregate", max_member_bytes=128,
                     max_expanded_bytes=32)


def _case_path_guards(tmp):
    for index, name in enumerate(("../escape", "/absolute", "src/../escape",
                                  "src\\..\\escape", "C:/escape", "src/./alias")):
        path = tmp / f"unsafe_{index}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("src/good.py", b"safe")
            archive.writestr(name, b"unsafe")
        with zipfile.ZipFile(path) as archive:
            _refused_extract(archive, tmp / f"unsafe_out_{index}", "unsafe")
    for index, mode in enumerate((0o120777, 0o010600)):
        path = tmp / f"special_{index}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            member = zipfile.ZipInfo("src/special")
            member.create_system = 3
            member.external_attr = mode << 16
            archive.writestr(member, b"x")
        with zipfile.ZipFile(path) as archive:
            _refused_extract(archive, tmp / f"special_out_{index}", "special")
    path = tmp / "aliases.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("src/Alpha.py", b"a")
        archive.writestr("src/alpha.py", b"b")
    with zipfile.ZipFile(path) as archive:
        _refused_extract(archive, tmp / "aliases_out", "duplicate")


def main():
    with tempfile.TemporaryDirectory(prefix="vfc_update_safety_") as directory:
        tmp = Path(directory)
        for case in (_case_manifest_and_shadowing, _case_metadata_budgets,
                     _case_installed_verification, _case_stream_budgets,
                     _case_path_guards):
            case(tmp)
            print(f"ok {case.__name__}")
    print("ALL UPDATE-SAFETY REGRESSIONS PASSED")
    return 0


def run():
    assert main() == 0


def test_script():
    run()


if __name__ == "__main__":
    sys.exit(main())
