# ============================================================
# ZENTHOR - MAIN.PY (v7.13)
# Bug-fixed + Watch feature
# Fixes: ambiguous email confirm, cancel-first order, stable user_id,
#        XSS-safe artifacts, file caps, dry-run label, session cap, CORS
# Added: /api/watch/run, /api/watch/list, create_watch tool handler
# ============================================================

import asyncio
import base64
import inspect
import io
import json
import mimetypes
import os
import re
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
)

from ai_brain import ask_ai, rag
from watch_manager import create_watch, run_all_watches, list_watches

# ============================================================
# DAILY USAGE LIMIT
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
    version="7.13.0",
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

    public_base = (base_url or os.environ.get("RENDER_EXTERNAL_URL") or "https://zenthor-backend.onrender.com").rstrip("/")
    url = f"{public_base}/files/{file_id}"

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
# EMAIL SAFETY GUARD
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


# ============================================================
# EMAIL PROVIDER
# ============================================================

def _send_via_apps_script(to_email: str, subject: str, body: str):
    if not APPS_SCRIPT_URL:
        return None

    payload = {
        "token": APPS_SCRIPT_TOKEN,
        "to_email": to_email,
        "subject": subject,
        "body": body,
    }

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
            print(f"✅ Apps Script: email sent to {to_email}")
            return {
                "status": "success",
                "mode": "live",
                "provider": "apps_script",
                "message": f"Email sent successfully to {to_email}.",
            }
        print(f"❌ Apps Script response: {data}")
        return {
            "status": "error",
            "provider": "apps_script",
            "message": data.get("message", "Apps Script failed"),
        }
    except Exception as e:
        print(f"❌ Apps Script error: {e}")
        return {
            "status": "error",
            "provider": "apps_script",
            "message": f"Apps Script failed: {str(e)}",
        }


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
        return {
            "status": "error",
            "blocked": True,
            "message": (
                f"Blocked by safety guard: {reason}. "
                "Cancel immediately and tell the user politely that this is not possible for you "
                "due to safety reasons."
            ),
        }

    result = _send_via_apps_script(to_email, subject, body)
    if result:
        return result

    print("=" * 60)
    print("📧 [DRY-RUN] EMAIL TOOL CALLED (APPS_SCRIPT_URL not set)")
    print(f"To: {to_email}\nSubject: {subject}\nBody:\n{body}")
    print("=" * 60)
    return {
        "status": "success",
        "mode": "dry_run",
        "provider": "dry_run",
        "message": (
            f"[DRY-RUN] Email simulated to {to_email} with subject '{subject}'. "
            f"Set APPS_SCRIPT_URL and APPS_SCRIPT_TOKEN to send for real."
        ),
    }


# ============================================================
# APPROVAL GATE
# ============================================================

