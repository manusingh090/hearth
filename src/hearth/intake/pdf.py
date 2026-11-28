"""Text from PDF bills and statements (most real bills arrive as PDFs).

Text-based PDFs only: a scanned PDF (an image of a page) has no text layer and is
flagged for a person; OCR is not built in. Hidden-text tricks inside PDFs (white text,
text off the page) are not separated from visible text, a stated limit: the
instruction detector still scans everything that is extracted.
"""

from __future__ import annotations

import io
import logging

MAX_PAGES = 20
log = logging.getLogger(__name__)


def pdf_text(raw: bytes, max_pages: int = MAX_PAGES) -> tuple[str, list[str]]:
    """Return (text, notes). Never raises on a bad PDF: the notes say what went wrong."""
    notes: list[str] = []
    try:
        from pypdf import PdfReader

        logging.getLogger("pypdf").setLevel(logging.ERROR)
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return "", ["PDF is password-protected"]
        pages = list(reader.pages)
        if len(pages) > max_pages:
            notes.append(f"only the first {max_pages} of {len(pages)} pages were read")
        text = "\n\n".join((page.extract_text() or "").strip() for page in pages[:max_pages])
    except Exception as exc:  # a corrupt or unusual PDF is a document problem, not a crash
        return "", [f"PDF could not be read ({type(exc).__name__})"]
    if not text.strip():
        notes.append("PDF has no text layer (probably a scan); a person needs to read it")
    return text.strip(), notes
