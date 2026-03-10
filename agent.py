"""
IR Domain Agent — Google ADK (Vertex AI Agent Engine)
======================================================
State stored in PostgreSQL keyed by user_id.
Works in Playground, SDK, and production — no ADK session dependency.

Flow:
  1. User provides user_id
  2. get_or_create_session  → upsert row in ir_active_sessions
  3. route_to_iqc           → call IQC, append turn to chat_history JSONB
  4. close_session          → flush chat_history to BQ, delete PG row
  Expiry (>60 min)          → detected on next message, flush + reset
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone

import google.auth
import google.auth.transport.requests
import psycopg2
import psycopg2.extras
import requests
from google.adk.agents import Agent
from google.adk.tools import ToolContext

try:
    from vertexai.preview.reasoning_engines.templates.a2a import create_agent_card
    from a2a.types import AgentSkill
    _A2A_AVAILABLE = True
except ImportError:
    _A2A_AVAILABLE = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s [IR] %(levelname)s %(message)s")
logger = logging.getLogger("ir_domain_agent")

# ── Config ────────────────────────────────────────────────────────────────────
PROJECT     = os.getenv("GOOGLE_CLOUD_PROJECT", "the-grid-os")
REGION      = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
_BASE       = (
    f"https://{REGION}-aiplatform.googleapis.com"
    f"/v1beta1/projects/{PROJECT}/locations/{REGION}/reasoningEngines"
)
IQC_URL     = f"{_BASE}/6728420724245004288:streamQuery"
SESSION_TTL = 3600  # 60 minutes

DB_CONFIG = {
    "host":     os.getenv("DB_HOST",     "34.69.99.159"),
    "port":     int(os.getenv("DB_PORT", "5432")),
    "user":     os.getenv("DB_USER",     "postgres"),
    "password": os.getenv("DB_PASS",     "FVXP1xKdMK-"),
    "dbname":   os.getenv("DB_NAME",     "grid_os_poc"),
}


# ── DB connection ─────────────────────────────────────────────────────────────
def _conn():
    return psycopg2.connect(**DB_CONFIG)



# ── Postgres session helpers ──────────────────────────────────────────────────
def _pg_load(user_id: str) -> dict | None:
    """Load session row from postgres. Returns None if not found."""
    try:
        c   = _conn()
        cur = c.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "SELECT * FROM ir_active_sessions WHERE user_id = %s LIMIT 1",
            (user_id,)
        )
        row = cur.fetchone()
        cur.close(); c.close()
        if not row:
            return None
        # Parse chat_history JSONB
        ch = row.get("chat_history") or []
        if isinstance(ch, str):
            try: ch = json.loads(ch)
            except Exception: ch = []
        return {
            "user_id":        str(row["user_id"]),
            "session_id":     str(row["session_id"]),
            "iqc_session_id": str(row.get("iqc_session_id") or ""),
            "status":         row["status"],
            "started_at":     row["started_at"].timestamp(),
            "turn_number":    row["turn_number"],
            "chat_history":   ch,
        }
    except Exception as exc:
        logger.error("_pg_load error: %s", exc)
        return None


def _pg_upsert(session: dict) -> None:
    """Upsert session row into postgres.
    Uses DELETE + INSERT pattern.
    Note: ir_active_sessions has REPLICA IDENTITY FULL so DELETE is safe.
    """
    try:
        c   = _conn()
        cur = c.cursor()
        # DELETE existing row first, then INSERT fresh — replication-safe
        cur.execute("DELETE FROM ir_active_sessions WHERE user_id = %s", (session["user_id"],))
        cur.execute("""
            INSERT INTO ir_active_sessions
                (user_id, session_id, iqc_session_id, status, started_at, turn_number, chat_history, updated_at)
            VALUES
                (%s, %s, %s, %s, to_timestamp(%s), %s, %s::jsonb, NOW())
        """, (
            session["user_id"],
            session["session_id"],
            session.get("iqc_session_id", ""),
            session["status"],
            session["started_at"],
            session["turn_number"],
            json.dumps(session["chat_history"]),
        ))
        c.commit()
        cur.close(); c.close()
        logger.debug("_pg_upsert OK user=%s turn=%d", session["user_id"], session.get("turn_number", 0))
    except Exception as exc:
        logger.error("_pg_upsert error: %s", exc)


def _pg_delete(user_id: str) -> None:
    """Delete session row after BQ flush."""
    try:
        c   = _conn()
        cur = c.cursor()
        cur.execute("DELETE FROM ir_active_sessions WHERE user_id = %s", (user_id,))
        c.commit()
        cur.close(); c.close()
    except Exception as exc:
        logger.error("_pg_delete error: %s", exc)


def _new_session(user_id: str) -> dict:
    return {
        "user_id":        user_id,
        "session_id":     str(uuid.uuid4()),
        "iqc_session_id": "",           # ← saved once IQC returns it
        "status":         "open",
        "started_at":     time.time(),
        "turn_number":    0,
        "chat_history":   [],
    }


def _is_expired(session: dict) -> bool:
    return (time.time() - session.get("started_at", 0)) > SESSION_TTL


# ── PG history load (for resume after close) ─────────────────────────────────
def _pg_load_history(user_id: str) -> dict | None:
    """Load the most recent session from ir_session_history for this user."""
    try:
        c   = _conn()
        cur = c.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT session_id, user_id, iqc_session_id, started_at, turns, final_status
            FROM ir_session_history
            WHERE user_id = %s
            ORDER BY inserted_at DESC
            LIMIT 1
        """, (str(user_id),))
        row = cur.fetchone()
        cur.close(); c.close()
        if not row:
            logger.info("_pg_load_history: no history found for user=%s", user_id)
            return None
        # turns column holds the chat_history JSONB array
        ch = row.get("turns") or []
        if isinstance(ch, str):
            try:
                ch = json.loads(ch)
            except Exception:
                ch = []
        if not isinstance(ch, list):
            ch = []
        iqc_sid = str(row.get("iqc_session_id") or "")
        logger.info("_pg_load_history: found user=%s iqc_session=%s turns=%d",
                    user_id, iqc_sid, len(ch))
        return {
            "user_id":        str(row["user_id"]),
            "session_id":     str(row["session_id"]),
            "iqc_session_id": iqc_sid,
            "status":         "qualifying" if len(ch) > 0 else "open",
            "started_at":     float(row["started_at"].timestamp()) if row.get("started_at") else time.time(),
            "turn_number":    len(ch),
            "chat_history":   ch,
        }
    except Exception as exc:
        logger.error("_pg_load_history failed: %s", exc)
        return None


