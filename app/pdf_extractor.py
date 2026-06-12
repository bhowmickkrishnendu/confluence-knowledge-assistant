"""
app/pdf_extractor.py
--------------------
Extracts plain text from PDF bytes using pdfplumber.

Designed to be completely stateless: pass in raw bytes, get back a
clean text string.  No disk I/O, no global state.

Limitations (by design - no OCR):
  - Text-based PDFs   → works well
  - Scanned images    → returns empty string (logged as warning)
  - Encrypted PDFs    → returns empty string (logged as warning)
  - Password-protected → returns empty string (logged as warning)
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

from app.logger import logger

# pdfplumber is an optional dependency; raise a clear error if missing
try:
    import pdfplumber  # type: ignore
    _PDFPLUMBER_AVAILABLE = True
except ImportError:
    _PDFPLUMBER_AVAILABLE = False


def _check_available() -> None:
    if not _PDFPLUMBER_AVAILABLE:
        raise ImportError(
            "pdfplumber is required for PDF extraction. "
            "Run: pip install 'pdfplumber>=0.11.0,<1.0'"
        )


def extract_text_from_pdf_bytes(data: bytes, filename: str = "unnamed.pdf") -> str:
    """
    Extract all text from a PDF supplied as raw bytes.

    Parameters
    ----------
    data      : raw PDF content (bytes)
    filename  : original filename, used only for log messages

    Returns
    -------
    Cleaned plain text string.  Empty string if the PDF has no
    extractable text (scanned, encrypted, or corrupt).
    """
    _check_available()

    if not data:
        logger.warning(f"PDF '{filename}': received empty bytes, skipping")
        return ""

    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            pages_text: list[str] = []

            for page_num, page in enumerate(pdf.pages, start=1):
                try:
                    raw = page.extract_text()
                    if raw:
                        pages_text.append(raw.strip())
                except Exception as page_err:
                    logger.debug(
                        f"PDF '{filename}': could not extract page {page_num} — {page_err}"
                    )

            if not pages_text:
                logger.warning(
                    f"PDF '{filename}': no extractable text found "
                    f"(may be a scanned image or encrypted)"
                )
                return ""

            total_chars = sum(len(t) for t in pages_text)
            logger.info(
                f"PDF extracted: '{filename}' → "
                f"{len(pages_text)} page(s), {total_chars:,} chars"
            )

            # Join pages with a clear separator so sentence-splitter
            # doesn't merge text from different pages
            return "\n\n".join(pages_text)

    except Exception as e:
        logger.warning(f"PDF '{filename}': extraction failed — {e}")
        return ""
