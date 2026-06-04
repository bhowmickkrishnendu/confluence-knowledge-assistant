"""
tests/test_api.py
Integration tests for the API endpoints using FastAPI's TestClient.
Run with: pytest tests/
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

os.environ.setdefault("CONFLUENCE_BASE_URL",   "http://test.example.com")
os.environ.setdefault("CONFLUENCE_USERNAME",   "user")
os.environ.setdefault("CONFLUENCE_PASSWORD",   "pass")
os.environ.setdefault("CONFLUENCE_SPACE_KEYS", "TEST")
os.environ.setdefault("GEMINI_API_KEY",        "fake-key")
os.environ.setdefault("CHROMA_DB_PATH",        "/tmp/test_chroma")

from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient
from app.api import router, set_shared_state
from fastapi import FastAPI

# Build a minimal test app
test_app = FastAPI()
test_app.include_router(router)


def test_health():
    client = TestClient(test_app)
    resp   = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_search_no_engine_returns_503():
    set_shared_state(rag_engine=None, vector_store=None)
    client = TestClient(test_app)
    resp   = client.post("/search", json={"question": "What is the VPN policy?"})
    assert resp.status_code == 503


def test_search_empty_index_returns_503():
    mock_vs = MagicMock()
    mock_vs.count.return_value = 0
    set_shared_state(rag_engine=MagicMock(), vector_store=mock_vs)
    client = TestClient(test_app)
    resp   = client.post("/search", json={"question": "What is the VPN policy?"})
    assert resp.status_code == 503


def test_search_returns_answer():
    mock_vs  = MagicMock()
    mock_vs.count.return_value = 100

    mock_rag = MagicMock()
    mock_rag.query.return_value = {
        "answer":             "Use Cisco AnyConnect for VPN access.",
        "sources":            [{"title": "VPN Policy", "url": "http://conf/1",
                                "space_key": "ITES", "score": 0.91}],
        "chunks_used":        2,
        "total_chunks_found": 2,
    }

    set_shared_state(rag_engine=mock_rag, vector_store=mock_vs)
    client = TestClient(test_app)
    resp   = client.post("/search", json={"question": "What is the VPN policy?"})

    assert resp.status_code == 200
    data = resp.json()
    assert "answer" in data
    assert len(data["sources"]) == 1
    assert data["sources"][0]["url"] == "http://conf/1"


def test_search_validates_short_question():
    set_shared_state(rag_engine=MagicMock(), vector_store=MagicMock())
    client = TestClient(test_app)
    resp   = client.post("/search", json={"question": "Hi"})   # too short (< 3 chars)
    assert resp.status_code == 422


if __name__ == "__main__":
    test_health()
    test_search_no_engine_returns_503()
    test_search_empty_index_returns_503()
    test_search_returns_answer()
    test_search_validates_short_question()
    print("All API tests passed.")
