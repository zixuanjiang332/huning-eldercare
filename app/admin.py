"""Read-only administrator diagnostics over the existing companion evidence."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi import Request

from app import local_memory, storage
from app.companion import CompanionSessionNotFound


def local_request_allowed(request: Request | None, *, require_marker: bool = True) -> bool:
    """Trust the socket peer, never forwarded headers; the marker forces CORS preflight."""
    if request is None or request.client is None:
        return False
    try:
        if not ip_address(request.client.host).is_loopback:
            return False
        hosts = request.headers.getlist("host")
        if len(hosts) != 1:
            return False
        host = urlsplit("http://" + hosts[0])
        if (host.hostname not in ("127.0.0.1", "localhost", "::1") or host.username
                or host.password or host.path or host.query or host.fragment):
            return False
        port = host.port or (443 if request.url.scheme == "https" else 80)
        allowed_sites = (None, "same-origin") if require_marker else (None, "same-origin", "none")
        if request.headers.get("sec-fetch-site") not in allowed_sites:
            return False
        if require_marker and request.headers.getlist("x-huning-local") != ["1"]:
            return False
        origins = request.headers.getlist("origin")
        if origins:
            if len(origins) != 1:
                return False
            origin = urlsplit(origins[0])
            if (origin.scheme != request.url.scheme or origin.hostname != host.hostname
                    or (origin.port or (443 if origin.scheme == "https" else 80)) != port
                    or origin.username or origin.password or origin.path or origin.query or origin.fragment):
                return False
        return True
    except ValueError:
        return False


def session_context(db_path: Path, session_id: str) -> dict:
    """A current safe overview, never a reconstructed historical model prompt."""
    with closing(storage.connect(db_path, readonly=True)) as connection:
        connection.execute("BEGIN")
        session = connection.execute(
            "SELECT summary_cursor,context_floor FROM companion_sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        if session is None:
            raise CompanionSessionNotFound(session_id)
        last = connection.execute(
            """SELECT turn_id,turn_seq,status,route,generation_mode,prompt_tokens,
            completion_tokens,total_ms AS elapsed_ms FROM companion_turns
            WHERE session_id=? ORDER BY turn_seq DESC LIMIT 1""", (session_id,)
        ).fetchone()
        excluded = bool(last and (last["turn_seq"] <= session["context_floor"] or connection.execute(
            "SELECT 1 FROM companion_excluded_turns WHERE turn_id=?", (last["turn_id"],)
        ).fetchone()))
        memories = []
        if last and not excluded:
            memories = [dict(row) for row in connection.execute(
                """SELECT DISTINCT m.memory_id,m.content,m.category,m.status
                FROM companion_turn_context_refs r JOIN companion_memories m ON m.memory_id=r.memory_id
                WHERE r.turn_id=? AND m.status='active'
                AND (m.validity IN ('current','temporary') OR (m.validity='historical' AND m.category='event'))
                AND (m.expires_at IS NULL OR m.expires_at>?) ORDER BY m.memory_id LIMIT 101""",
                (last["turn_id"], datetime.now(timezone.utc).isoformat()),
            )]
        summary = local_memory.get_summary_from_connection(connection, session_id)
        return {
            "session_id": session_id, "snapshot_kind": "current_safe_overview",
            "summary": local_memory.render_summary(summary), "summary_cursor": session["summary_cursor"],
            "last_turn": dict(last) if last else None, "excluded": excluded,
            "memories": memories[:100], "memories_truncated": len(memories) > 100,
        }