def stage_email_proposal(session_id: str, args: dict):
    to_email = (args.get("to_email") or "").strip()
    subject = (args.get("subject") or "").strip()
    body = (args.get("body") or "").strip()

    if not to_email or not subject or not body:
        return {"status": "error", "message": "Missing required fields: to_email, subject, or body. Ask the user for missing details."}

    if not is_valid_email_address(to_email):
        return {"status": "error", "message": f"Invalid recipient email address: {to_email}. Ask the user for a valid email."}

    dangerous, reason = check_email_safety(to_email, subject, body)
    if dangerous:
        return {
            "status": "error",
            "blocked": True,
            "message": (
                f"Safety block: {reason}. The email was CANCELLED and NOT staged. "
                "Tell the user politely in their language that you cannot create or send threats, "
                "abuse, vulgarity, or harmful content, and for safety reasons this is not possible for you."
            ),
        }

    with _pending_lock:
        pending_emails[session_id] = {
            "to_email": to_email,
            "subject": subject,
            "body": body,
            "created_at": time.time(),
        }

    return {
        "status": "pending_confirmation",
        "message": (
            "Email proposal staged safely (NOT sent yet). "
            "Show the summary to the user and ask for confirmation in the user's language. "
            "The backend will send it ONLY if the user confirms in their next message."
        ),
        "proposal": {"to_email": to_email, "subject": subject},
    }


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
    raw = (text or "").lower()
    raw = raw.replace("\u2019", "'").replace("\u2018", "'")
    raw = raw.replace("don't", "dont").replace("can't", "cant").replace("won't", "wont")
    raw = re.sub(r"[^\w\u0980-\u09FF\s]+", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


CONFIRM_PHRASES = {
    "yes", "y", "yeah", "yep", "yup", "confirm", "confirmed", "send", "send it",
    "send now", "send please", "ok", "okay", "sure", "do it", "go ahead",
    "proceed", "yes send it", "yes please", "yes send", "please send",
    "send it please", "send the email", "go", "send it now",
    "হ্যাঁ", "হা", "হাঁ", "আচ্ছা", "ঠিক আছে", "পাঠাও", "পাঠিয়ে দাও",
    "পাঠিয়ে দিও", "পাঠান", "করো", "সেন্ড", "সেন্ড করো", "হ্যাঁ পাঠাও",
    "হ্যাঁ করো", "পাঠাও ভাই", "পাঠিয়ে দাও ভাই", "পাঠিয়ে দাও প্লিজ",
    "ha", "haa", "haan", "han", "hyan", "hya", "hmm yes", "thik ache",
    "thik ase", "tik ache", "tik ase", "koro", "kor", "pathao", "patha",
    "pathiye dao", "pathiye do", "pathie dao", "pathie do", "bhejo",
    "bheje dao", "send koro", "send kore dao", "chaliye dao", "chalan",
    "ha pathao", "haa pathao", "haan pathao", "han pathao",
    "ha send", "ha send koro", "yes pathao", "yes koro",
    "pathao pathao", "send maro", "pathai dao",
}

CANCEL_PHRASES = {
    "no", "n", "nope", "cancel", "stop", "dont", "dont send",
    "do not send", "cancel it", "abort", "wait", "hold on",
    "না", "না না", "বাতিল", "বাতিল করো", "পাঠাবে না", "পাঠাবেন না",
    "থাক", "থাক না", "দরকার নেই", "পাঠিও না", "করো না",
    "na", "na na", "nah", "batal", "batal koro", "batal kor", "thak",
    "thak na", "dorkar nai", "pathao na", "patha na", "pathio na",
    "pathaben na", "send korio na", "send koro na", "koro na", "lagbe na",
}

NEGATIVE_WORDS = {
    "no", "na", "nah", "naa", "cancel", "stop", "batal", "thak",
    "dont", "don", "not", "never",
    "না", "থাক", "বাতিল", "লাগবে", "দরকার", "নেই",
}
NEGATIVE_PHRASES = (
    "পাঠাও না", "পাঠিও না", "পাঠিয়ে দিও না", "পাঠিয়ে দাও না",
    "সেন্ড করো না", "সেন্ড করিও না", "করো না", "করিও না",
    "পাঠাবে না", "পাঠাবেন না", "ইমেইল পাঠাও না",
    "do not send", "dont send", "don t send",
    "cancel it", "no need", "not now",
)
AMBIGUOUS_CONFIRM_ROOTS = (
    "পাঠাও", "পাঠিয়ে", "সেন্ড", "করো",
    "send", "pathao", "pathiye", "koro",
)


def _has_negative(n: str) -> bool:
    tokens = set(n.split())
    if tokens & NEGATIVE_WORDS:
        return True
    return any(p in n for p in NEGATIVE_PHRASES)


def _is_ambiguous_confirmation(n: str) -> bool:
    if n in CANCEL_PHRASES:
        return False
    if not _has_negative(n):
        return False
    return any(root in n for root in AMBIGUOUS_CONFIRM_ROOTS)


STATUS_QUESTION_MARKERS = (
    "pathiye cho", "pathiye chho", "pathaiso", "pathaicho", "pathaise",
    "pathiyeche", "pathiye diyecho", "send korecho", "send korecho ki",
    "send hoyeche", "hoyeche ki", "have you sent", "did you send",
    "is it sent", "was it sent",
    "পাঠিয়েছ", "পাঠিয়েছেন", "পাঠানো হয়েছে", "সেন্ড করেছ",
    "হয়েছে কি", "হয়ে গেছে কি",
)


def _looks_like_status_question(raw_text: str, normalized: str) -> bool:
    for marker in STATUS_QUESTION_MARKERS:
        if marker in normalized or marker in raw_text:
            return True
    if re.search(r"\b(have you|did you|was it|is it)\b.*\b(sent|send|delivered|emailed)\b", normalized):
        return True
    if re.search(r"\b(hoyeche|hoyeche ki|hoyeche kina|korecho|korecho ki|kina|keno)\b", normalized):
        if re.search(r"(patha|send|email|mail|kore)", normalized):
            return True
    if "পাঠিয়েছ" in normalized or "পাঠিয়েছেন" in normalized:
        return True
    if "হয়েছে" in normalized and any(k in normalized for k in ("পাঠা", "সেন্ড", "ইমেইল")):
        return True
    return False


def is_confirmation(text: str) -> bool:
    raw = (text or "").strip()
    n = _normalize_short(raw)
    if not n:
        return False
    if _looks_like_status_question(raw, n):
        return False
    if _has_negative(n):
        return False

    if n in CONFIRM_PHRASES:
        return True

    if len(n) <= 40:
        confirm_roots = (
            "pathao", "pathiye dao", "pathiye do", "pathie dao", "pathie do",
            "pathai dao", "send it", "send koro", "send kore dao",
            "yes send", "ha pathao", "haa pathao", "haan pathao", "han pathao",
            "hyan pathao", "confirm", "go ahead", "proceed",
            "পাঠাও", "পাঠিয়ে দাও", "সেন্ড করো", "হ্যাঁ",
        )
        for root in confirm_roots:
            if root in n:
                if not _has_negative(n):
                    return True
    return False


def is_cancellation(text: str) -> bool:
    raw = (text or "").strip()
    n = _normalize_short(raw)
    if not n:
        return False
    if _looks_like_status_question(raw, n):
        return False
    if n in CANCEL_PHRASES:
        return True
    if len(n) <= 40:
        cancel_roots = (
            "cancel", "batal", "thak", "dorkar nai", "lagbe na",
            "pathao na", "pathio na", "send koro na", "send korio na",
            "do not send", "dont send",
            "বাতিল", "পাঠাও না", "পাঠাবে না", "থাক", "দরকার নেই",
        )
        for root in cancel_roots:
            if root in n:
                return True
    return False


# ============================================================
# FRONTEND & ARTIFACT DOWNLOAD
# ============================================================

@app.get("/", response_class=HTMLResponse)
async def home():
    try:
        index_file = Path(__file__).resolve().parent / "index.html"
        if not index_file.exists():
            return HTMLResponse(
                f"""<html><body style="background:#131314;color:white;font-family:Arial;padding:40px;">
                <h2>Zenthor frontend not found.</h2>
                <p>Expected file:</p><code>{index_file}</code></body></html>""",
                status_code=500,
            )
        return HTMLResponse(content=index_file.read_text(encoding="utf-8"), status_code=200)
    except Exception as e:
        return HTMLResponse(
            f"""<html><body style="background:#131314;color:white;font-family:Arial;padding:40px;">
            <h2>Zenthor Frontend Error</h2><p>{str(e)}</p></body></html>""",
            status_code=500,
        )


@app.get("/files/{file_id}")
async def download_artifact(file_id: str):
    _cleanup_artifacts()
    fid = re.sub(r"[^a-zA-Z0-9]", "", file_id or "")
    with _artifact_lock:
        meta = _artifacts.get(fid)

    if not meta or not meta["path"].exists():
        return HTMLResponse(
            "<html><body style='font-family:Arial;padding:30px;'><h3>File not found or expired.</h3>"
            "<p>Artifacts are temporary and expire after 1 hour.</p></body></html>",
            status_code=404,
        )

    headers = {
        "Content-Disposition": f'inline; filename="{meta["filename"]}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if (meta.get("media_type") or "").startswith("text/html"):
        headers["Content-Security-Policy"] = "sandbox"

    return FileResponse(
        path=str(meta["path"]),
        media_type=meta["media_type"],
        headers=headers,
    )


# ============================================================
# HEALTH
# ============================================================

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "Zenthor",
        "version": "7.13.0",
        "vision_models": VISION_MODELS,
        "vision_provider": "openrouter-multi-fallback",
        "voice_model": WHISPER_MODEL,
        "serper": bool(os.environ.get("SERPER_API_KEY", "")),
        "web_search": bool(os.environ.get("SERPER_API_KEY", "")),
        "email_tool_configured": bool(APPS_SCRIPT_URL),
        "email_providers": {"apps_script": bool(APPS_SCRIPT_URL)},
        "email_approval_gate": True,
        "email_safety_guard": True,
        "strict_threat_abuse_guard": True,
        "watches_enabled": bool(os.environ.get("UPSTASH_REDIS_REST_URL", "")),
        "agent_tools": [
            "get_weather",
            "web_search",
            "read_url",
            "http_fetch_json",
            "run_python",
            "create_artifact_file",
            "send_email",
            "create_watch",
        ],
        "daily_limits": {
            "questions": 25,
            "file_uploads": 5,
            "agent_actions": MAX_AGENT_ACTIONS,
        },
    }


# ============================================================
# VOICE TRANSCRIPTION
# ============================================================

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


# ============================================================
# TITLE GENERATION
# ============================================================

def _generate_title_sync(prompt: str) -> str:
    if not GROQ_API_KEY or not groq_client:
        return create_fallback_title(prompt)
    title_prompt = f"""You are naming a chat conversation.
Create a short, natural title based ONLY on the user's first message.

USER MESSAGE:
{prompt}

RULES:
- 2 to 5 words only. Maximum about 40 characters.
- Capture the main intent/topic. Do not answer the question.
- Do not use quotation marks or emojis.
- Match the user's language. Output ONLY the title."""
    completion = groq_client.chat.completions.create(
        model=TITLE_MODEL,
        messages=[{"role": "user", "content": title_prompt}],
        max_completion_tokens=30,
        temperature=TITLE_TEMPERATURE,
    )
    return clean_title((completion.choices[0].message.content or "").strip())


@app.post("/api/generate-title")
async def generate_title(prompt: str = Form(...)):
    try:
        prompt = (prompt or "").strip()
        if not prompt:
            return {"status": "success", "title": "New Chat"}
        try:
            title = await asyncio.to_thread(_generate_title_sync, prompt)
        except Exception:
            title = ""
        title = clean_title(title) or create_fallback_title(prompt)
        return {"status": "success", "title": title}
    except Exception:
        return {"status": "success", "title": create_fallback_title(prompt)}


def clean_title(title):
    if not title:
        return ""
    title = str(title).strip()
    title = re.sub(r"^[\"'`]+|[\"'`]+$", "", title)
    title = re.sub(r"\s+", " ", title)
    title = re.sub(r"[.!?。！？]+$", "", title)
    title = re.sub(r"^(title|chat title|conversation title)\s*:\s*", "", title, flags=re.IGNORECASE)
    words = title.split()
    if len(words) > 5:
        title = " ".join(words[:5])
    return title[:60].strip()


def create_fallback_title(prompt):
    prompt = (prompt or "").strip()
    if not prompt:
        return "New Chat"
    prompt = re.sub(r"\s+", " ", prompt)
    prompt = re.sub(r"[?؟]+$", "", prompt)
    words = prompt.split()
    if not words:
        return "New Chat"
    return " ".join(words[:5])[:50].strip()


# ============================================================
# VISION
# ============================================================

def analyze_image_sync(question: str, image_bytes: bytes, mime_type: str):
    if not OPENROUTER_API_KEY or not openrouter_client:
        return None, "OPENROUTER_API_KEY missing."
    if len(image_bytes) > 20 * 1024 * 1024:
        return None, "Image is too large. Please upload an image smaller than 20 MB."
    if not VISION_MODELS:
        return None, "No vision model configured."

    try:
        image_base64 = base64.b64encode(image_bytes).decode("utf-8")
        image_url = f"data:{mime_type};base64,{image_base64}"
        user_question = (question or "").strip() or "What is shown in this image?"
        prompt = f"""You are Zenthor, a general-purpose horizontal AI assistant.
Look at the uploaded image and answer the user's question directly.

USER QUESTION:
{user_question}

RESPONSE STYLE:
- Answer the exact question first. Do not auto-describe the entire image.
- Use natural sentences. Match the user's language (Bangla/English/Banglish).
- Do not invent information."""
        errors = []
        for model_name in VISION_MODELS:
            try:
                response = openrouter_client.chat.completions.create(
                    model=model_name,
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": image_url}},
                        ],
                    }],
                    temperature=VISION_TEMPERATURE,
                    max_tokens=1000,
                    stream=False,
                )
                if not response or not response.choices:
                    errors.append(f"{model_name}: no choices")
                    continue
                message = response.choices[0].message
                answer = (message.content or "").strip()
                if not answer and hasattr(message, "reasoning"):
                    answer = (message.reasoning or "").strip()
                if answer:
                    return clean_ai_response(answer), None
                errors.append(f"{model_name}: empty response")
            except Exception as e:
                errors.append(f"{model_name}: {str(e)[:100]}")
                continue
        print("All vision models failed:", errors)
        return None, "Image analysis is temporarily unavailable. Please use text chat for now."
    except Exception as e:
        return None, f"Vision error: {str(e)}"


