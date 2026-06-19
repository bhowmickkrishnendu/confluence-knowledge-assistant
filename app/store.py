"""
app/store.py
------------
Supabase (Postgres) data-access layer for the features layered on top of the
core RAG engine:

  - Conversation memory : conversations + messages tables
  - Feedback loop       : feedback table (up/down ratings + corrections)
  - Query analytics     : query_logs table + aggregation helpers

Every function degrades gracefully: if Supabase isn't configured the helpers
return None / empty results and log a warning, so the API keeps working (just
without persistence). All writes use the service-role client.
"""

from typing import Optional, List, Dict, Any
from datetime import datetime, timezone, timedelta

from app.supabase_client import get_supabase
from app.logger import logger

# Cap on rows pulled for in-process analytics aggregation. Large enough for this
# project's scale; if exceeded, results are based on the most recent rows.
_ANALYTICS_ROW_CAP = 10000


def is_enabled() -> bool:
    """True if Supabase persistence is available."""
    return get_supabase() is not None


# -- CONVERSATION MEMORY -------------------------------------------------------

def create_conversation(user_id: Optional[str], title: Optional[str] = None) -> Optional[str]:
    """Create a conversation and return its id (or None if unavailable)."""
    sb = get_supabase()
    if sb is None:
        return None
    try:
        row = {"user_id": user_id, "title": (title or "")[:120] or None}
        res = sb.table("conversations").insert(row).execute()
        return res.data[0]["id"] if res.data else None
    except Exception as e:
        logger.warning(f"create_conversation failed: {e}")
        return None


def add_message(
    conversation_id: Optional[str],
    role: str,
    content: str,
    sources: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Append a message to a conversation and return its id."""
    sb = get_supabase()
    if sb is None or conversation_id is None:
        return None
    try:
        row: Dict[str, Any] = {
            "conversation_id": conversation_id,
            "role":            role,
            "content":         content,
        }
        if sources is not None:
            row["sources"] = sources
        res = sb.table("messages").insert(row).execute()
        return res.data[0]["id"] if res.data else None
    except Exception as e:
        logger.warning(f"add_message failed: {e}")
        return None


def get_recent_messages(conversation_id: Optional[str], limit: int) -> List[Dict[str, Any]]:
    """Return the last `limit` messages in chronological order."""
    sb = get_supabase()
    if sb is None or conversation_id is None or limit <= 0:
        return []
    try:
        res = (
            sb.table("messages")
            .select("role,content,created_at")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return list(reversed(res.data or []))
    except Exception as e:
        logger.warning(f"get_recent_messages failed: {e}")
        return []


def list_conversations(user_id: Optional[str], limit: int = 50) -> List[Dict[str, Any]]:
    """List a user's conversations, most recent first."""
    sb = get_supabase()
    if sb is None:
        return []
    try:
        q = sb.table("conversations").select("id,title,created_at").order("created_at", desc=True).limit(limit)
        if user_id is not None:
            q = q.eq("user_id", user_id)
        res = q.execute()
        return res.data or []
    except Exception as e:
        logger.warning(f"list_conversations failed: {e}")
        return []


def get_conversation(conversation_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Return a conversation's full message list (chronological)."""
    sb = get_supabase()
    if sb is None:
        return {"conversation_id": conversation_id, "messages": []}
    try:
        res = (
            sb.table("messages")
            .select("id,role,content,sources,created_at")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=False)
            .execute()
        )
        return {"conversation_id": conversation_id, "messages": res.data or []}
    except Exception as e:
        logger.warning(f"get_conversation failed: {e}")
        return {"conversation_id": conversation_id, "messages": []}


# -- FEEDBACK LOOP -------------------------------------------------------------

def add_feedback(
    message_id: str,
    user_id: Optional[str],
    rating: str,
    correction: Optional[str] = None,
) -> Optional[str]:
    """Record a thumbs up/down (and optional correction) for an answer."""
    sb = get_supabase()
    if sb is None:
        return None
    try:
        row = {
            "message_id": message_id,
            "user_id":    user_id,
            "rating":     rating,
            "correction": correction,
        }
        res = sb.table("feedback").insert(row).execute()
        return res.data[0]["id"] if res.data else None
    except Exception as e:
        logger.warning(f"add_feedback failed: {e}")
        return None


# -- QUERY LOGGING -------------------------------------------------------------

def log_query(
    user_id: Optional[str],
    question: str,
    answered: bool,
    chunks_used: int,
    total_chunks_found: int,
    top_score: float,
    space_key: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> None:
    """Record a search for analytics. Best-effort; never raises."""
    sb = get_supabase()
    if sb is None:
        return
    try:
        sb.table("query_logs").insert({
            "user_id":            user_id,
            "conversation_id":    conversation_id,
            "question":           question,
            "answered":           bool(answered),
            "chunks_used":        chunks_used,
            "total_chunks_found": total_chunks_found,
            "top_score":          float(top_score),
            "space_key":          space_key,
        }).execute()
    except Exception as e:
        logger.warning(f"log_query failed: {e}")


# -- ANALYTICS -----------------------------------------------------------------

def _recent_query_logs(days: int) -> List[Dict[str, Any]]:
    sb = get_supabase()
    if sb is None:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        res = (
            sb.table("query_logs")
            .select("question,answered,top_score,space_key,created_at")
            .gte("created_at", since)
            .order("created_at", desc=True)
            .limit(_ANALYTICS_ROW_CAP)
            .execute()
        )
        return res.data or []
    except Exception as e:
        logger.warning(f"_recent_query_logs failed: {e}")
        return []


def _group_questions(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Group rows by normalized question text with answered/failed tallies."""
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        q = (r.get("question") or "").strip()
        key = q.lower()
        if not key:
            continue
        g = groups.get(key)
        if g is None:
            g = {"question": q, "count": 0, "answered": 0, "failed": 0}
            groups[key] = g
        g["count"] += 1
        if r.get("answered"):
            g["answered"] += 1
        else:
            g["failed"] += 1
    return groups


def analytics_summary(days: int = 30) -> Dict[str, Any]:
    """Overall totals and success rate over the window."""
    rows = _recent_query_logs(days)
    total = len(rows)
    answered = sum(1 for r in rows if r.get("answered"))
    return {
        "configured":     is_enabled(),
        "window_days":    days,
        "total_queries":  total,
        "answered":       answered,
        "failed":         total - answered,
        "success_rate":   round(answered / total, 4) if total else 0.0,
        "row_cap_hit":    total >= _ANALYTICS_ROW_CAP,
    }


def top_questions(days: int = 30, limit: int = 20) -> List[Dict[str, Any]]:
    """Most frequently asked questions (most-searched topics)."""
    groups = _group_questions(_recent_query_logs(days))
    return sorted(groups.values(), key=lambda g: g["count"], reverse=True)[:limit]


def failed_searches(days: int = 30, limit: int = 20) -> List[Dict[str, Any]]:
    """Questions ranked by how often they failed to return an answer."""
    groups = _group_questions(_recent_query_logs(days))
    failed = [g for g in groups.values() if g["failed"] > 0]
    return sorted(failed, key=lambda g: g["failed"], reverse=True)[:limit]


def missing_knowledge(days: int = 30, limit: int = 20) -> List[Dict[str, Any]]:
    """Knowledge gaps: questions asked but NEVER successfully answered."""
    groups = _group_questions(_recent_query_logs(days))
    gaps = [g for g in groups.values() if g["answered"] == 0 and g["count"] > 0]
    return sorted(gaps, key=lambda g: g["count"], reverse=True)[:limit]
