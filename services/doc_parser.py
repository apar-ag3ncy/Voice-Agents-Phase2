"""
doc_parser.py — Extract plain text from .txt / .pdf / .docx files.
"""

import logging

logger = logging.getLogger("doc_parser")


def parse(file_bytes: bytes, filename: str) -> str:
    """Return extracted text from the uploaded file."""
    ext = filename.lower().rsplit(".", 1)[-1]

    if ext == "txt":
        return _parse_txt(file_bytes)
    elif ext == "pdf":
        return _parse_pdf(file_bytes)
    elif ext in ("docx", "doc"):
        return _parse_docx(file_bytes)
    else:
        raise ValueError(f"Unsupported file type: .{ext}  (supported: txt, pdf, docx)")


def _parse_txt(data: bytes) -> str:
    for enc in ("utf-8", "latin-1", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def _parse_pdf(data: bytes) -> str:
    try:
        import pdfplumber
        from io import BytesIO

        pages = []
        with pdfplumber.open(BytesIO(data)) as pdf:
            for i, page in enumerate(pdf.pages):
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(text)
        result = "\n\n".join(pages)
        logger.info(f"PDF parsed: {len(pdf.pages)} pages, {len(result)} chars")
        return result
    except ImportError:
        raise ImportError("pdfplumber not installed — pip install pdfplumber")


def _parse_docx(data: bytes) -> str:
    try:
        import docx
        from io import BytesIO

        doc = docx.Document(BytesIO(data))
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        result = "\n\n".join(paragraphs)
        logger.info(f"DOCX parsed: {len(paragraphs)} paragraphs, {len(result)} chars")
        return result
    except ImportError:
        raise ImportError("python-docx not installed — pip install python-docx")