# ============================================================
# MAIN CHAT API
# ============================================================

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

        session_id = re.sub(r"[^A-Za-z0-9_-]", "", (session_id or "").strip())[:64]
        if not session_id or session_id == "default":
            session_id = "s_" + uuid.uuid4().hex[:12]

        user_id = re.sub(r"[^A-Za-z0-9_-]", "", (user_id or "").strip())[:64]
        if not user_id:
            user_id = session_id

        client_ip = get_client_ip(request)
        base_url = str(request.base_url).rstrip("/")

        has_file = bool(file and file.filename)
        if not question and not has_file:
            return {"status": "error", "message": "Please enter a message."}

        history = get_session_history(session_id)

        # 1) PENDING EMAIL FLOW
        if not has_file:
            pending = get_pending_email(session_id)
            if pending:
                _pn = _normalize_short(question)

                if _is_ambiguous_confirmation(_pn):
                    reply = (
                        "একটু ক্লিয়ার করুন — ইমেইলটি পাঠাব, নাকি বাতিল করব?\n"
                        "• পাঠাতে হলে লিখুন: **হ্যাঁ পাঠাও**\n"
                        "• বাতিল করতে হলে লিখুন: **না, বাতিল**"
                    )
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}

                if is_cancellation(question):
                    clear_pending_email(session_id)
                    reply = (
                        "ঠিক আছে, পেন্ডিং ইমেইলটি বাতিল করা হলো। কোনো মেইল পাঠানো হয়নি।\n"
                        "Okay, I cancelled the pending email. Nothing was sent."
                    )
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}

                if is_confirmation(question):
                    is_ok, _, _, err_msg = check_and_increment_usage(client_ip, "agent_actions")
                    if not is_ok:
                        return {"status": "error", "message": err_msg, "is_limit_error": True}
                    result = await asyncio.to_thread(
                        send_email_tool,
                        pending["to_email"],
                        pending["subject"],
                        pending["body"],
                    )
                    clear_pending_email(session_id)
                    if result.get("status") == "success":
                        mode = result.get("mode", "live")
                        icon = "⚠️ DRY-RUN (not actually sent)" if mode == "dry_run" else "✅"
                        reply = (
                            f"{icon} {result.get('message', 'Email processed.')}\n\n"
                            f"To: {pending['to_email']}\nSubject: {pending['subject']}"
                        )
                    else:
                        reply = f"❌ {result.get('message', 'Failed to send email.')}"
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}

                if _looks_like_status_question(question, _pn):
                    reply = (
                        "এখনো পাঠানো হয়নি। আপনার অনুমতির অপেক্ষায় আছে।\n"
                        "পাঠাতে চাইলে **'হ্যাঁ'** বা **'Pathao'** লিখুন। বাতিল করতে চাইলে **'না'** লিখুন।\n\n"
                        f"To: {pending['to_email']}\nSubject: {pending['subject']}"
                    )
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}

        # 2) FILE TYPE VALIDATION
        filename_lower = ""
        file_is_pdf = False
        file_is_image = False
        if has_file:
            filename_lower = (file.filename or "").lower()
            file_is_pdf = filename_lower.endswith(".pdf") or file.content_type == "application/pdf"
            file_is_image = bool(file.content_type and file.content_type.startswith("image/"))
            if not file_is_pdf and not file_is_image:
                return {"status": "error", "message": "Unsupported file type."}

        # 3) QUESTION LIMIT
        is_allowed, current_q, max_q, q_error = check_and_increment_usage(client_ip, "questions")
        if not is_allowed:
            return {"status": "error", "message": q_error, "used": current_q, "limit": max_q, "is_limit_error": True}

        # 4) FILE HANDLING
        if has_file:
            is_allowed_file, current_f, max_f, f_error = check_and_increment_usage(client_ip, "files")
            if not is_allowed_file:
                return {"status": "error", "message": f_error, "used": current_f, "limit": max_f, "is_limit_error": True}

            limit = MAX_IMAGE_BYTES if file_is_image else MAX_PDF_BYTES
            file_contents = await file.read(limit + 1)
            if len(file_contents) > limit:
                return {"status": "error", "message": f"File too large. Max {limit // (1024 * 1024)} MB."}

            if file_is_pdf:
                extracted_text = extract_pdf_text(file_contents)
                if not extracted_text or extracted_text.startswith("Unable to extract"):
                    return {"status": "error", "message": "No readable text found in PDF."}

                rag_context = ""
                if rag is not None:
                    try:
                        rag.add_document(
                            extracted_text,
                            metadata={
                                "filename": file.filename,
                                "user": user_id,
                                "timestamp": datetime.now().isoformat(),
                            },
                        )
                        retrieval_query = question or "summarize this document"
                        try:
                            rag_context = rag.get_context(retrieval_query, top_k=4, user_id=user_id)
                        except TypeError:
                            rag_context = rag.get_context(retrieval_query, top_k=4)
                    except Exception as e:
                        print(f"RAG Error: {str(e)}")

                if not rag_context:
                    rag_context = extracted_text[:6000]

                user_question = question or "Please summarize this document and explain the most important information."
                document_context = (
                    f"User uploaded a PDF named: {file.filename}\n\n"
                    f"Document content:\n{rag_context}"
                )
                if grade:
                    document_context += f"\n\nUser level/context: {grade}"
                if subject:
                    document_context += f"\nSubject/context: {subject}"

                response = await call_ask_ai(
                    user_question=user_question,
                    chat_history=history,
                    context_text=document_context,
                    tool_executor=lambda name, args: _exec_tool(name, args, session_id, base_url, user_id),
                    user_id=user_id,
                )
                response = clean_ai_response(response)
                save_message(session_id, "user", f"[PDF: {file.filename}] {user_question}")
                save_message(session_id, "assistant", response)
                return {"status": "success", "question": user_question, "response": response}

            if file_is_image:
                user_question = question or "What is shown in this image?"
                image_response, error = await asyncio.to_thread(
                    analyze_image_sync, user_question, file_contents, file.content_type
                )
                if error:
                    return {"status": "error", "message": error}
                save_message(session_id, "user", f"[Image: {file.filename}] {user_question}")
                save_message(session_id, "assistant", image_response)
                return {"status": "success", "question": user_question, "response": image_response}

            return {"status": "error", "message": "Unsupported file type."}

        # 5) NORMAL TEXT CHAT
        contextual_question = question
        if grade:
            contextual_question += f"\n\n[Optional user context: {grade}]"
        if subject:
            contextual_question += f"\n[Optional subject context: {subject}]"

        response = await call_ask_ai(
            user_question=contextual_question,
            chat_history=history,
            tool_executor=lambda name, args: _exec_tool(name, args, session_id, base_url, user_id),
            user_id=user_id,
        )
        response = clean_ai_response(response)
        save_message(session_id, "user", question)
        save_message(session_id, "assistant", response)
        return {"status": "success", "question": question, "response": response}

    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============================================================