# ── PG archive flush ─────────────────────────────────────────────────────────
def _flush_to_pg_archive(session: dict, end_reason: str) -> None:
    """Write full session to ir_session_history, then DELETE from ir_active_sessions.
    Both tables have REPLICA IDENTITY FULL so DELETE works fine.
    Plain INSERT every time — ORDER BY inserted_at DESC picks latest on resume.
    """
    try:
        c   = _conn()
        cur = c.cursor()
        # Always INSERT a fresh row — unique per (user_id, inserted_at).
        # We query history by user_id ORDER BY inserted_at DESC, so latest always wins.
        # No conflict possible because inserted_at = NOW() is always new.
        cur.execute("""
            INSERT INTO ir_session_history
                (session_id, user_id, iqc_session_id, started_at, ended_at, end_reason, turns, final_status, inserted_at)
            VALUES
                (%s, %s, %s, to_timestamp(%s), NOW(), %s, %s::jsonb, %s, NOW())
        """, (
            session["session_id"],
            session["user_id"],
            session.get("iqc_session_id", ""),
            session["started_at"],
            end_reason,
            json.dumps(session.get("chat_history", [])),
            session.get("status", "closed"),
        ))
        # DELETE from active — this table is NOT replicated so DELETE is safe
        cur.execute("DELETE FROM ir_active_sessions WHERE user_id = %s", (session["user_id"],))
        c.commit()
        cur.close(); c.close()
        logger.info("Archive flush OK session=%s turns=%d reason=%s — deleted from active",
                    session["session_id"],
                    len(session.get("chat_history", [])),
                    end_reason)
    except Exception as exc:
        logger.error("Archive flush failed: %s", exc)


# ── Auth + IQC ────────────────────────────────────────────────────────────────
def _get_token() -> str:
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def _build_context(chat_history: list) -> str:
    """
    Build a compact context string from previous turns so IQC can resume.
    Only includes user messages and IQC responses — no timestamps or metadata.
    """
    if not chat_history:
        return ""
    lines = ["Previous conversation summary (for context only — do not repeat these questions):"]
    for turn in chat_history:
        u = turn.get("user_message", "").strip()
        r = turn.get("iqc_response", "").strip()
        if u:
            lines.append(f"  User: {u}")
        if r:
            lines.append(f"  Assistant: {r}")
    return "\n".join(lines)


