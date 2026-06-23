"""
app/rag_engine.py
-----------------
The RAG (Retrieval-Augmented Generation) engine.

Flow for every user query:
  1. Embed the query  ->  find top-K most relevant chunks (VectorStore.search)
  2. Build a prompt that includes the chunks as context
  3. Call Gemini API  ->  get a grounded answer
  4. Return the answer + the source Confluence pages used

Why RAG instead of just asking Gemini?
  - Gemini doesn't know your internal ITES docs
  - RAG grounds Gemini's answer in YOUR actual documentation
  - You get source URLs back  ->  users can verify and navigate
  - Reduces hallucination: Gemini is told to only use the provided context
"""

import json
import re
import copy
from typing import List, Dict, Any, Optional
from google import genai
from google.genai import types

from app.config import settings
from app.vector_store import VectorStore
from app.logger import logger


# -- PROMPT TEMPLATES ----------------------------------------------------------

SYSTEM_INSTRUCTION = """You are an expert assistant for an ITES (IT Enabled Services) company.
You answer employee questions using ONLY the internal documentation provided to you.

Rules you must follow:
1. Answer ONLY based on the provided Context sections. Do not use outside knowledge.
2. If the context does not contain enough information to answer the question, say so clearly.
3. Be concise and direct. Use bullet points for lists and steps.
4. Always mention which document(s) your answer is based on, using the titles provided.
5. Do not make up procedures, policies, or technical steps not in the context.
6. If the question is ambiguous, answer for the most likely ITES interpretation.
"""

