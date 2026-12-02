"""Small positive parser fixtures, runnable as a plain script or under pytest."""

import importlib
from pathlib import Path
import tempfile

from content_extractor import ContentExtractor, MAX_CONTENT_CHARS


def _optional(module):
    try:
        return importlib.import_module(module)
    except ImportError:
        print(f'SKIP {module}: optional parser unavailable')
        return None


def _extract(extractor, path, token):
    content, preview = extractor.extract_content(path)
    assert content and token in content, f'{path.suffix}: expected {token!r}, got {content!r}'
    assert len(content) <= MAX_CONTENT_CHARS
    assert preview is not None and len(preview) <= 503
    return content


def _docx(root, extractor):
    package = _optional('docx')
    if package is None:
        return
    path = root / 'positive.docx'
    document = package.Document()
    document.add_heading('Harmless parser fixture', level=1)
    document.add_paragraph('parser docx token')
    document.save(path)
    _extract(extractor, path, 'parser docx token')
    print('PASS DOCX positive extraction')


def _pptx(root, extractor):
    package = _optional('pptx')
    if package is None:
        return
    from pptx.util import Inches
    path = root / 'positive.pptx'
    presentation = package.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    textbox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    textbox.text_frame.text = 'parser pptx token'
    presentation.save(path)
    _extract(extractor, path, 'parser pptx token')
    print('PASS PPTX positive extraction')


def _pdf(root, extractor):
    if _optional('PyPDF2') is None:
        return
    # A single text page using standard Helvetica. Offsets are computed rather
    # than hard-coded, so this is a well-formed tiny PDF without external tools.
    path = root / 'positive.pdf'
    stream = b'BT /F1 12 Tf 20 100 Td (parser pdf token) Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] '
        b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
    ]
    payload = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(payload))
        payload.extend(f'{number} 0 obj\n'.encode() + body + b'\nendobj\n')
    startxref = len(payload)
    payload.extend(f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode())
    for offset in offsets[1:]:
        payload.extend(f'{offset:010d} 00000 n \n'.encode())
    payload.extend(f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n'
                   f'startxref\n{startxref}\n%%EOF\n'.encode())
    path.write_bytes(payload)
    _extract(extractor, path, 'parser pdf token')
    print('PASS PDF positive extraction')


def _seven_zip(root, extractor):
    package = _optional('py7zr')
    if package is None:
        return
    path = root / 'positive.7z'
    with package.SevenZipFile(path, 'w') as archive:
        archive.writestr(b'parser sevenzip token', 'note.txt')
    content = _extract(extractor, path, 'parser sevenzip token')
    assert 'note.txt:' in content
    print('PASS 7z positive extraction')


def _markup(root, extractor):
    if _optional('bs4') is None:
        return
    for extension in ('.html', '.htm', '.xml'):
        path = root / ('positive' + extension)
        path.write_text(
            '<root><style>hidden_style_token</style>'
            '<script>hidden_script_token</script>'
            '<p data-private="hidden_attribute_token">parser markup token</p></root>',
            encoding='utf-8')
        content = _extract(extractor, path, 'parser markup token')
        assert 'hidden_style_token' not in content
        assert 'hidden_script_token' not in content
        assert 'hidden_attribute_token' not in content
    print('PASS HTML/HTM/XML positive extraction and source-noise stripping')


def run():
    failures = []
    with tempfile.TemporaryDirectory(prefix='verbosefc-format-tests-') as temporary:
        root = Path(temporary)
        extractor = ContentExtractor()
        for check in (_docx, _pptx, _pdf, _seven_zip, _markup):
            try:
                check(root, extractor)
            except Exception as exc:
                failures.append(f'{check.__name__}: {exc}')
                print(f'FAIL {check.__name__}: {exc}')
    assert not failures, '; '.join(failures)
    print('ALL AVAILABLE PARSER FORMAT TESTS PASSED')


def test_script():
    run()


if __name__ == '__main__':
    run()