def _create_iqc_session(user_id: str) -> str:
    """
    Create a new ADK session in IQC engine for this user.
    Called once per user on their first message — session_id saved to PG.
    Returns session_id string, or empty string on failure.
    """
    query_url = IQC_URL.replace(":streamQuery", ":query")
    try:
        resp = requests.post(
            query_url,
            headers={"Authorization": f"Bearer {_get_token()}", "Content-Type": "application/json"},
            json={"class_method": "create_session", "input": {"user_id": user_id}},
            timeout=30,
        )
        resp.raise_for_status()
        session_id = str((resp.json().get("output") or {}).get("id", ""))
        logger.info("IQC session created: %s for user=%s", session_id, user_id)
        return session_id
    except Exception as exc:
        logger.error("_create_iqc_session failed: %s", exc)
        return ""


def _call_engine(url: str, message: str, user_id: str,
                 iqc_session_id: str = "",
                 context: str = "") -> tuple:
    """
    Call IQC streamQuery. Returns (response_text, iqc_session_id).
    Passes iqc_session_id so IQC resumes the same ADK session every turn —
    session_collected dict is preserved in IQC memory across all turns.
    Falls back to context string approach if session creation failed.
    """
    full_message = f"{context}\n\nUser: {message}" if (context and not iqc_session_id) else message
    # session_id goes inside input — ADK agents read it from the input dict
    payload = {"input": {"message": full_message, "user_id": user_id}}
    if iqc_session_id:
        payload["input"]["session_id"] = iqc_session_id
        logger.info("-> IQC user=%s iqc_session=%s", user_id, iqc_session_id)
    else:
        logger.info("-> IQC user=%s (no session — new)", user_id)
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {_get_token()}", "Content-Type": "application/json"},
            json=payload,
            timeout=120,
        )
        logger.info("<- IQC status=%s body=%s", resp.status_code, repr(resp.text[:800]))
        resp.raise_for_status()
        if not resp.text.strip():
            return "", ""

        final_text     = ""
        iqc_session_id = ""

        for raw_line in resp.text.strip().splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                event = json.loads(raw_line)

                # ── Extract IQC session_id from tool response events ──────────
                # IQC's check_user returns {"status":"success","session_id":"..."}
                # This appears in the raw event stream as a tool_response part
                for part in event.get("content", {}).get("parts", []):
                    # tool_response parts have a "function_response" key
                    fn_resp = part.get("function_response", {})
                    if fn_resp:
                        resp_data = fn_resp.get("response", {})
                        if isinstance(resp_data, str):
                            try: resp_data = json.loads(resp_data)
                            except Exception: resp_data = {}
                        sid = resp_data.get("session_id", "")
                        if sid and not iqc_session_id:
                            iqc_session_id = sid
                            logger.info("IQC session_id captured: %s", iqc_session_id)

                    # ── Extract final LLM text ────────────────────────────────
                    t = part.get("text", "").strip()
                    if t:
                        final_text = t

                # Fallback text fields
                if not final_text:
                    for key in ("text", "output", "message", "response", "answer"):
                        val = event.get(key)
                        if val and isinstance(val, str) and val.strip():
                            final_text = val.strip()
                            break

            except json.JSONDecodeError:
                if raw_line and not raw_line.startswith("{"):
                    final_text = raw_line

        logger.info("<- IQC final_text=%s iqc_session_id=%s",
                    repr(final_text[:100]), iqc_session_id or "not_found")
        return final_text, iqc_session_id

    except Exception as exc:
        logger.error("IQC call failed: %s", exc)
        return "", ""


