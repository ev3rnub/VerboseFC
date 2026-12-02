"""Fail-closed POSIX filesystem primitives shared by scanning and extraction.

Symlinks are not accepted as source files. Directory operations are anchored
to open descriptors; platforms without no-follow/dir_fd support refuse them.
"""
import hashlib
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path


def require_safe_fs():
    if (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")
            or not hasattr(os, "O_NONBLOCK") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd):
        raise OSError("Safe no-follow filesystem operations unavailable on this platform")


def physical_path(path):
    """Normalize only macOS's immutable system aliases, not user symlinks."""
    value = os.path.abspath(os.path.expanduser(os.fspath(path)))
    if sys.platform == "darwin":
        for alias in ("/var", "/tmp", "/etc"):
            if value == alias or value.startswith(alias + "/"):
                value = "/private" + value
                break
    return Path(value)


@contextmanager
def directory_fd(path, create=False):
    require_safe_fs()
    path = physical_path(path)
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def private_directory_fd(root, parts=(), create=False):
    """Anchor a private destination root and each relative child directory."""
    with directory_fd(root, create=create) as anchor:
        fd = os.dup(anchor)
        try:
            for part in (None, *parts):
                if part is not None:
                    if part in ("", ".", "..") or "/" in part:
                        raise ValueError("Invalid destination component")
                    if create:
                        try:
                            os.mkdir(part, 0o700, dir_fd=fd)
                        except FileExistsError:
                            pass
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    dir_fd=fd)
                    os.close(fd)
                    fd = child
                entry = os.fstat(fd)
                if entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) & 0o077:
                    raise PermissionError("Backup directories must be owner-only (0700)")
            yield fd
        finally:
            os.close(fd)


@contextmanager
def open_regular(path):
    """Open without FIFO blocking or symlink following, then check the fd."""
    require_safe_fs()
    path = physical_path(path)
    with directory_fd(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                     dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Not a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                yield stream
        finally:
            os.close(fd)


def file_identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def sha256_stream(stream):
    stream.seek(0)
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def secure_database_path(path):
    """Protect existing/new databases and sidecars inside an owner-only dir."""
    path = physical_path(path)
    with directory_fd(path.parent, create=True) as parent:
        st = os.fstat(parent)
        if st.st_uid != os.geteuid():
            raise PermissionError("Index directory must be owned by the current user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            if path.parent.name != ".verbosefc":
                raise PermissionError("Choose a private mode-0700 index directory")
            os.fchmod(parent, 0o700)
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                fd = os.open(path.name + suffix,
                             os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
                             | (os.O_CREAT if not suffix else 0),
                             0o600, dir_fd=parent)
            except FileNotFoundError:
                continue
            try:
                entry = os.fstat(fd)
                if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.geteuid()
                        or entry.st_nlink != 1):
                    raise PermissionError("Unsafe index database or sidecar")
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
    return str(path)
