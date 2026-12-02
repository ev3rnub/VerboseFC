"""
Content extraction module for Phase 1.
Extracts text content from various file types.
"""

import os
import re
from typing import Optional, Tuple
from pathlib import Path


# Bounded-read budgets. Without these, extraction read whole files (and whole
# archive members) into memory before truncating, so one huge .log or one
# multi-gigabyte zip member could stall or OOM a worker process.
MAX_CONTENT_CHARS = 500_000        # stored text per file
MAX_READ_BYTES = 2_000_000         # bytes read from a plain text file
ARCHIVE_MEMBER_READ_BYTES = 4096   # bytes read per archive member (we keep 1000 chars)
MAX_ARCHIVE_ENTRIES = 50           # members inspected per archive
MAX_SPREADSHEET_ROWS = 10_000      # across every worksheet, including empty rows
MAX_SPREADSHEET_CELLS = 100_000    # padded cells count too
MAX_DOCUMENT_ZIP_BYTES = 32_000_000
MAX_DOCUMENT_MEMBER_BYTES = 8_000_000
MAX_DOCUMENT_ZIP_MEMBERS = 2000
ARCHIVE_TEXT_EXTS = ('.txt', '.md', '.csv', '.json', '.xml', '.log', '.yml', '.yaml', '.ini', '.cfg')