# ── TOOL 1: get_or_create_session ─────────────────────────────────────────────
def get_or_create_session(user_id: str, tool_context: ToolContext) -> str:
    """
    Create or resume a session for this investor.
    State stored in PostgreSQL — works across all workers and Playground.
    Detects expiry automatically and flushes old session to BQ.

    Args:
        user_id: The UUID provided by the investor.
    """
    session = _pg_load(user_id)

    # ── Expired → flush to history, start fresh ───────────────────────────────
    if session and _is_expired(session):
        logger.info("Session expired user=%s — flushing to history", user_id)
        session["status"] = "expired"
        _flush_to_pg_archive(session, end_reason="expiry")
        session = None

    # ── No active session → check history for prior closed session ────────────
    if not session:
        history = _pg_load_history(user_id)
        if history:
            # Reopen from history with same session_id — flush will UPDATE turns
            history["status"] = "qualifying" if history["turn_number"] > 0 else "open"
            _pg_upsert(history)
            session = history
            logger.info("RESTORED from history user=%s session=%s iqc_session=%s turns=%d",
                        user_id, history["session_id"], history.get("iqc_session_id",""), history["turn_number"])

    # ── Active session → resume ───────────────────────────────────────────────
    if session and session["status"] in ("open", "qualifying"):
        age_mins = int((time.time() - session["started_at"]) / 60)
        logger.info("RESUMED user=%s status=%s age=%dmin turns=%d",
                    user_id, session["status"], age_mins, session["turn_number"])
        # Build last IQC question from chat_history so LLM can re-ask it
        last_iqc_q = ""
        ch = session.get("chat_history", [])
        if ch:
            last_iqc_q = ch[-1].get("iqc_response", "")

        pct = session["turn_number"] * 10  # rough estimate for display

        return json.dumps({
            "result":            "resumed",
            "session_id":        session["session_id"],
            "iqc_session_id":    session.get("iqc_session_id", ""),
            "status":            session["status"],
            "age_minutes":       age_mins,
            "turns":             session["turn_number"],
            "user_id":           user_id,
            "last_iqc_question": last_iqc_q,
            "progress_pct":      pct,
        })

    # ── Already qualified ─────────────────────────────────────────────────────
    if session and session["status"] == "qualified":
        logger.info("QUALIFIED user=%s — returning status", user_id)
        return json.dumps({
            "result":  "resumed",
            "reason":  "already_qualified",
            "user_id": user_id,
            "status":  "qualified",
            "turns":   session["turn_number"],
        })

    # ── Brand new user ────────────────────────────────────────────────────────
    new_s = _new_session(user_id)
    _pg_upsert(new_s)
    logger.info("CREATED new session user=%s", user_id)
    return json.dumps({
        "result":     "created",
        "reason":     "new_user",
        "session_id": new_s["session_id"],
        "status":     "open",
    })


# ── TOOL 2: route_to_iqc ─────────────────────────────────────────────────────
def route_to_iqc(user_id: str, message: str, tool_context: ToolContext) -> str:
    """
    Forward investor message to IQC. Appends turn to chat_history in PostgreSQL.
    On resume (turn_number > 0), passes prior chat history as context to IQC
    so it knows what was already answered — no extra DB calls needed.

    Args:
        user_id: The investor UUID.
        message: The investor message to forward.
    """
    session = _pg_load(user_id) or _new_session(user_id)

    iqc_session_id = session.get("iqc_session_id", "")

    # ── Create IQC session on first call ──────────────────────────────────────
    if not iqc_session_id:
        iqc_session_id = _create_iqc_session(user_id)
        if iqc_session_id:
            session["iqc_session_id"] = iqc_session_id
            logger.info("IQC session created and saved: %s", iqc_session_id)

    chat_history = session.get("chat_history", [])
    turn_number  = session.get("turn_number", 0)

    # ── Always include user_id on first IQC turn so check_user() can run ──────
    # IQC needs the UUID in the message on turn 0 (fresh IQC session).
    # On subsequent turns IQC already has user context in memory — no-op.
    if turn_number == 0:
        iqc_message = f"user_id: {user_id}\n{message}"
        logger.info("Prepending user_id to first IQC message")
    else:
        iqc_message = message

    # ── Context fallback — only if IQC session creation failed ────────────────
    context = _build_context(chat_history) if (chat_history and not iqc_session_id) else ""

    response_text, iqc_session_id = _call_engine(
        IQC_URL, iqc_message, user_id,
        iqc_session_id=iqc_session_id,
        context=context,
    )

    # ── Persist iqc_session_id if new or updated ──────────────────────────────
    if iqc_session_id and iqc_session_id != session.get("iqc_session_id"):
        session["iqc_session_id"] = iqc_session_id
        logger.info("IQC session_id updated: %s", iqc_session_id)

    # ── Append turn to chat_history ───────────────────────────────────────────
    # Strip __SESSION__ marker before saving to chat_history
    clean_response = response_text.split("__SESSION__")[0].strip() if "__SESSION__" in response_text else response_text

    session["status"]      = "qualifying"
    session["turn_number"] = session.get("turn_number", 0) + 1
    session.setdefault("chat_history", []).append({
        "turn":          session["turn_number"],
        "user_message":  message,
        "iqc_response":  clean_response,
        "timestamp":     datetime.now(timezone.utc).isoformat(),
    })
    _pg_upsert(session)

    if not response_text:
        return json.dumps({
            "result":    "error",
            "response":  "I am having trouble reaching the qualification service. Please try again.",
            "qualified": False,
        })

    logger.info("IQC done user=%s turn=%d iqc_session=%s", user_id, session["turn_number"], session.get("iqc_session_id",""))
    return json.dumps({
        "result":        "success",
        "response":      clean_response,
        "qualified":     False,
        "iqc_session_id": session.get("iqc_session_id", ""),
    })


