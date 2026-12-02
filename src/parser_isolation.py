"""Killable document/regex workers. No threads execute untrusted parsers/regexes."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

DOCUMENT_TIMEOUT_SECONDS = 8.0
REGEX_TIMEOUT_SECONDS = 0.75
MAX_REGEX_PATTERN_CHARS = 4096
MAX_REGEX_INPUT_CHARS = 100_000
MAX_WORKER_REPLY_BYTES = 4_000_000
MAX_WORKER_REQUEST_BYTES = 2_000_000
WORKER_MEMORY_BYTES = 768 * 1024 * 1024
MAX_DOCUMENT_SOURCE_BYTES = 64_000_000
_LIBPROC = None


def _resident_bytes(pid):
    """macOS kernel RSS query without shell tools or optional packages."""
    global _LIBPROC
    if sys.platform != 'darwin':
        return 0
    import ctypes
    if _LIBPROC is None:
        _LIBPROC = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    buffer = ctypes.create_string_buffer(128)
    count = _LIBPROC.proc_pidinfo(pid, 4, 0, buffer, len(buffer))  # PROC_PIDTASKINFO
    if count <= 0:
        return 0  # child may already have exited
    import struct
    return struct.unpack_from('QQ', buffer.raw)[1]


class IsolationError(ValueError):
    """Execution refused, exhausted a budget, or failed in the worker."""


def run_isolated(operation, payload, timeout):
    if operation in ('document', 'archive'):
        import tempfile
        with tempfile.TemporaryDirectory(prefix='verbosefc-parser-') as temporary:
            return _run_isolated(operation, dict(payload, temporary=temporary), timeout)
    return _run_isolated(operation, payload, timeout)


def _run_isolated(operation, payload, timeout):
    request = json.dumps({'operation': operation, 'payload': payload}).encode('utf-8')
    if len(request) > MAX_WORKER_REQUEST_BYTES:
        raise IsolationError('worker input limit exceeded')
    process = subprocess.Popen(
        [sys.executable, '-I', str(Path(__file__).resolve())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=(os.name == 'posix'))
    try:
        try:
            deadline = time.monotonic() + timeout
            data = request
            while True:
                try:
                    output, _ = process.communicate(data, timeout=min(
                        0.05, max(0.001, deadline - time.monotonic())))
                    break
                except subprocess.TimeoutExpired:
                    data = None  # communicate retains the unsent input buffer
                    if time.monotonic() >= deadline:
                        raise IsolationError(f'{operation}: deadline exceeded ({timeout:g}s)')
                    if _resident_bytes(process.pid) > WORKER_MEMORY_BYTES:
                        raise IsolationError(f'{operation}: worker memory limit exceeded')
        except OSError as exc:
            raise IsolationError(f'{operation}: resource monitoring failed') from exc
        if process.returncode or len(output) > MAX_WORKER_REPLY_BYTES:
            raise IsolationError(f'{operation}: worker resource limit or failure')
        try:
            reply = json.loads(output)
        except (ValueError, UnicodeError):
            raise IsolationError(f'{operation}: invalid worker reply')
        if 'error' in reply:
            raise IsolationError(reply['error'])
        return reply['result']
    finally:
        if process.poll() is None:
            if os.name == 'posix':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
        process.communicate()


def regex_request(pattern, text=None):
    """Validate or search one regex, including compilation inside the deadline."""
    if len(pattern) > MAX_REGEX_PATTERN_CHARS:
        raise IsolationError(f'regex pattern limit is {MAX_REGEX_PATTERN_CHARS} characters')
    if text is not None and len(text) > MAX_REGEX_INPUT_CHARS:
        raise IsolationError(f'regex input limit is {MAX_REGEX_INPUT_CHARS} characters')
    return run_isolated('regex', {'pattern': pattern, 'text': text},
                        REGEX_TIMEOUT_SECONDS)


def _resource_limits():
    # macOS rejects RLIMIT_DATA/AS; the parent monitors its kernel RSS instead.
    # Fail closed elsewhere rather than pretending a deadline bounds memory.
    if sys.platform != 'darwin' and not sys.platform.startswith('linux'):
        raise IsolationError('resource-limited workers require macOS or Linux')
    try:
        import resource
    except ImportError:
        raise IsolationError('worker resource limits unavailable')
    for name, limit in [('RLIMIT_CPU', 10),
                        ('RLIMIT_FSIZE', MAX_DOCUMENT_SOURCE_BYTES),
                        ('RLIMIT_CORE', 0)]:
        if hasattr(resource, name):
            kind = getattr(resource, name)
            _, hard = resource.getrlimit(kind)
            value = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
            resource.setrlimit(kind, (value, value))
    if sys.platform.startswith('linux'):
        resource.setrlimit(resource.RLIMIT_AS, (WORKER_MEMORY_BYTES, WORKER_MEMORY_BYTES))


def _worker():
    _resource_limits()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    request = json.loads(sys.stdin.buffer.read(MAX_WORKER_REQUEST_BYTES + 1))
    payload = request['payload']
    if request['operation'] == 'regex':
        import re
        rx = re.compile(payload['pattern'])
        result = {'groups': rx.groups, 'match': None}
        if payload['text'] is not None:
            match = rx.search(payload['text'])
            if match:
                result['match'] = {
                    'value': match.group(1) if rx.groups else match.group(),
                    'start': match.start(), 'end': match.end(),
                }
        return result
    if request['operation'] in ('document', 'archive'):
        from content_extractor import ContentExtractor, MAX_CONTENT_CHARS
        from safe_fs_integrity import open_regular
        path = Path(payload['path'])
        extractor = ContentExtractor()
        method = (extractor._extract_archive_content if request['operation'] == 'archive'
                  else extractor._extract_content)
        # Libraries must never reopen an attacker-replaceable original path.
        # The descriptor opener rejects special files/symlink components; the
        # private bounded snapshot retains only the suffix needed for dispatch.
        snapshot = Path(payload['temporary']) / ('source' + ''.join(path.suffixes))
        with open_regular(path) as source, snapshot.open('xb') as target:
            total = 0
            while True:
                block = source.read(min(64_000, MAX_DOCUMENT_SOURCE_BYTES - total + 1))
                if not block:
                    break
                total += len(block)
                if total > MAX_DOCUMENT_SOURCE_BYTES:
                    raise IsolationError('document: source byte budget exceeded')
                target.write(block)
        content, _ = method(snapshot)
        if content is None:
            return [None, None]
        content = content[:MAX_CONTENT_CHARS]
        return [content, extractor._get_preview(content)]
    raise IsolationError('unknown worker operation')


if __name__ == '__main__':
    try:
        reply = {'result': _worker()}
    except Exception as exc:
        reply = {'error': f'{type(exc).__name__}: {str(exc)[:500]}'}
    encoded = json.dumps(reply, ensure_ascii=False).encode('utf-8')
    if len(encoded) > MAX_WORKER_REPLY_BYTES:
        encoded = b'{"error": "worker output limit exceeded"}'
    sys.stdout.buffer.write(encoded)
