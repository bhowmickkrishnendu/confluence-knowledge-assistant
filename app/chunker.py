"""
app/chunker.py
--------------
Splits a Confluence page's plain text into overlapping chunks suitable
for embedding and retrieval.

Why chunk?
  Embedding models have token limits (typically 512 tokens). Splitting
  a long page into smaller, overlapping chunks ensures:
  1. Every chunk fits inside the embedding model's context window.
  2. Overlap means a sentence that spans a boundary isn't lost.
  3. Retrieval is more precise  -  you return the relevant section,
     not the entire page.
"""

from dataclasses import dataclass
from typing import List
from app.confluence_client import PageRecord
from app.config import settings


@dataclass
class Chunk:
    """One text chunk ready for embedding."""
    chunk_id:     str        # unique: "{page_id}_chunk_{n}" or "{page_id}_pdf_{att_id}_chunk_{n}"
    page_id:      str
    title:        str
    space_key:    str
    url:          str
    text:         str        # the actual text to embed
    last_modified: str
    chunk_index:  int        # position within the page / attachment
    total_chunks: int        # how many chunks this source was split into
    # New fields — optional so existing callers don't break
    source_type:          str = "page"             # "page" | "pdf_attachment"
    attachment_filename:  str = ""                 # e.g. "Python Crash Course.pdf"

    def to_metadata(self) -> dict:
        """Return metadata dict for ChromaDB storage."""
        return {
            "page_id":             self.page_id,
            "title":               self.title,
            "space_key":           self.space_key,
            "url":                 self.url,
            "last_modified":       self.last_modified,
            "chunk_index":         self.chunk_index,
            "total_chunks":        self.total_chunks,
            "source_type":         self.source_type,
            "attachment_filename": self.attachment_filename,
        }


class TextChunker:
    """
    Splits text into overlapping fixed-size character chunks.

    Strategy: sentence-aware splitting.
    We split on sentence boundaries (". ", "? ", "! ", "\n\n") so chunks
    don't cut mid-sentence. Then we grow chunks until we hit CHUNK_SIZE.
    """

    def __init__(
        self,
        chunk_size:    int = None,
        chunk_overlap: int = None,
    ):
        self.chunk_size    = chunk_size    or settings.chunk_size
        self.chunk_overlap = chunk_overlap or settings.chunk_overlap

    def _split_into_sentences(self, text: str) -> List[str]:
        """
        Split text on sentence boundaries and double newlines.
        Returns list of sentence strings.
        """
        import re
        # Split on ". ", "? ", "! ", "\n\n" keeping delimiters attached
        parts = re.split(r'(?<=[.?!])\s+|\n{2,}', text)
        return [p.strip() for p in parts if p.strip()]

    def chunk_page(self, page: "PageRecord") -> List[Chunk]:
        """
        Split a PageRecord into Chunk objects.

        Produces:
          1. Chunks from the page HTML body text
          2. Chunks from every PDF attachment on the page
             (page.pdf_attachments is populated by ConfluenceClient)

        Returns empty list if page text is too short to be useful.
        """
        result: List[Chunk] = []

        # -- 1. Page body chunks -----------------------------------------------
        text = page.plain_text.strip()
        if text:
            result.extend(self._chunk_text(
                text          = text,
                page_id       = page.page_id,
                title         = page.title,
                space_key     = page.space_key,
                url           = page.url,
                last_modified = page.last_modified,
                id_prefix     = f"{page.page_id}_chunk",
                source_type   = "page",
                attachment_filename = "",
            ))

        # -- 2. PDF attachment chunks ------------------------------------------
        for pdf in getattr(page, "pdf_attachments", []):
            pdf_text = pdf.get("text", "").strip()
            if not pdf_text:
                continue
            filename     = pdf.get("filename", "attachment.pdf")
            att_id       = pdf.get("attachment_id", "0")
            # Title visible to end-users in search results
            pdf_title    = f"{page.title} › {filename}"
            result.extend(self._chunk_text(
                text          = pdf_text,
                page_id       = page.page_id,
                title         = pdf_title,
                space_key     = page.space_key,
                url           = page.url,
                last_modified = page.last_modified,
                id_prefix     = f"{page.page_id}_pdf_{att_id}_chunk",
                source_type   = "pdf_attachment",
                attachment_filename = filename,
            ))

        return result

    def _chunk_text(
        self,
        text:               str,
        page_id:            str,
        title:              str,
        space_key:          str,
        url:                str,
        last_modified:      str,
        id_prefix:          str,
        source_type:        str = "page",
        attachment_filename: str = "",
    ) -> List[Chunk]:
        """
        Core splitting logic (shared by page body and PDF attachments).
        Returns a list of Chunk objects for the given text.
        """
        if not text:
            return []

        # If the text is short enough, return a single chunk
        if len(text) <= self.chunk_size:
            return [Chunk(
                chunk_id            = f"{id_prefix}_0",
                page_id             = page_id,
                title               = title,
                space_key           = space_key,
                url                 = url,
                text                = text,
                last_modified       = last_modified,
                chunk_index         = 0,
                total_chunks        = 1,
                source_type         = source_type,
                attachment_filename = attachment_filename,
            )]

        sentences   = self._split_into_sentences(text)
        chunks_text = []
        current     = ""

        for sentence in sentences:
            candidate = (current + " " + sentence).strip() if current else sentence

            if len(candidate) <= self.chunk_size:
                current = candidate
            else:
                if current:
                    chunks_text.append(current)
                overlap_text = current[-self.chunk_overlap:] if current else ""
                current = (overlap_text + " " + sentence).strip() if overlap_text else sentence

                # If a single sentence exceeds chunk_size, hard-split it
                while len(current) > self.chunk_size:
                    chunks_text.append(current[:self.chunk_size])
                    current = current[self.chunk_size - self.chunk_overlap:]

        if current:
            chunks_text.append(current)

        total = len(chunks_text)
        return [
            Chunk(
                chunk_id            = f"{id_prefix}_{i}",
                page_id             = page_id,
                title               = title,
                space_key           = space_key,
                url                 = url,
                text                = ct,
                last_modified       = last_modified,
                chunk_index         = i,
                total_chunks        = total,
                source_type         = source_type,
                attachment_filename = attachment_filename,
            )
            for i, ct in enumerate(chunks_text)
        ]

    def chunk_pages(self, pages: List[PageRecord]) -> List[Chunk]:
        """Chunk multiple pages."""
        result = []
        for page in pages:
            result.extend(self.chunk_page(page))
        return result