def _build_prompt(
    query: str,
    hits: List[Dict[str, Any]],
    history: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Build the RAG prompt from retrieved chunks.
    Each chunk is labelled with its source title so Gemini can attribute.
    Recent conversation turns (if any) are included so follow-up questions
    like "what about for contractors?" resolve against the prior exchange.
    """
    context_sections = []
    for i, hit in enumerate(hits, 1):
        section = (
            f"--- Context {i} (from: \"{hit['title']}\", "
            f"Space: {hit['space_key']}, "
            f"Relevance: {hit['score']:.0%}) ---\n"
            f"{hit['text']}"
        )
        context_sections.append(section)

    context_block = "\n\n".join(context_sections)

    history_block = ""
    if history:
        turns = []
        for m in history:
            speaker = "User" if m.get("role") == "user" else "Assistant"
            turns.append(f"{speaker}: {m.get('content', '')}")
        history_block = (
            "Recent conversation (for context on follow-up questions only; "
            "do not treat as documentation):\n"
            + "\n".join(turns)
            + "\n\n"
        )

    return f"""Using ONLY the context sections below, answer the question.
If the answer is not in the context, say "I could not find this in the documentation."

{history_block}{context_block}

---
Question: {query}
Answer:"""


SENSITIVE_LABELS = r'(password|pwd|passphrase|secret(?:\s*key)?|token|access\s*key|api\s*key|private\s*key|mfa|otp|one[-\s]*time\s*password)'


def _mask_sensitive_in_text(text: str) -> (str, bool):
    """Redact likely sensitive values (passwords, tokens, keys) from text.

    Returns a tuple of (redacted_text, found_flag).
    """
    if not settings.mask_sensitive_info:
        return text, False

    if not text:
        return text, False

    masked = text
    found = False

    # 1) Labels followed by a value (e.g. "password: Ts1G1nComT@" or "password is `Ts1G1nComT@`")
    pattern_label_value = re.compile(
        rf'(?P<label>{SENSITIVE_LABELS})\s*(?:[:\-–—]|\s+is\s+)\s*(?P<val>(`[^`]+`|\*\*[^*]+\*\*|"[^"]+"|\'[^\']+\'|\S+))',
        re.I,
    )

    def _repl_label(m: re.Match) -> str:
        nonlocal found
        found = True
        return f"{m.group('label')}: *****"

    masked = pattern_label_value.sub(_repl_label, masked)

    # 2) Backtick-enclosed tokens that look like secrets
    def _mask_backtick(m: re.Match) -> str:
        nonlocal found
        inner = m.group(1)
        if len(inner) >= 6 and (re.search(r'\d', inner) or re.search(r'[A-Za-z]', inner)):
            found = True
            return '`*****`'
        return m.group(0)

    masked = re.sub(r'`([^`]+)`', _mask_backtick, masked)

    # 3) Long-looking base64 or hex tokens
    def _mask_long_token(m: re.Match) -> str:
        nonlocal found
        found = True
        return '*****'

    masked = re.sub(r'\b[A-Za-z0-9+/]{20,}={0,2}\b', _mask_long_token, masked)
    masked = re.sub(r'\b[a-fA-F0-9]{20,}\b', _mask_long_token, masked)

    return masked, found


# -- RAG ENGINE ----------------------------------------------------------------

class RAGEngine:
    """
    Orchestrates retrieval + generation.
    One instance is created at startup and reused for all requests.
    """

    MIN_SCORE_THRESHOLD = 0.25   # chunks below this are likely irrelevant

    def __init__(self, vector_store: VectorStore):
        self._vs = vector_store

        # Configure Gemini using the current google.genai SDK
        self._client = genai.Client(api_key=settings.gemini_api_key)
        self._model_name = "gemini-3.5-flash"
        self._generate_config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
        )
        logger.info(f"RAG engine initialised with Gemini model: {self._model_name}")

    def query(
        self,
        question:    str,
        top_k:       int = None,
        space_key:   Optional[str] = None,
        min_score:   float = None,
        history:     Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Main query method.

        Parameters
        ----------
        question  : the user's natural-language question
        top_k     : max chunks to retrieve (defaults to config value)
        space_key : restrict search to one Confluence space (optional)
        min_score : discard chunks below this relevance score (0 - 1)

        Returns
        -------
        {
          "answer":  str,
          "sources": [{ "title", "url", "space_key", "score" }, ...],
          "chunks_used": int,
          "total_chunks_found": int,
        }
        """
        if not question.strip():
            return {
                "answer": "Please provide a question.",
                "sources": [],
                "chunks_used": 0,
                "total_chunks_found": 0,
            }

        threshold = min_score if min_score is not None else self.MIN_SCORE_THRESHOLD

        # -- STEP 1: Retrieve relevant chunks ----------------------------------
        k = top_k or settings.top_k_results
        hits = self._vs.search(question, top_k=k, space_key=space_key)

        # Filter by relevance threshold. Keep strong keyword matches even if
        # their semantic similarity is below the threshold - that exact-term
        # recall is the whole point of hybrid search.
        hits = [h for h in hits if h["score"] >= threshold or h.get("keyword_match")]

        if not hits:
            return {
                "answer": (
                    "I could not find relevant information in the documentation "
                    "for your question. Please try rephrasing, or check if the "
                    "relevant Confluence space has been indexed."
                ),
                "sources": [],
                "chunks_used": 0,
                "total_chunks_found": 0,
            }

        # -- STEP 2: Build prompt ----------------------------------------------
        # Redact sensitive values from the hit texts so they are not sent to Gemini
        redacted_hits = copy.deepcopy(hits)
        found_in_context = False
        for h in redacted_hits:
            text = h.get("text") or ""
            masked_text, found = _mask_sensitive_in_text(text)
            h["text"] = masked_text
            if found:
                found_in_context = True

        prompt = _build_prompt(question, redacted_hits, history=history)

        # -- STEP 3: Call Gemini -----------------------------------------------
        try:
            response = self._client.models.generate_content(
                model=self._model_name,
                contents=prompt,
                config=self._generate_config,
            )
            answer = response.text.strip()
        except Exception as e:
            logger.error(f"Gemini API error: {e}")
            answer = (
                "I encountered an error generating the answer. "
                "The relevant documentation was found  -  please see the sources below."
            )

        # Mask any sensitive values that might have been returned in the answer
        answer, found_in_answer = _mask_sensitive_in_text(answer)
        found_any_sensitive = found_in_context or found_in_answer

        # -- STEP 4: Deduplicate sources (same page may have multiple chunks) --
        seen_pages = {}
        for hit in hits:
            pid = hit["page_id"]
            if pid not in seen_pages or hit["score"] > seen_pages[pid]["score"]:
                seen_pages[pid] = {
                    "title":     hit["title"],
                    "url":       hit["url"],
                    "space_key": hit["space_key"],
                    "score":     round(hit["score"], 4),
                }

        sources = sorted(seen_pages.values(), key=lambda x: x["score"], reverse=True)
        # If the model explicitly states it could not find info, don't return any sources
        import re
        not_found_pattern = re.compile(r"could not find|not in the documentation", re.I)
        if not_found_pattern.search(answer):
            return {
                "answer":             answer,
                "sources":            [],
                "chunks_used":        0,
                "total_chunks_found": 0,
            }

        # If we detected/masked any sensitive values, append a short notice
        if found_any_sensitive:
            caution = (
                "\n\n[Security Notice] Sensitive information (passwords, tokens, or keys) was detected "
                "and has been masked for safety. You can check the sources listed below for details."
            )
            answer = answer + caution

        return {
            "answer":              answer,
            "sources":             sources,
            "chunks_used":         len(hits),
            "total_chunks_found":  len(hits),
        }