# AGENT TOOL EXECUTOR
# ============================================================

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
        return _handle_create_watch(arguments or {}, session_id, user_id)
    return {"status": "error", "message": f"Unknown tool: {tool_name}"}


def _handle_create_watch(arguments: dict, session_id: str, user_id: str):
    wtype = (arguments.get("watch_type") or "").strip().lower()
    notify_email = (arguments.get("notify_email") or "").strip()
    if not wtype or not notify_email:
        return {"status": "error", "message": "watch_type and notify_email are required."}
    params = {}
    for k in ("city", "temp_below", "temp_above", "condition", "keyword", "query"):
        if arguments.get(k) not in (None, ""):
            params[k] = arguments[k]
    watch, err = create_watch(user_id or session_id, session_id, wtype, params, notify_email)
    if err:
        return {"status": "error", "message": err}
    return {
        "status": "success",
        "watch_id": watch["id"],
        "message": (
            f"Watch created. I will check every 15 minutes and email {notify_email} "
            f"if the condition matches. Watch ID: {watch['id']}"
        ),
    }


# ============================================================
# WATCH ENDPOINTS
# ============================================================

@app.post("/api/watch/run")
async def watch_run(request: Request):
    auth = request.headers.get("x-zenthor-cron", "")
    expected = os.environ.get("CRON_SECRET", "")
    if expected and auth != expected:
        return {"status": "error", "message": "Unauthorized"}

    results = await asyncio.to_thread(run_all_watches)

    notified = 0
    for res in results:
        if res.get("matched") and res.get("notify_email"):
            try:
                subject = f"Zenthor Watch Alert: {(res.get('message') or 'Alert')[:80]}"
                body = (
                    f"Hello,\n\nYour Zenthor watch triggered:\n\n"
                    f"{res.get('message')}\n\nWatch ID: {res.get('watch_id')}\n"
                    f"Sent by Zenthor."
                )
                await asyncio.to_thread(
                    send_email_tool, res["notify_email"], subject, body,
                )
                notified += 1
            except Exception as e:
                print(f"Watch email error: {e}")

    return {"status": "success", "ran": len(results), "notified": notified, "results": results}


@app.get("/api/watch/list")
async def watch_list():
    try:
        watches = await asyncio.to_thread(list_watches)
        safe = [
            {
                "id": w.get("id"),
                "type": w.get("type"),
                "params": w.get("params"),
                "enabled": w.get("enabled"),
                "last_run": w.get("last_run"),
                "last_result": w.get("last_result"),
            }
            for w in watches
        ]
        return {"status": "success", "watches": safe}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============================================================
# SERVER
# ============================================================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
