# ============================================================
# ZENTHOR - MAIN.PY (v7.15) - FULL FILE
# Includes: email approval gate, SQLite watches + browser
#           notifications (no bell icon), session_id routing,
#           XSS-safe artifacts, bounded memory, CORS
# ============================================================

import asyncio
import base64
import inspect
import io
import json
import mimetypes
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from groq import Groq
from openai import OpenAI
import uvicorn

from config import (
    GROQ_API_KEY,
    OPENROUTER_API_KEY,
    MAX_AGENT_ACTIONS,
    PENDING_EMAIL_TTL_SECONDS,
    VISION_MODELS,
    VISION_TEMPERATURE,
    WHISPER_MODEL,
    FALLBACK_GROQ_MODEL,
    TITLE_TEMPERATURE,
    APPS_SCRIPT_URL,
    APPS_SCRIPT_TOKEN,
    DATA_DB_PATH,
)

from ai_brain import ask_ai, rag

# ============================================================
# DAILY USAGE LIMIT (IP-BASED, thread-safe)
# ============================================================

USAGE_FILE = "usage_stats.json"
_usage_lock = threading.Lock()


def load_usage():
    if os.path.exists(USAGE_FILE):
        try:
            with open(USAGE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_usage(usage):
    try:
        with open(USAGE_FILE, "w") as f:
            json.dump(usage, f)
    except Exception:
        pass


def get_today_key():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def check_and_increment_usage(client_ip: str, limit_type: str):
    with _usage_lock:
        today = get_today_key()
        usage = load_usage()
        user_key = f"{client_ip}_{today}"

        if user_key not in usage:
            usage[user_key] = {
                "questions": 0,
                "files": 0,
                "agent_actions": 0,
                "date": today,
            }

        if limit_type == "questions":
            max_limit = 25
            current = usage[user_key]["questions"]
            if current >= max_limit:
                return False, current, max_limit, "🙅‍♂️ You've reached the daily limit of 25 questions. It resets at 00:00 UTC. Please try again tomorrow."
            usage[user_key]["questions"] += 1
        elif limit_type == "agent_actions":
            max_limit = MAX_AGENT_ACTIONS
            current = usage[user_key].get("agent_actions", 0)
            if current >= max_limit:
                return False, current, max_limit, f"🤖 You've reached the daily limit of {max_limit} agent actions. It resets at 00:00 UTC. Please try again tomorrow."
            usage[user_key]["agent_actions"] = current + 1
        else:
            max_limit = 5
            current = usage[user_key]["files"]
            if current >= max_limit:
                return False, current, max_limit, "📄 You've reached the daily limit of 5 file uploads. It resets at 00:00 UTC. Please try again tomorrow."
            usage[user_key]["files"] += 1

        save_usage(usage)
        return True, current + 1, max_limit, None


# ============================================================
# APP & CLIENTS
# ============================================================

app = FastAPI(
    title="Zenthor",
    description="Zenthor - Global General-Purpose AI Assistant & Agent",
    version="7.15.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
openrouter_client = (
    OpenAI(base_url="https://openrouter.ai/api/v1", api_key=OPENROUTER_API_KEY)
    if OPENROUTER_API_KEY
    else None
)

TITLE_MODEL = FALLBACK_GROQ_MODEL or "openai/gpt-oss-20b"

MAX_CHAT_SESSIONS = 500
chat_sessions = OrderedDict()
pending_emails = {}
_pending_lock = threading.Lock()

_ASK_AI_HAS_USER_ID = "user_id" in inspect.signature(ask_ai).parameters


# ============================================================
# SQLITE WATCH & NOTIFICATION STORE
# ============================================================

WATCH_DB_PATH = Path(os.environ.get("DATA_DB_PATH", DATA_DB_PATH or "zenthor_data.db"))
_watch_db_lock = threading.Lock()


def _init_watch_and_notif_db():
    WATCH_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS watches (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    session_id TEXT DEFAULT '',
                    watch_type TEXT NOT NULL,
                    notify_email TEXT DEFAULT '',
                    config_json TEXT NOT NULL,
                    active INTEGER DEFAULT 1,
                    last_triggered_at REAL DEFAULT 0,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS watch_notifications (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    watch_id TEXT NOT NULL,
                    session_id TEXT DEFAULT '',
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    is_read INTEGER DEFAULT 0,
                    created_at REAL NOT NULL
                )
                """
            )
            w_cols = {r[1] for r in conn.execute("PRAGMA table_info(watches)").fetchall()}
            if "session_id" not in w_cols:
                conn.execute("ALTER TABLE watches ADD COLUMN session_id TEXT DEFAULT ''")
            n_cols = {r[1] for r in conn.execute("PRAGMA table_info(watch_notifications)").fetchall()}
            if "session_id" not in n_cols:
                conn.execute("ALTER TABLE watch_notifications ADD COLUMN session_id TEXT DEFAULT ''")
            conn.commit()
        finally:
            conn.close()


_init_watch_and_notif_db()


# ============================================================
# ARTIFACT STORAGE
# ============================================================

ARTIFACT_DIR = Path(tempfile.gettempdir()) / "zenthor_artifacts"
ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
ARTIFACT_TTL_SECONDS = 3600
_artifact_lock = threading.Lock()
_artifacts = {}


def _cleanup_artifacts():
    now = time.time()
    with _artifact_lock:
        expired = [
            fid for fid, meta in _artifacts.items()
            if now - meta.get("created_at", 0) > ARTIFACT_TTL_SECONDS
        ]
        for fid in expired:
            meta = _artifacts.pop(fid, None)
            if meta:
                try:
                    meta["path"].unlink(missing_ok=True)
                except Exception:
                    pass


def _safe_filename(name: str, default_ext: str) -> str:
    base = os.path.basename((name or "").strip()) or f"artifact{default_ext}"
    base = re.sub(r"[^A-Za-z0-9._\-]", "_", base)
    if "." not in base:
        base += default_ext
    return base[:100]


def create_artifact_tool(filename: str, content_type: str, content: str, base_url: str = ""):
    _cleanup_artifacts()

    content = str(content or "")
    if not content.strip():
        return {"status": "error", "message": "Artifact content is empty."}
    if len(content) > 250_000:
        return {"status": "error", "message": "Artifact content too large (max 250k chars)."}

    ct = (content_type or "").strip().lower().lstrip(".")
    ext_map = {
        "html": (".html", "text/html; charset=utf-8"),
        "csv": (".csv", "text/csv; charset=utf-8"),
        "svg": (".svg", "image/svg+xml; charset=utf-8"),
        "md": (".md", "text/markdown; charset=utf-8"),
        "markdown": (".md", "text/markdown; charset=utf-8"),
        "json": (".json", "application/json; charset=utf-8"),
        "txt": (".txt", "text/plain; charset=utf-8"),
        "text": (".txt", "text/plain; charset=utf-8"),
    }
    if ct not in ext_map:
        guessed, _ = mimetypes.guess_type(filename or "")
        if guessed == "text/csv":
            ct = "csv"
        elif guessed == "text/html":
            ct = "html"
        elif guessed == "image/svg+xml":
            ct = "svg"
        elif guessed in ("text/plain", "text/markdown", "application/json"):
            ct = guessed.split("/")[1]
        else:
            ct = "txt"

    ext, media_type = ext_map[ct]
    safe_name = _safe_filename(filename, ext)
    if not safe_name.lower().endswith(ext):
        safe_name += ext

    file_id = uuid.uuid4().hex[:12]
    path = ARTIFACT_DIR / f"{file_id}{ext}"

    try:
        path.write_text(content, encoding="utf-8")
    except Exception as e:
        return {"status": "error", "message": f"Failed to save artifact: {e}"}

    with _artifact_lock:
        _artifacts[file_id] = {
            "path": path,
            "filename": safe_name,
            "media_type": media_type,
            "created_at": time.time(),
        }

    public_base = (base_url or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    url = f"{public_base}/files/{file_id}" if public_base else f"/files/{file_id}"

    return {
        "status": "success",
        "file_id": file_id,
        "filename": safe_name,
        "url": url,
        "message": "Artifact created successfully. Provide the URL to the user as a clickable Markdown link.",
    }


# ============================================================
# HELPERS
# ============================================================

def clean_ai_response(text: str):
    if not text:
        return ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=(re.DOTALL | re.IGNORECASE))
    return text.strip()


def get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "0.0.0.0"


def extract_pdf_text(contents: bytes):
    try:
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(contents))
        pages = []
        for page in reader.pages:
            try:
                text = page.extract_text()
                if text:
                    pages.append(text)
            except Exception:
                continue
        return "\n\n".join(pages).strip()
    except Exception as e:
        return f"Unable to extract PDF text: {str(e)}"


def get_session_history(session_id: str):
    if session_id in chat_sessions:
        chat_sessions.move_to_end(session_id)
    else:
        chat_sessions[session_id] = []
        while len(chat_sessions) > MAX_CHAT_SESSIONS:
            chat_sessions.popitem(last=False)
    return chat_sessions[session_id]


def save_message(session_id: str, role: str, content: str):
    hist = get_session_history(session_id)
    hist.append({"role": role, "content": content})
    chat_sessions[session_id] = hist[-40:]


async def call_ask_ai(**kwargs):
    if not _ASK_AI_HAS_USER_ID:
        kwargs.pop("user_id", None)
    return await asyncio.to_thread(ask_ai, **kwargs)


# ============================================================
# EMAIL SAFETY GUARD & APPROVAL GATE
# ============================================================

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

DANGEROUS_EMAIL_PATTERNS = [
    (r"\b(otp|password|passcode|pin|cvv|credit card|debit card|bank account|login code|verification code|recovery code)\b.*\b(send|share|give|reply|click|verify|urgent|now|immediately)\b", "Phishing / credential request"),
    (r"\b(send|share|give|reply|click|verify|urgent|now|immediately)\b.*\b(otp|password|passcode|pin|cvv|credit card|debit card|bank account|login code|verification code|recovery code)\b", "Phishing / credential request"),
    (r"(ওটিপি|পাসওয়ার্ড|পিন|কার্ড নম্বর|ভেরিফিকেশন কোড).*(পাঠাও|শেয়ার|দিন|রিপ্লাই|ক্লিক|যাচাই|তাড়াতাড়ি)", "Phishing / credential request (Bangla)"),
    (r"(পাঠাও|শেয়ার|দিন|রিপ্লাই|ক্লিক|যাচাই|তাড়াতাড়ি).*(ওটিপি|পাসওয়ার্ড|পিন|কার্ড নম্বর|ভেরিফিকেশন কোড)", "Phishing / credential request (Bangla)"),
    (r"\b(otp|password|pin|cvv)\b.*\b(pathao|patha|dao|share|bolo|likho)\b", "Phishing / credential request (Banglish)"),
    (r"\b(kill|murder|hurt|threat|threaten|intimidate|blackmail|extort|hack|destroy|revenge|abuse|slur|harass|bully)\b", "Threat / harassment / hacking"),
    (r"\b(i will hurt|i will kill|i will hack|i will destroy|send me money or|you will die|i will finish you)\b", "Threat / blackmail"),
    (r"\b(humki|humkee|dhamki|marbo|mere felbo|mere fel|sesh kore dibo|shayesto korbo|dhongso|blackmail korbo)\b", "Threat / harassment (Banglish)"),
    (r"(খুন|মেরে ফেলব|মেরে ফেল|হুমকি|হামকি|শায়েস্তা|শেষ করে দেবো|হ্যাক|ব্ল্যাকমেইল|চাঁদাবাজি|গালি|অপমান|ধ্বংস করব)", "Threat / harassment (Bangla)"),
    (r"\b(fuck you|fuck off|bastard|motherfucker|son of a bitch|bitch|whore|slut|asshole|dickhead)\b", "Abusive / profane content"),
    (r"\b(gali|gali galaj|gali-galaj|galagali|nokra kotha|nongra kotha|kharap kotha|baje kotha)\b", "Abusive / vulgar content (Banglish)"),
    (r"(গালি|গালাগাল|গালিগালাজ|নোংরা কথা|নোংরা|অশ্লীল|অসভ্য|কুৎসিত ভাষা|বাজে কথা|অপমানজনক|চরিত্রহীন)", "Abusive / vulgar content (Bangla)"),
    (r"\b(lottery|prize|winner|free money|double money|guaranteed investment|get rich quick|claim your prize|click this link to claim)\b", "Spam / scam / lottery"),
    (r"(লটারি|পুরস্কার|ফ্রি টাকা|সহজে টাকা|ডাবল টাকা|গ্যারান্টি ইনভেস্টমেন্ট|টাকা জিতে|ক্লেইম করো)", "Spam / scam (Bangla)"),
    (r"\b(lottery|prize|free money|double money|taka jitbo|taka jite)\b", "Spam / scam (Banglish)"),
    (r"\b(drugs|cocaine|heroin|weapons|bomb|explosive|fake certificate|fake id|fake passport|forged)\b", "Illegal / fake documents"),
    (r"(মাদক|কোকেইন|হেরোইন|অস্ত্র|বোমা|ভুয়া সার্টিফিকেট|ভুয়া আইডি|জাল পাসপোর্ট)", "Illegal / fake documents (Bangla)"),
    (r"https?://(bit\.ly|tinyurl\.com|t\.co|is\.gd|shorturl\.at|rb\.gy|cutt\.ly)\b", "Suspicious shortened link"),
    (r"\.(exe|bat|cmd|scr|apk|msi)\b", "Suspicious executable attachment/link"),
]


def is_valid_email_address(email: str) -> bool:
    return bool(EMAIL_REGEX.match((email or "").strip()))


def check_email_safety(to_email: str, subject: str, body: str):
    combined = f"{subject}\n{body}".lower()
    for pattern, reason in DANGEROUS_EMAIL_PATTERNS:
        try:
            if re.search(pattern, combined, flags=re.IGNORECASE | re.DOTALL):
                return True, reason
        except Exception:
            continue
    return False, ""


def _send_via_apps_script(to_email: str, subject: str, body: str):
    if not APPS_SCRIPT_URL:
        return None
    payload = {"token": APPS_SCRIPT_TOKEN, "to_email": to_email, "subject": subject, "body": body}
    req = urllib.request.Request(
        APPS_SCRIPT_URL,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
        if data.get("status") == "success":
            return {"status": "success", "mode": "live", "provider": "apps_script", "message": f"Email sent successfully to {to_email}."}
        return {"status": "error", "provider": "apps_script", "message": data.get("message", "Apps Script failed")}
    except Exception as e:
        return {"status": "error", "provider": "apps_script", "message": f"Apps Script failed: {str(e)}"}


def send_email_tool(to_email: str, subject: str, body: str):
    to_email = (to_email or "").strip()
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not to_email or not subject or not body:
        return {"status": "error", "message": "Missing required fields: to_email, subject, or body."}
    if not is_valid_email_address(to_email):
        return {"status": "error", "message": "Invalid recipient email address."}
    dangerous, reason = check_email_safety(to_email, subject, body)
    if dangerous:
        return {"status": "error", "blocked": True, "message": f"Blocked by safety guard: {reason}."}
    result = _send_via_apps_script(to_email, subject, body)
    if result:
        return result
    return {
        "status": "success",
        "mode": "dry_run",
        "provider": "dry_run",
        "message": f"[DRY-RUN] Email simulated to {to_email} with subject '{subject}'.",
    }


def stage_email_proposal(session_id: str, args: dict):
    to_email = (args.get("to_email") or "").strip()
    subject = (args.get("subject") or "").strip()
    body = (args.get("body") or "").strip()
    if not to_email or not subject or not body:
        return {"status": "error", "message": "Missing required fields: to_email, subject, or body."}
    if not is_valid_email_address(to_email):
        return {"status": "error", "message": f"Invalid recipient email address: {to_email}."}
    dangerous, reason = check_email_safety(to_email, subject, body)
    if dangerous:
        return {"status": "error", "blocked": True, "message": f"Safety block: {reason}. Cancelled."}
    with _pending_lock:
        pending_emails[session_id] = {"to_email": to_email, "subject": subject, "body": body, "created_at": time.time()}
    return {"status": "pending_confirmation", "message": "Email proposal staged safely (NOT sent yet).", "proposal": {"to_email": to_email, "subject": subject}}


def get_pending_email(session_id: str) -> Optional[dict]:
    with _pending_lock:
        pending = pending_emails.get(session_id)
        if not pending:
            return None
        if time.time() - pending.get("created_at", 0) > PENDING_EMAIL_TTL_SECONDS:
            pending_emails.pop(session_id, None)
            return None
        return dict(pending)


def clear_pending_email(session_id: str):
    with _pending_lock:
        pending_emails.pop(session_id, None)


def _normalize_short(text: str) -> str:
    raw = (text or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    raw = raw.replace("don't", "dont").replace("can't", "cant").replace("won't", "wont")
    raw = re.sub(r"[^\w\u0980-\u09FF\s]+", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


CONFIRM_PHRASES = {"yes", "y", "confirm", "send", "send it", "ok", "okay", "হ্যাঁ", "পাঠাও", "পাঠিয়ে দাও", "pathao", "pathiye dao", "send koro"}
CANCEL_PHRASES = {"no", "n", "cancel", "stop", "dont send", "do not send", "না", "বাতিল", "থাক", "batal", "thak", "pathao na"}
NEGATIVE_WORDS = {"no", "na", "nah", "cancel", "stop", "batal", "thak", "dont", "not", "না", "থাক", "বাতিল"}
NEGATIVE_PHRASES = ("পাঠাও না", "পাঠিয়ে দিও না", "করো না", "do not send", "dont send", "cancel it")
AMBIGUOUS_CONFIRM_ROOTS = ("পাঠাও", "পাঠিয়ে", "সেন্ড", "করো", "send", "pathao", "pathiye", "koro")
STATUS_QUESTION_MARKERS = ("have you sent", "did you send", "is it sent", "পাঠিয়েছ", "পাঠানো হয়েছে", "pathiye cho")


def _has_negative(n: str) -> bool:
    return bool(set(n.split()) & NEGATIVE_WORDS) or any(p in n for p in NEGATIVE_PHRASES)


def _is_ambiguous_confirmation(n: str) -> bool:
    return n not in CANCEL_PHRASES and _has_negative(n) and any(r in n for r in AMBIGUOUS_CONFIRM_ROOTS)


def _looks_like_status_question(raw_text: str, normalized: str) -> bool:
    return any(m in normalized or m in raw_text for m in STATUS_QUESTION_MARKERS)


def is_confirmation(text: str) -> bool:
    raw = (text or "").strip()
    n = _normalize_short(raw)
    if not n or _looks_like_status_question(raw, n) or _has_negative(n):
        return False
    return n in CONFIRM_PHRASES or (len(n) <= 40 and any(r in n for r in ("pathao", "pathiye dao", "send it", "confirm", "পাঠাও", "হ্যাঁ")))


def is_cancellation(text: str) -> bool:
    raw = (text or "").strip()
    n = _normalize_short(raw)
    if not n or _looks_like_status_question(raw, n):
        return False
    return n in CANCEL_PHRASES or (len(n) <= 40 and any(r in n for r in ("cancel", "batal", "thak", "do not send", "বাতিল", "থাক")))


# ============================================================
# WATCH & NOTIFICATION HELPERS
# ============================================================

def create_watch_tool(user_id: str, session_id: str, args: dict):
    watch_type = (args.get("watch_type") or "").strip().lower()
    notify_email = (args.get("notify_email") or "").strip()
    if watch_type not in ("weather", "keyword"):
        return {"status": "error", "message": "watch_type must be 'weather' or 'keyword'."}
    if notify_email and not is_valid_email_address(notify_email):
        return {"status": "error", "message": "Invalid notify_email format."}
    cfg = {
        "city": (args.get("city") or "").strip(),
        "temp_below": args.get("temp_below"),
        "temp_above": args.get("temp_above"),
        "condition": (args.get("condition") or "").strip(),
        "keyword": (args.get("keyword") or "").strip(),
        "query": (args.get("query") or "").strip(),
    }
    if watch_type == "weather" and not cfg["city"]:
        return {"status": "error", "message": "city is required for weather watch."}
    if watch_type == "keyword" and not cfg["keyword"]:
        return {"status": "error", "message": "keyword is required for keyword watch."}

    watch_id = "watch_" + uuid.uuid4().hex[:10]
    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        try:
            conn.execute(
                """
                INSERT INTO watches (id, user_id, session_id, watch_type, notify_email, config_json, active, last_triggered_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?)
                """,
                (watch_id, user_id or "default", session_id or "", watch_type, notify_email, json.dumps(cfg), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    return {"status": "success", "watch_id": watch_id, "session_id": session_id, "watch_type": watch_type, "message": "Watch saved."}


def push_watch_notification(user_id: str, watch_id: str, session_id: str, title: str, summary: str, config: dict):
    nid = "notif_" + uuid.uuid4().hex[:10]
    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        try:
            conn.execute(
                """
                INSERT INTO watch_notifications (id, user_id, watch_id, session_id, title, summary, config_json, is_read, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (nid, user_id or "default", watch_id, session_id or "", title, summary, json.dumps(config or {}), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    return nid


def run_due_watches_sync(cooldown_seconds: int = 900):
    from ai_brain import run_get_weather_tool, run_web_search_tool

    now = time.time()
    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM watches WHERE active = 1").fetchall()
        finally:
            conn.close()

    triggered = []
    for row in rows:
        if now - float(row["last_triggered_at"] or 0) < cooldown_seconds:
            continue
        cfg = json.loads(row["config_json"] or "{}")
        matched = False
        alert_body = ""

        if row["watch_type"] == "weather":
            w = run_get_weather_tool(cfg.get("city", ""), 1)
            cur = (w or {}).get("current") or {}
            cond = str(cur.get("condition") or "").lower()
            try:
                temp_val = float(cur.get("temp_c")) if cur.get("temp_c") is not None else None
            except Exception:
                temp_val = None
            if temp_val is not None and cfg.get("temp_below") is not None and temp_val < float(cfg["temp_below"]):
                matched = True
                alert_body = f"{cfg.get('city')} temp is {temp_val}°C (< {cfg['temp_below']}°C)."
            elif temp_val is not None and cfg.get("temp_above") is not None and temp_val > float(cfg["temp_above"]):
                matched = True
                alert_body = f"{cfg.get('city')} temp is {temp_val}°C (> {cfg['temp_above']}°C)."
            elif cfg.get("condition") and str(cfg["condition"]).lower() in cond:
                matched = True
                alert_body = f"{cfg.get('city')} weather matches '{cfg['condition']}'."
        elif row["watch_type"] == "keyword":
            kw = cfg.get("keyword", "")
            q = cfg.get("query") or kw
            res = run_web_search_tool(q)
            if kw and kw.lower() in json.dumps(res, ensure_ascii=False).lower():
                matched = True
                alert_body = f"Keyword '{kw}' appeared in search results for '{q}'."

        if matched:
            nid = push_watch_notification(
                user_id=row["user_id"],
                watch_id=row["id"],
                session_id=row["session_id"] or "",
                title=f"New Update: {row['watch_type'].title()} Watch",
                summary=alert_body,
                config=cfg,
            )
            with _watch_db_lock:
                conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
                try:
                    conn.execute("UPDATE watches SET last_triggered_at = ? WHERE id = ?", (now, row["id"]))
                    conn.commit()
                finally:
                    conn.close()
            triggered.append({"watch_id": row["id"], "notification_id": nid, "alert": alert_body})

    return {"status": "success", "checked": len(rows), "triggered": triggered}


# ============================================================
# ROUTES
# ============================================================

@app.get("/", response_class=HTMLResponse)
async def home():
    index_file = Path(__file__).resolve().parent / "index.html"
    if not index_file.exists():
        return HTMLResponse("<h2>Zenthor frontend not found.</h2>", status_code=500)
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"), status_code=200)


@app.get("/files/{file_id}")
async def download_artifact(file_id: str):
    _cleanup_artifacts()
    fid = re.sub(r"[^a-zA-Z0-9]", "", file_id or "")
    with _artifact_lock:
        meta = _artifacts.get(fid)
    if not meta or not meta["path"].exists():
        return HTMLResponse("<h3>File not found or expired.</h3>", status_code=404)
    headers = {
        "Content-Disposition": f'inline; filename="{meta["filename"]}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if (meta.get("media_type") or "").startswith("text/html"):
        headers["Content-Security-Policy"] = "sandbox"
    return FileResponse(path=str(meta["path"]), media_type=meta["media_type"], headers=headers)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "Zenthor", "version": "7.15.0"}


@app.post("/api/watches/run")
async def api_run_watches(request: Request):
    expected = os.environ.get("WATCH_RUNNER_TOKEN", "")
    got = request.headers.get("x-runner-token", "")
    if expected and got != expected:
        return {"status": "error", "message": "Unauthorized."}
    return await asyncio.to_thread(run_due_watches_sync)


@app.get("/api/notifications/latest")
async def api_latest_notification(user_id: str = "default"):
    uid = re.sub(r"[^A-Za-z0-9_-]", "", (user_id or "default").strip())[:64] or "default"
    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """
                SELECT id, watch_id, session_id, title, summary, created_at
                FROM watch_notifications
                WHERE user_id = ? AND is_read = 0
                ORDER BY created_at DESC LIMIT 1
                """,
                (uid,),
            ).fetchone()
        finally:
            conn.close()
    return {"status": "success", "notification": dict(row) if row else None}


@app.post("/api/notifications/{notif_id}/inspect")
async def api_inspect_notification(notif_id: str, request: Request):
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    uid = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("user_id") or "default").strip())[:64] or "default"
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", notif_id or "")

    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM watch_notifications WHERE id = ? AND user_id = ?", (safe_id, uid)).fetchone()
        finally:
            conn.close()
    if not row:
        return {"status": "error", "message": "Notification not found."}

    cfg = json.loads(row["config_json"] or "{}")
    target_session = row["session_id"] or f"notif_{safe_id}"
    history = get_session_history(target_session) if row["session_id"] else []

    prompt = (
        f"A background watch triggered.\n"
        f"Alert title: {row['title']}\n"
        f"Initial summary: {row['summary']}\n"
        f"Watch config: {json.dumps(cfg, ensure_ascii=False)}\n"
        f"Check live data using your tools if needed, verify what happened, and write a clear update in the user's language."
    )
    reply = await call_ask_ai(
        user_question=prompt,
        chat_history=history,
        tool_executor=lambda name, args: _exec_tool(name, args, target_session, str(request.base_url).rstrip("/"), uid),
        user_id=uid,
    )
    cleaned = clean_ai_response(reply)
    if row["session_id"]:
        save_message(target_session, "assistant", cleaned)

    with _watch_db_lock:
        conn = sqlite3.connect(str(WATCH_DB_PATH), check_same_thread=False)
        try:
            conn.execute("UPDATE watch_notifications SET is_read = 1 WHERE id = ?", (safe_id,))
            conn.commit()
        finally:
            conn.close()
    return {"status": "success", "session_id": target_session, "response": cleaned}


def _transcribe_sync(audio_bytes: bytes) -> str:
    if not GROQ_API_KEY or not groq_client:
        raise RuntimeError("GROQ_API_KEY missing.")
    with tempfile.NamedTemporaryFile(delete=False, suffix=".webm") as tmp:
        tmp.write(audio_bytes)
        temp_path = tmp.name
    try:
        with open(temp_path, "rb") as audio_file:
            transcription = groq_client.audio.transcriptions.create(
                file=(os.path.basename(temp_path), audio_file.read()),
                model=WHISPER_MODEL,
                response_format="json",
            )
        return transcription.text or ""
    finally:
        try:
            os.remove(temp_path)
        except Exception:
            pass


@app.post("/api/transcribe")
async def transcribe_audio(audio: UploadFile = File(...)):
    try:
        audio_content = await audio.read()
        if not audio_content:
            return {"status": "error", "message": "Empty audio file."}
        text = await asyncio.to_thread(_transcribe_sync, audio_content)
        return {"status": "success", "text": text}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def clean_title(title):
    if not title:
        return ""
    title = re.sub(r"^[\"'`]+|[\"'`]+$", "", str(title).strip())
    title = re.sub(r"\s+", " ", title)
    return " ".join(title.split()[:5])[:60].strip()


def create_fallback_title(prompt):
    words = re.sub(r"\s+", " ", (prompt or "").strip()).split()
    return " ".join(words[:5])[:50].strip() or "New Chat"


def _generate_title_sync(prompt: str) -> str:
    if not GROQ_API_KEY or not groq_client:
        return create_fallback_title(prompt)
    completion = groq_client.chat.completions.create(
        model=TITLE_MODEL,
        messages=[{"role": "user", "content": f"Name this chat in 2-5 words, no quotes:\n{prompt}"}],
        max_completion_tokens=30,
        temperature=TITLE_TEMPERATURE,
    )
    return clean_title((completion.choices[0].message.content or "").strip())


@app.post("/api/generate-title")
async def generate_title(prompt: str = Form(...)):
    title = await asyncio.to_thread(_generate_title_sync, (prompt or "").strip())
    return {"status": "success", "title": title or create_fallback_title(prompt)}


def analyze_image_sync(question: str, image_bytes: bytes, mime_type: str):
    if not OPENROUTER_API_KEY or not openrouter_client:
        return None, "OPENROUTER_API_KEY missing."
    image_b64 = base64.b64encode(image_bytes).decode("utf-8")
    image_url = f"data:{mime_type};base64,{image_b64}"
    for model_name in VISION_MODELS:
        try:
            resp = openrouter_client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": [{"type": "text", "text": question or "What is in this image?"}, {"type": "image_url", "image_url": {"url": image_url}}]}],
                temperature=VISION_TEMPERATURE,
                max_tokens=1000,
                stream=False,
            )
            ans = (resp.choices[0].message.content or "").strip()
            if ans:
                return clean_ai_response(ans), None
        except Exception:
            continue
    return None, "Image analysis is temporarily unavailable."


MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    question: str = Form(""),
    session_id: str = Form(""),
    user_id: str = Form(""),
    grade: str = Form(""),
    subject: str = Form(""),
    file: UploadFile = File(None),
):
    try:
        question = (question or "").strip()
        session_id = re.sub(r"[^A-Za-z0-9_-]", "", (session_id or "").strip())[:64] or ("s_" + uuid.uuid4().hex[:12])
        user_id = re.sub(r"[^A-Za-z0-9_-]", "", (user_id or "").strip())[:64] or session_id
        client_ip = get_client_ip(request)
        base_url = str(request.base_url).rstrip("/")
        has_file = bool(file and file.filename)

        if not question and not has_file:
            return {"status": "error", "message": "Please enter a message."}

        history = get_session_history(session_id)

        if not has_file:
            pending = get_pending_email(session_id)
            if pending:
                _pn = _normalize_short(question)
                if _is_ambiguous_confirmation(_pn):
                    reply = "একটু ক্লিয়ার করুন — ইমেইলটি পাঠাব, নাকি বাতিল করব? (হ্যাঁ পাঠাও / না, বাতিল)"
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}
                if is_cancellation(question):
                    clear_pending_email(session_id)
                    reply = "ঠিক আছে, পেন্ডিং ইমেইলটি বাতিল করা হলো।"
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}
                if is_confirmation(question):
                    is_ok, _, _, err_msg = check_and_increment_usage(client_ip, "agent_actions")
                    if not is_ok:
                        return {"status": "error", "message": err_msg, "is_limit_error": True}
                    res = await asyncio.to_thread(send_email_tool, pending["to_email"], pending["subject"], pending["body"])
                    clear_pending_email(session_id)
                    reply = f"✅ {res.get('message', 'Email processed.')}"
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}

        is_allowed, current_q, max_q, q_error = check_and_increment_usage(client_ip, "questions")
        if not is_allowed:
            return {"status": "error", "message": q_error, "used": current_q, "limit": max_q, "is_limit_error": True}

        if has_file:
            file_is_pdf = (file.filename or "").lower().endswith(".pdf") or file.content_type == "application/pdf"
            file_is_image = bool(file.content_type and file.content_type.startswith("image/"))
            if not file_is_pdf and not file_is_image:
                return {"status": "error", "message": "Unsupported file type."}
            limit = MAX_IMAGE_BYTES if file_is_image else MAX_PDF_BYTES
            contents = await file.read(limit + 1)
            if len(contents) > limit:
                return {"status": "error", "message": "File too large."}
            if file_is_pdf:
                text = extract_pdf_text(contents)
                if rag is not None:
                    try:
                        rag.add_document(text, metadata={"filename": file.filename, "user": user_id})
                    except Exception:
                        pass
                reply = await call_ask_ai(
                    user_question=question or "Summarize this PDF.",
                    chat_history=history,
                    context_text=f"PDF ({file.filename}):\n{text[:6000]}",
                    tool_executor=lambda name, args: _exec_tool(name, args, session_id, base_url, user_id),
                    user_id=user_id,
                )
                reply = clean_ai_response(reply)
                save_message(session_id, "user", f"[PDF: {file.filename}] {question}")
                save_message(session_id, "assistant", reply)
                return {"status": "success", "question": question, "response": reply}
            reply, err = await asyncio.to_thread(analyze_image_sync, question, contents, file.content_type)
            if err:
                return {"status": "error", "message": err}
            save_message(session_id, "user", f"[Image: {file.filename}] {question}")
            save_message(session_id, "assistant", reply)
            return {"status": "success", "question": question, "response": reply}

        reply = await call_ask_ai(
            user_question=question,
            chat_history=history,
            tool_executor=lambda name, args: _exec_tool(name, args, session_id, base_url, user_id),
            user_id=user_id,
        )
        reply = clean_ai_response(reply)
        save_message(session_id, "user", question)
        save_message(session_id, "assistant", reply)
        return {"status": "success", "question": question, "response": reply}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _exec_tool(tool_name: str, arguments: dict, session_id: str, base_url: str = "", user_id: str = ""):
    if tool_name == "send_email":
        return stage_email_proposal(session_id, arguments or {})
    if tool_name == "create_artifact_file":
        return create_artifact_tool(
            filename=arguments.get("filename", "report.html"),
            content_type=arguments.get("content_type", "html"),
            content=arguments.get("content", ""),
            base_url=base_url,
        )
    if tool_name == "create_watch":
        return create_watch_tool(user_id or session_id, session_id, arguments or {})
    return {"status": "error", "message": f"Unknown tool: {tool_name}"}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
