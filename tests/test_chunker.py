"""
tests/test_chunker.py
Unit tests for the TextChunker. Run with: pytest tests/
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# Patch settings before importing chunker
os.environ.setdefault("CONFLUENCE_BASE_URL",   "http://test")
os.environ.setdefault("CONFLUENCE_USERNAME",   "user")
os.environ.setdefault("CONFLUENCE_PASSWORD",   "pass")
os.environ.setdefault("CONFLUENCE_SPACE_KEYS", "TEST")
os.environ.setdefault("GEMINI_API_KEY",        "fake")

from app.chunker import TextChunker
from app.confluence_client import PageRecord


def _make_page(text: str, page_id: str = "p1") -> PageRecord:
    return PageRecord(
        page_id       = page_id,
        title         = "Test Page",
        space_key     = "TEST",
        url           = "http://confluence/pages/p1",
        plain_text    = text,
        last_modified = "2026-01-01T00:00:00Z",
    )


def test_short_page_single_chunk():
    chunker = TextChunker(chunk_size=800, chunk_overlap=100)
    page    = _make_page("This is a short page.")
    chunks  = chunker.chunk_page(page)
    assert len(chunks) == 1
    assert chunks[0].text == "This is a short page."
    assert chunks[0].chunk_id == "p1_chunk_0"
    assert chunks[0].total_chunks == 1


def test_long_page_multiple_chunks():
    chunker   = TextChunker(chunk_size=100, chunk_overlap=20)
    long_text = "This is sentence number {}. " * 30
    long_text = " ".join(f"Sentence {i} is here for testing." for i in range(50))
    page      = _make_page(long_text)
    chunks    = chunker.chunk_page(page)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c.text) <= 150   # some slack for overlap


def test_empty_page_returns_no_chunks():
    chunker = TextChunker()
    page    = _make_page("")
    chunks  = chunker.chunk_page(page)
    assert chunks == []


def test_chunk_metadata():
    chunker = TextChunker(chunk_size=50, chunk_overlap=10)
    text    = " ".join(f"Word{i}" for i in range(100))
    page    = _make_page(text, page_id="p42")
    chunks  = chunker.chunk_page(page)
    for i, c in enumerate(chunks):
        assert c.page_id   == "p42"
        assert c.space_key == "TEST"
        assert c.chunk_index == i
        assert c.total_chunks == len(chunks)
        meta = c.to_metadata()
        assert "url" in meta
        assert "last_modified" in meta


if __name__ == "__main__":
    test_short_page_single_chunk()
    test_long_page_multiple_chunks()
    test_empty_page_returns_no_chunks()
    test_chunk_metadata()
    print("All tests passed.")
