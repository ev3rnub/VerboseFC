"""Bounded 7z callback/legacy compatibility checks in script and pytest modes."""

import io
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import content_extractor as ce


def run():
    try:
        import py7zr
        from py7zr.io import WriterFactory  # noqa: F401
    except ImportError:
        print('SKIP 7z callback fixtures: modern optional py7zr unavailable')
        return

    class FakeArchive:
        entries = [
            SimpleNamespace(filename='one.txt', uncompressed=1, is_directory=False),
            SimpleNamespace(filename='two.txt', uncompressed=1, is_directory=False),
        ]
        chunks = [('one.txt', b'a' * 20), ('one.txt', b'b' * 20),
                  ('two.txt', b'c' * 200)]
        factory = None
        extracted = False
        streams = {}

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def list(self):
            return self.entries

        def extract(self, *, targets, factory):
            # No filesystem destination is accepted by this signature.
            FakeArchive.extracted = True
            FakeArchive.factory = factory
            for name, data in self.chunks:
                product = factory.products.get(name) or factory.create(name)
                assert product.write(data) == len(data)

        def read(self, targets):
            return self.streams

    extractor = ce.ContentExtractor()
    with tempfile.TemporaryDirectory(prefix='verbosefc-7z-tests-') as temporary:
        path = Path(temporary) / 'callback.7z'
        with patch.object(py7zr, 'SevenZipFile', FakeArchive), \
                patch.object(ce, 'ARCHIVE_MEMBER_READ_BYTES', 32), \
                patch.object(ce, 'MAX_ARCHIVE_ENTRIES', 2):
            text, _ = extractor._extract_archive_content(path)
            factory = FakeArchive.factory
            assert text and 'a' * 20 + 'b' * 12 in text and 'c' * 32 in text
            assert all(product.size() <= 32 for product in factory.products.values())
            assert sum(product.size() for product in factory.products.values()) == 64
            assert factory.remaining == 0
            try:
                factory.create('unexpected.txt')
                raise AssertionError('unexpected output name accepted')
            except ValueError:
                pass
            try:
                factory.create('one.txt')
                raise AssertionError('duplicate output name accepted')
            except ValueError:
                pass

            # Metadata deliberately understates streamed bytes: actual writer
            # counters, not only archive headers, must reject both budgets.
            with patch.object(FakeArchive, 'chunks', [('one.txt', b'x' * 65)]), \
                    patch.object(ce, 'MAX_DOCUMENT_MEMBER_BYTES', 64):
                assert extractor._extract_archive_content(path) == (None, None)
            with patch.object(FakeArchive, 'chunks', [('one.txt', b'x' * 60),
                                                     ('two.txt', b'y' * 60)]), \
                    patch.object(ce, 'MAX_DOCUMENT_MEMBER_BYTES', 80), \
                    patch.object(ce, 'MAX_DOCUMENT_ZIP_BYTES', 100):
                assert extractor._extract_archive_content(path) == (None, None)
            FakeArchive.extracted = False
            with patch.object(ce, 'MAX_DOCUMENT_ZIP_MEMBERS', 1):
                assert extractor._extract_archive_content(path) == (None, None)
            assert not FakeArchive.extracted

            # Simulate the declared py7zr0.20 API: read(targets) -> BytesIO
            # without importing/executing the downloaded older package.
            with patch.dict(sys.modules, {'py7zr.io': None}):
                stream = io.BytesIO(b'legacy token ' + b'z' * 100)
                with patch.object(FakeArchive, 'streams', {'one.txt': stream}):
                    text, _ = extractor._extract_archive_content(path)
                assert text and 'legacy token' in text and len(text.split('\n', 1)[1]) == 32
                assert stream.closed
                oversized = io.BytesIO(b'x' * 65)
                with patch.object(FakeArchive, 'streams', {'one.txt': oversized}), \
                        patch.object(ce, 'MAX_DOCUMENT_MEMBER_BYTES', 64):
                    assert extractor._extract_archive_content(path) == (None, None)
                assert oversized.closed
    print('ALL SEVENZIP RETENTION/EXPANSION AND LEGACY API CHECKS PASSED')


def test_script():
    run()


if __name__ == '__main__':
    run()