class ContentExtractor:
    """Extracts text content from files for search indexing."""
    
    # File type categories for categorization
    FILE_CATEGORIES = {
        'document': {'.txt', '.md', '.csv', '.json', '.xml', '.log', '.rtf', '.html', '.htm', '.pdf', '.docx', '.xlsx', '.pptx', '.odt', '.ods', '.odp'},
        'image': {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tiff', '.tif', '.svg', '.webp', '.ico'},
        'video': {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm', '.m4v'},
        'audio': {'.mp3', '.wav', '.flac', '.aac', '.ogg', '.wma', '.m4a'},
        'archive': {'.zip', '.tar', '.gz', '.rar', '.7z', '.bz2', '.xz', '.tgz'},
        'code': {'.py', '.js', '.ts', '.java', '.cpp', '.c', '.h', '.hpp', '.cs', '.go', '.rs', '.php', '.rb', '.swift', '.kt', '.sql', '.sh', '.bash', '.yml', '.yaml', '.toml', '.ini', '.cfg', '.conf'},
        'data': {'.db', '.sqlite', '.sqlite3', '.mdb', '.accdb', '.parquet', '.hdf', '.h5'},
    }
    
    # Text file extensions that can be read directly
    TEXT_EXTENSIONS = {'.txt', '.md', '.csv', '.json', '.xml', '.log', '.html', '.htm', '.py', '.js', '.ts', '.java', '.cpp', '.c', '.h', '.hpp', '.cs', '.go', '.rs', '.php', '.rb', '.swift', '.kt', '.sql', '.sh', '.bash', '.yml', '.yaml', '.toml', '.ini', '.cfg', '.conf'}
    
    def __init__(self):
        self._pdf_extractor = None
        self._docx_extractor = None
        self._xlsx_extractor = None
        self._pptx_extractor = None
        self._eml_extractor = None
        
    def _get_text_from_file(self, file_path: Path,
                           max_bytes: int = MAX_READ_BYTES) -> Optional[str]:
        """Read at most `max_bytes` of a file and decode it as text.

        Reads a bounded prefix instead of the whole file: the old version did
        f.read() on the entire file and only then cut it to 500,000 characters,
        so a multi-gigabyte .log allocated the whole thing in the worker.
        UTF-8 with errors='replace' never raises, so the previous four-encoding
        loop only ever ran its first iteration; BOM handling is preserved.
        """
        try:
            with open(file_path, 'rb') as f:
                raw = f.read(max_bytes)
        except Exception:
            return None
        if raw.startswith(b"\xef\xbb\xbf"):      # utf-8-sig compatibility
            raw = raw[3:]
        content = raw.decode('utf-8', errors='replace')
        if len(content) > MAX_CONTENT_CHARS:
            content = content[:MAX_CONTENT_CHARS] + "\n\n[Content truncated - file too large]"
        return content

    def _get_preview(self, content: str, max_length: int = 500) -> str:
        """Generate a preview of content (first N characters)."""
        if not content:
            return ""
        # Clean up whitespace
        content = re.sub(r'\s+', ' ', content.strip())
        if len(content) <= max_length:
            return content
        return content[:max_length] + "..."

    @staticmethod
    def _join_bounded(parts, separator='\n'):
        """Stop accumulating parser output once the common text cap is met."""
        output = []
        remaining = MAX_CONTENT_CHARS
        for part in parts:
            if not part:
                continue
            if output:
                piece = separator[:remaining]
                output.append(piece)
                remaining -= len(piece)
            piece = part[:remaining]
            output.append(piece)
            remaining -= len(piece)
            if remaining <= 0:
                break
        return ''.join(output)

    def _extract_markup_text(self, file_path: Path) -> Optional[Tuple[str, str]]:
        """Reduce HTML/XML markup to visible text, or None if parsing fails.

        A successful parse returns (text, preview) even when the markup
        leaves no visible text: a script-only page extracts to "" instead of
        indexing the JavaScript body, a style-only page instead of the CSS.
        Returning ("", "") is the point -- the caller must NOT fall back to
        the raw source after a parse that merely produced nothing.
        """
        content = self._get_text_from_file(file_path)
        if content is None:
            return None
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(content, 'html.parser')
            # Remove script and style elements
            for script in soup(['script', 'style']):
                script.decompose()
            text = soup.get_text()
            text = re.sub(r'\s+', ' ', text).strip()
            return text, self._get_preview(text)
        except Exception:
            return None

    def extract_content(self, file_path: Path) -> Tuple[Optional[str], Optional[str]]:
        """All parsers share a killable deadline, memory and output boundary."""
        from parser_isolation import DOCUMENT_TIMEOUT_SECONDS, IsolationError, run_isolated
        try:
            return tuple(run_isolated('document', {'path': str(file_path)},
                                      DOCUMENT_TIMEOUT_SECONDS))
        except (IsolationError, OSError):
            return None, None

    @staticmethod
    def _check_document_zip(file_path: Path) -> None:
        """Bound both declared and actual expanded bytes before office parsing."""
        import zipfile
        with zipfile.ZipFile(file_path) as archive:
            members = archive.infolist()
            if len(members) > MAX_DOCUMENT_ZIP_MEMBERS:
                raise ValueError('document ZIP member budget exceeded')
            if (any(m.file_size > MAX_DOCUMENT_MEMBER_BYTES for m in members)
                    or sum(m.file_size for m in members) > MAX_DOCUMENT_ZIP_BYTES):
                raise ValueError('document ZIP expansion budget exceeded')
            total = 0
            for member in members:
                size = 0
                with archive.open(member) as source:
                    while True:
                        chunk = source.read(min(64_000, MAX_DOCUMENT_MEMBER_BYTES - size + 1,
                                                MAX_DOCUMENT_ZIP_BYTES - total + 1))
                        if not chunk:
                            break
                        size += len(chunk)
                        total += len(chunk)
                        if size > MAX_DOCUMENT_MEMBER_BYTES or total > MAX_DOCUMENT_ZIP_BYTES:
                            raise ValueError('document ZIP expansion budget exceeded')

    def _extract_content(self, file_path: Path) -> Tuple[Optional[str], Optional[str]]:
        """
        Extract text content and preview from a file.
        Returns (full_content, preview) or (None, None) if extraction fails.
        """
        ext = file_path.suffix.lower()
        if ext in {'.docx', '.xlsx', '.pptx'}:
            self._check_document_zip(file_path)

        # HTML/XML files - BeautifulSoup runs BEFORE the plain-text read:
        # these suffixes are also in TEXT_EXTENSIONS, so the text path used
        # to swallow them first and index the raw source (script bodies and
        # CSS included). A successful parse now always returns the stripped
        # text; only a read/parse failure falls through to the raw read.
        if ext in {'.html', '.htm', '.xml'}:
            parsed = self._extract_markup_text(file_path)
            if parsed is not None:
                return parsed

        # Text files - read directly
        if ext in self.TEXT_EXTENSIONS:
            content = self._get_text_from_file(file_path)
            if content:
                return content, self._get_preview(content)
            return None, None
        
        # PDF files
        if ext == '.pdf':
            try:
                import PyPDF2
                reader = PyPDF2.PdfReader(file_path)
                content = self._join_bounded(page.extract_text() for page in reader.pages)
                return content, self._get_preview(content)
            except Exception:
                return None, None
        
        # Word documents
        if ext == '.docx':
            try:
                from docx import Document
                doc = Document(file_path)
                content = self._join_bounded(p.text for p in doc.paragraphs)
                return content, self._get_preview(content)
            except Exception:
                return None, None
        
        # Excel files
        if ext == '.xlsx':
            try:
                import openpyxl
                wb = openpyxl.load_workbook(file_path, read_only=True)
                try:
                    parts = []
                    chars = rows = cells = 0

                    def append(text):
                        nonlocal chars
                        text = text[:MAX_CONTENT_CHARS - chars]
                        parts.append(text)
                        chars += len(text)

                    for sheet in wb:
                        # Reject spoofed/sparse dimensions before iter_rows can
                        # allocate a gigantic padded tuple for a single row.
                        width = sheet.max_column or 0
                        height = sheet.max_row or 0
                        if (height > MAX_SPREADSHEET_ROWS - rows
                                or width * height > MAX_SPREADSHEET_CELLS - cells):
                            raise ValueError('spreadsheet row/cell budget exceeded')
                        append(f"Sheet: {sheet.title}\n")
                        for row in sheet.iter_rows(values_only=True):
                            rows += 1
                            cells += len(row)
                            if rows > MAX_SPREADSHEET_ROWS or cells > MAX_SPREADSHEET_CELLS:
                                raise ValueError('spreadsheet row/cell budget exceeded')
                            for number, cell in enumerate(row):
                                if number:
                                    append('\t')
                                if cell is not None:
                                    append(str(cell))
                                if chars >= MAX_CONTENT_CHARS:
                                    break
                            append('\n')
                            if chars >= MAX_CONTENT_CHARS:
                                break
                        if chars >= MAX_CONTENT_CHARS:
                            break
                        append('\n')
                    content = ''.join(parts)
                finally:
                    wb.close()
                return content, self._get_preview(content)
            except Exception:
                return None, None
        
        # PowerPoint files
        if ext == '.pptx':
            try:
                from pptx import Presentation
                prs = Presentation(file_path)
                def slide_parts():
                    for number, slide in enumerate(prs.slides, 1):
                        yield f"Slide {number}:\n"
                        for shape in slide.shapes:
                            if hasattr(shape, "text") and shape.text:
                                yield shape.text
                content = self._join_bounded(slide_parts())
                return content, self._get_preview(content)
            except Exception:
                return None, None
        
        # Archive files
        if ext in {'.zip', '.tar', '.gz', '.7z', '.rar'}:
            # For .tar.gz, check the full extension
            full_ext = ''.join(file_path.suffixes).lower()
            if full_ext == '.tar.gz':
                return self._extract_archive_content(file_path)
            elif ext == '.gz':
                # Not a tar.gz, skip
                pass
            else:
                return self._extract_archive_content(file_path)
        
        # Email files
        if ext == '.eml':
            try:
                import email
                with open(file_path, 'rb') as f:
                    msg = email.message_from_bytes(f.read(MAX_READ_BYTES))
                parts = []
                if msg.is_multipart():
                    for part in msg.walk():
                        content_type = part.get_content_type()
                        if content_type in ['text/plain', 'text/html']:
                            charset = part.get_content_charset() or 'utf-8'
                            try:
                                text = part.get_payload(decode=True).decode(charset, errors='replace')
                                parts.append(text)
                            except Exception:
                                continue
                else:
                    charset = msg.get_content_charset() or 'utf-8'
                    try:
                        text = msg.get_payload(decode=True).decode(charset, errors='replace')
                        parts.append(text)
                    except Exception:
                        pass
                content = self._join_bounded(parts, '\n\n')
                return content, self._get_preview(content)
            except Exception:
                return None, None
        
        # Other binary files - no content extraction
        return None, None
    
    def extract_archive_content(self, file_path: Path) -> Tuple[Optional[str], Optional[str]]:
        from parser_isolation import DOCUMENT_TIMEOUT_SECONDS, IsolationError, run_isolated
        try:
            return tuple(run_isolated('archive', {'path': str(file_path)},
                                      DOCUMENT_TIMEOUT_SECONDS))
        except (IsolationError, OSError):
            return None, None

    def _extract_archive_content(self, file_path: Path) -> Tuple[Optional[str], Optional[str]]:
        """Extract text from .zip / .tar / .tar.gz / .7z members.

        Member reads are capped (ARCHIVE_MEMBER_READ_BYTES) and the number of
        members inspected is capped (MAX_ARCHIVE_ENTRIES), so one big archive
        can no longer dominate a scan. .rar is deliberately not handled: this
        app uses no RAR library, so those archives are indexed by metadata only.
        """
        import zipfile
        import tarfile

        def member_text(name: str, read) -> Optional[str]:
            """Keep only the first characters of a text member, labelled by name."""
            if not name.endswith(ARCHIVE_TEXT_EXTS):
                return None
            try:
                raw = read(ARCHIVE_MEMBER_READ_BYTES)
            except Exception:
                return None
            if not raw:
                return None
            return f"{name}:\n{raw.decode('utf-8', errors='replace')[:1000]}"

        ext = file_path.suffix.lower()

        try:
            if ext == '.zip':
                files = []
                with zipfile.ZipFile(file_path, 'r') as zf:
                    for info in zf.infolist():
                        if len(files) >= MAX_ARCHIVE_ENTRIES:
                            break
                        if info.is_dir():
                            continue
                        try:
                            with zf.open(info) as fh:
                                entry = member_text(info.filename, fh.read)
                        except Exception:
                            continue
                        if entry:
                            files.append(entry)
                full_content = '\n\n'.join(files)
                return full_content, self._get_preview(full_content)

            if ext == '.tar' or str(file_path).endswith('.tar.gz'):
                mode = 'r:gz' if str(file_path).endswith('.tar.gz') else 'r'
                files = []
                with tarfile.open(file_path, mode) as tf:
                    for member in tf:
                        if len(files) >= MAX_ARCHIVE_ENTRIES:
                            break
                        if not member.isfile():
                            continue
                        try:
                            fh = tf.extractfile(member)
                        except Exception:
                            continue
                        if fh is None:
                            continue
                        try:
                            entry = member_text(member.name, fh.read)
                        finally:
                            fh.close()
                        if entry:
                            files.append(entry)
                full_content = '\n\n'.join(files)
                return full_content, self._get_preview(full_content)

            if ext == '.7z':
                try:
                    import py7zr
                except ImportError:
                    return None, None
                files = []
                try:
                    with py7zr.SevenZipFile(file_path, mode='r') as z:
                        entries = z.list()
                        sizes = [entry.uncompressed or 0 for entry in entries]
                        if (len(entries) > MAX_DOCUMENT_ZIP_MEMBERS
                                or any(size < 0 or size > MAX_DOCUMENT_MEMBER_BYTES for size in sizes)
                                or sum(sizes) > MAX_DOCUMENT_ZIP_BYTES):
                            raise ValueError('7z expansion/member budget exceeded')
                        names = [entry.filename for entry in entries
                                 if not entry.is_directory
                                 and entry.filename.endswith(ARCHIVE_TEXT_EXTS)][:MAX_ARCHIVE_ENTRIES]
                        if not names:
                            return None, None
                        try:
                            from py7zr.io import Py7zIO, WriterFactory
                        except ImportError:
                            # py7zr 0.20 has read(), but no callback API. Its
                            # buffers remain inside the resource-limited worker;
                            # check actual lengths before retaining any prefix.
                            streams = z.read(names)
                            try:
                                if (len(streams) > MAX_ARCHIVE_ENTRIES
                                        or any(name not in names for name in streams)):
                                    raise ValueError('7z unexpected output member')
                                expanded = 0
                                for name, fh in streams.items():
                                    size = fh.seek(0, 2)
                                    expanded += size
                                    if (size > MAX_DOCUMENT_MEMBER_BYTES
                                            or expanded > MAX_DOCUMENT_ZIP_BYTES):
                                        raise ValueError('7z actual expansion budget exceeded')
                                    fh.seek(0)
                                    entry = member_text(name, fh.read)
                                    if entry:
                                        files.append(entry)
                            finally:
                                for fh in streams.values():
                                    fh.close()
                        else:
                            import io

                            class BoundedMember(Py7zIO):
                                def __init__(self, factory):
                                    self.factory = factory
                                    self.buffer = io.BytesIO()
                                    self.expanded = 0

                                def write(self, data):
                                    self.expanded += len(data)
                                    self.factory.expanded += len(data)
                                    if (self.expanded > MAX_DOCUMENT_MEMBER_BYTES
                                            or self.factory.expanded > MAX_DOCUMENT_ZIP_BYTES):
                                        raise ValueError('7z actual expansion budget exceeded')
                                    room = min(ARCHIVE_MEMBER_READ_BYTES - self.size(),
                                               self.factory.remaining)
                                    retained = data[:max(0, room)]
                                    self.buffer.seek(0, 2)
                                    self.buffer.write(retained)
                                    self.factory.remaining -= len(retained)
                                    return len(data)  # acknowledge discarded suffix

                                def read(self, size=None):
                                    return self.buffer.read(size)

                                def seek(self, offset, whence=0):
                                    # Even a sparse seek must never grow storage.
                                    return self.buffer.seek(offset, whence)

                                def flush(self):
                                    pass

                                def size(self):
                                    return len(self.buffer.getbuffer())

                            class BoundedFactory(WriterFactory):
                                def __init__(self):
                                    self.products = {}
                                    self.expanded = 0
                                    self.remaining = MAX_ARCHIVE_ENTRIES * ARCHIVE_MEMBER_READ_BYTES

                                def create(self, filename):
                                    if (filename not in names or filename in self.products
                                            or len(self.products) >= MAX_ARCHIVE_ENTRIES):
                                        raise ValueError('7z unexpected/duplicate output member')
                                    product = BoundedMember(self)
                                    self.products[filename] = product
                                    return product

                            factory = BoundedFactory()
                            # Factory callbacks receive bytes; archive names are
                            # NEVER materialized as filesystem paths.
                            z.extract(targets=names, factory=factory)
                            for name, product in factory.products.items():
                                product.seek(0)
                                entry = member_text(name, product.read)
                                if entry:
                                    files.append(entry)
                except Exception:
                    return None, None
                full_content = '\n\n'.join(files)
                return full_content, self._get_preview(full_content)

        except Exception:
            pass

        return None, None

    def categorize_file(self, file_path: Path) -> str:
        """Categorize a file based on its extension."""
        ext = file_path.suffix.lower()
        
        for category, extensions in self.FILE_CATEGORIES.items():
            if ext in extensions:
                return category
        return 'other'
    
    def get_file_type_display(self, file_path: Path) -> str:
        """Get a display-friendly file type name."""
        ext = file_path.suffix.lower() or 'no extension'
        category = self.categorize_file(file_path)
        
        category_names = {
            'document': 'Document',
            'image': 'Image',
            'video': 'Video',
            'audio': 'Audio',
            'archive': 'Archive',
            'code': 'Code',
            'data': 'Data',
            'other': 'Other'
        }
        
        return f"{category_names.get(category, 'Other')} ({ext})"