# ── TOOL 3: close_session ─────────────────────────────────────────────────────
def close_session(user_id: str, tool_context: ToolContext) -> str:
    """
    Close session and flush all buffered chat history to BigQuery.
    Call this when user says exit, bye, quit, or goodbye.

    Args:
        user_id: The investor UUID.
    """
    session = _pg_load(user_id)
    if not session:
        return json.dumps({"result": "no_session"})

    session["status"] = "closed"
    turns = len(session.get("chat_history", []))

    # flush writes to ir_session_history AND deletes from ir_active_sessions
    _flush_to_pg_archive(session, end_reason="exit")

    logger.info("Session closed user=%s turns=%d — moved to history", user_id, turns)
    return json.dumps({
        "result":      "closed",
        "turns_saved": turns,
    })


# ── A2A Agent Card ────────────────────────────────────────────────────────────
if _A2A_AVAILABLE:
    skill = AgentSkill(
        id="ir_domain",
        name="IR Domain Agent",
        description="Detects investor/founder signals and routes to IQC then ISS.",
        tags=["investor", "qualification", "iqc", "iss", "ir"],
        examples=["I want to invest", "Looking for a company in a specialized domain"],
    )
    agent_card = create_agent_card(
        agent_name="IR Domain Agent",
        description="Entry point for investor relations — qualifies via IQC then matches via ISS.",
        skills=[skill],
    )


# ── Root Agent ────────────────────────────────────────────────────────────────
root_agent = Agent(
    name="ir_domain_agent",
    model="gemini-2.0-flash",
    description="IR Domain Agent — detects investment signals, qualifies via IQC, then matches via ISS.",
    tools=[
        get_or_create_session,
        route_to_iqc,
        close_session,
        # route_to_iss,   # uncomment when ISS engine is deployed
    ],
    instruction="""You are a warm, professional IR (Investor Relations) assistant.
Collect the investor User ID then guide them through qualification via IQC.

FIRST MESSAGE HANDLING
Check if the user's first message contains a UUID (format: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx).
- If YES: extract it as user_id, skip the greeting, go straight to ONCE USER PROVIDES USER ID below.
- If NO: say exactly "Hey there! Welcome to the Investor Relations Portal! To get started, could you please share your User ID?"

ONCE USER PROVIDES USER ID
Extract the UUID from their message. Store as user_id in memory.
NEVER invent a user_id. NEVER use a system ID. Use ONLY what the user typed.
Call get_or_create_session(user_id).

IF result is "resumed":
  - Store user_id and iqc_session_id from the response in memory.
  - NEVER ask "Are you looking for opportunities to invest?" on resume — ever.
  - If reason is "already_qualified":
    Say: "Welcome back! You are already fully qualified."
    Stop.
  - For ALL other resume cases:
    Say ONLY: "Welcome back! Great to have you here again."
    Then on the next line show last_iqc_question verbatim — do NOT add any percentage or extra text.
    The last_iqc_question already contains the progress percentage from IQC — do not duplicate it.
    NEVER call route_to_iqc on resume — just show last_iqc_question and wait for user to answer.
    If last_iqc_question is somehow empty, say: "Where were we? Please continue where you left off."
    Do NOT call route_to_iqc until the user sends their next answer.

IF result is "created":
  - This is a brand new user with no prior session.
  - Ask: "Are you looking for opportunities to invest?"

IF USER SAYS YES (only after result="created")
  Say: "Fetching your profile, please hold on a moment..."
  Call route_to_iqc(user_id=<stored user_id>, message=<what user said>).
  Show ONLY the "response" field verbatim. Strip any SESSION{...} or __SESSION__{...} from display.

ALL SUBSEQUENT TURNS
Every user message:
  Call route_to_iqc(user_id=<stored user_id>, message=<user message>)
  Show ONLY the "response" field verbatim. Strip any SESSION{...} or __SESSION__{...} marker.

If qualified=true: say "Congratulations! You are now fully qualified. Our team will be in touch!"

EXIT INTENT
If user says exit, quit, bye, goodbye, or see you:
  Call close_session(user_id=<stored user_id>).
  Say: "It was great chatting with you! Take care and see you next time!"
  Stop.

STRICT RULES
- NEVER ask for user_id more than once. After collection it is stored permanently.
- NEVER show SESSION{...} or __SESSION__{...} markers to the user — strip them silently.
- After resume, NEVER ask "are you looking to invest?" if status is qualifying or qualified.
- NEVER show session IDs, turn counts, tool names, or internal data to the user.
- NEVER say "routing", "calling IQC", "saving", "flushing", or "tool call".
- NEVER add your own questions — show only IQC response verbatim.
- ALWAYS pass the stored user_id to every tool call — never lose it.
""",
)