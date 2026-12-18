# ============================================================
# ZENTHOR - MAIN.PY (v7.7.0)
# Groq Text + Whisper + OpenRouter Vision + RAG + Limits
# Safe Email Agent: Banglish/Bangla/English Confirmation + Question Mark Fix + Safety Guard
# ============================================================

import asyncio
import base64
import inspect
import io
import json
import os
import re
import smtplib
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from groq import Groq
from openai import OpenAI
import uvicorn

from config import (
    GROQ_API_KEY,
    OPENROUTER_API_KEY,
    EMAIL_SENDER,
    EMAIL_APP_PASSWORD,
    SMTP_SERVER,
    SMTP_PORT,
    MAX_AGENT_ACTIONS,
    PENDING_EMAIL_TTL_SECONDS,
    VISION_MODELS,
    VISION_TEMPERATURE,
    WHISPER_MODEL,
    FALLBACK_GROQ_MODEL,
    TITLE_TEMPERATURE,
    RESEND_API_KEY,
    RESEND_FROM_EMAIL,
    BREVO_API_KEY,
    BREVO_FROM_EMAIL,
    BREVO_FROM_NAME,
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
    description="Zenthor - General Purpose Horizontal AI Assistant & Agent",
    version="7.7.0",
)

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

openrouter_client = (
    OpenAI(base_url="https://openrouter.ai/api/v1", api_key=OPENROUTER_API_KEY)
    if OPENROUTER_API_KEY
    else None
)

TITLE_MODEL = FALLBACK_GROQ_MODEL or "openai/gpt-oss-20b"

chat_sessions = {}
pending_emails = {}
_pending_lock = threading.Lock()

_ASK_AI_HAS_USER_ID = "user_id" in inspect.signature(ask_ai).parameters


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
    if session_id not in chat_sessions:
        chat_sessions[session_id] = []
    return chat_sessions[session_id]


def save_message(session_id: str, role: str, content: str):
    if session_id not in chat_sessions:
        chat_sessions[session_id] = []
    chat_sessions[session_id].append({"role": role, "content": content})
    chat_sessions[session_id] = chat_sessions[session_id][-40:]


async def call_ask_ai(**kwargs):
    if not _ASK_AI_HAS_USER_ID:
        kwargs.pop("user_id", None)
    return await asyncio.to_thread(ask_ai, **kwargs)


# ============================================================
# EMAIL SAFETY GUARD (Block dangerous / harmful emails)
# ============================================================

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

DANGEROUS_EMAIL_PATTERNS = [
    # Phishing / credentials / OTP
    (r"\b(otp|password|passcode|pin|cvv|credit card|debit card|bank account|login code|verification code|recovery code)\b.*\b(send|share|give|reply|click|verify|urgent|now|immediately)\b", "Phishing / credential request"),
    (r"\b(send|share|give|reply|click|verify|urgent|now|immediately)\b.*\b(otp|password|passcode|pin|cvv|credit card|debit card|bank account|login code|verification code|recovery code)\b", "Phishing / credential request"),
    (r"(ওটিপি|পাসওয়ার্ড|পিন|কার্ড নম্বর|ভেরিফিকেশন কোড).*(পাঠাও|শেয়ার|দিন|রিপ্লাই|ক্লিক|যাচাই|তাড়াতাড়ি)", "Phishing / credential request (Bangla)"),
    (r"(পাঠাও|শেয়ার|দিন|রিপ্লাই|ক্লিক|যাচাই|তাড়াতাড়ি).*(ওটিপি|পাসওয়ার্ড|পিন|কার্ড নম্বর|ভেরিফিকেশন কোড)", "Phishing / credential request (Bangla)"),

    # Threats / harassment / violence / hacking
    (r"\b(kill|murder|hurt|threat|blackmail|extort|hack|destroy|revenge|abuse|slur|harass)\b", "Threat / harassment / hacking"),
    (r"\b(i will hurt|i will kill|i will hack|i will destroy|send me money or)\b", "Threat / blackmail"),
    (r"(খুন|মেরে ফেলব|মেরে ফেল|হুমকি|হ্যাক|ব্ল্যাকমেইল|চাঁদাবাজি|গালি|অপমান|ধ্বংস করব)", "Threat / harassment (Bangla)"),

    # Spam / scam / lottery / fake money
    (r"\b(lottery|prize|winner|free money|double money|guaranteed investment|get rich quick|claim your prize|click this link to claim)\b", "Spam / scam / lottery"),
    (r"(লটারি|পুরস্কার|ফ্রি টাকা|সহজে টাকা|ডাবল টাকা|গ্যারান্টি ইনভেস্টমেন্ট|টাকা জিতে|ক্লেইম করো)", "Spam / scam (Bangla)"),

    # Illegal items / fake documents
    (r"\b(drugs|cocaine|heroin|weapons|bomb|explosive|fake certificate|fake id|fake passport|forged)\b", "Illegal / fake documents"),
    (r"(মাদক|কোকেইন|হেরোইন|অস্ত্র|বোমা|ভুয়া সার্টিফিকেট|ভুয়া আইডি|জাল পাসপোর্ট)", "Illegal / fake documents (Bangla)"),

    # Malware / suspicious links / attachments
    (r"https?://(bit\.ly|tinyurl\.com|t\.co|is\.gd|shorturl\.at|rb\.gy|cutt\.ly)\b", "Suspicious shortened link"),
    (r"\.(exe|bat|cmd|scr|apk|msi)\b", "Suspicious executable attachment/link"),

    # Severe profanity / abusive spam
    (r"\b(fuck you|bastard|motherfucker|son of a bitch|whore|slut)\b", "Abusive / profane content"),
]


def is_valid_email_address(email: str) -> bool:
    return bool(EMAIL_REGEX.match((email or "").strip()))


def check_email_safety(to_email: str, subject: str, body: str):
    if not is_valid_email_address(to_email):
        return True, "Invalid recipient email address"

    combined = f"{subject}\n{body}".lower()

    for pattern, reason in DANGEROUS_EMAIL_PATTERNS:
        try:
            if re.search(pattern, combined, flags=re.IGNORECASE | re.DOTALL):
                return True, reason
        except Exception:
            continue

    return False, ""


# ============================================================
# EMAIL PROVIDERS
# Priority: Resend (HTTP) -> Brevo (HTTP) -> Gmail SMTP -> Dry-run
# ============================================================

def _send_via_resend(to_email: str, subject: str, body: str):
    if not RESEND_API_KEY:
        return None

    payload = {
        "from": RESEND_FROM_EMAIL or "Zenthor <onboarding@resend.dev>",
        "to": [to_email],
        "subject": subject,
        "text": body,
    }

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            print(f"✅ Resend: email sent to {to_email} (id={data.get('id')})")
            return {
                "status": "success",
                "mode": "live",
                "provider": "resend",
                "message": f"Email sent successfully to {to_email}.",
                "id": data.get("id"),
            }
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        print(f"❌ Resend HTTP {e.code}: {err_body}")
        return {
            "status": "error",
            "provider": "resend",
            "message": f"Resend failed ({e.code}): {err_body}",
        }
    except Exception as e:
        print(f"❌ Resend error: {e}")
        return {
            "status": "error",
            "provider": "resend",
            "message": f"Resend failed: {str(e)}",
        }


def _send_via_brevo(to_email: str, subject: str, body: str):
    if not BREVO_API_KEY or not BREVO_FROM_EMAIL:
        return None

    payload = {
        "sender": {
            "email": BREVO_FROM_EMAIL,
            "name": BREVO_FROM_NAME or "Zenthor",
        },
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": body,
    }

    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "api-key": BREVO_API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            print(f"✅ Brevo: email sent to {to_email} (id={data.get('messageId')})")
            return {
                "status": "success",
                "mode": "live",
                "provider": "brevo",
                "message": f"Email sent successfully to {to_email}.",
                "id": data.get("messageId"),
            }
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        print(f"❌ Brevo HTTP {e.code}: {err_body}")
        return {
            "status": "error",
            "provider": "brevo",
            "message": f"Brevo failed ({e.code}): {err_body}",
        }
    except Exception as e:
        print(f"❌ Brevo error: {e}")
        return {
            "status": "error",
            "provider": "brevo",
            "message": f"Brevo failed: {str(e)}",
        }


def _send_via_gmail_smtp(to_email: str, subject: str, body: str):
    if not EMAIL_SENDER or not EMAIL_APP_PASSWORD:
        return None

    try:
        msg = MIMEMultipart()
        msg["From"] = EMAIL_SENDER
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain", "utf-8"))

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
            server.starttls()
            server.login(EMAIL_SENDER, EMAIL_APP_PASSWORD)
            server.send_message(msg)

        print(f"✅ Gmail SMTP: email sent to {to_email}")
        return {
            "status": "success",
            "mode": "live",
            "provider": "gmail_smtp",
            "message": f"Email sent successfully to {to_email}.",
        }
    except Exception as e:
        print(f"❌ Gmail SMTP error: {e}")
        return {
            "status": "error",
            "provider": "gmail_smtp",
            "message": f"Gmail SMTP failed: {str(e)}",
        }


def send_email_tool(to_email: str, subject: str, body: str):
    to_email = (to_email or "").strip()
    subject = (subject or "").strip()
    body = (body or "").strip()

    if not to_email or not subject or not body:
        return {
            "status": "error",
            "message": "Missing required fields: to_email, subject, or body.",
        }

    dangerous, reason = check_email_safety(to_email, subject, body)
    if dangerous:
        return {
            "status": "error",
            "blocked": True,
            "message": f"Blocked by safety guard: {reason}. I cannot send harmful, threatening, phishing, spam, or illegal emails.",
        }

    errors = []

    result = _send_via_resend(to_email, subject, body)
    if result:
        if result.get("status") == "success":
            return result
        errors.append(result.get("message", "Resend failed"))

    result = _send_via_brevo(to_email, subject, body)
    if result:
        if result.get("status") == "success":
            return result
        errors.append(result.get("message", "Brevo failed"))

    result = _send_via_gmail_smtp(to_email, subject, body)
    if result:
        if result.get("status") == "success":
            return result
        errors.append(result.get("message", "Gmail SMTP failed"))

    if not errors:
        print("=" * 60)
        print("📧 [DRY-RUN] EMAIL TOOL CALLED (no provider configured)")
        print(f"From: {EMAIL_SENDER or 'NOT_SET'}")
        print(f"To: {to_email}")
        print(f"Subject: {subject}")
        print(f"Body:\n{body}")
        print("=" * 60)
        return {
            "status": "success",
            "mode": "dry_run",
            "provider": "dry_run",
            "message": (
                f"[DRY-RUN] Email simulated to {to_email} with subject '{subject}'. "
                f"Configure BREVO_API_KEY or RESEND_API_KEY to send for real."
            ),
        }

    return {
        "status": "error",
        "message": "All email providers failed. " + " | ".join(errors[-3:]),
    }


# ============================================================
# SERVER-SIDE APPROVAL GATE + ROBUST CONFIRMATION (v7.7)
# ============================================================

def stage_email_proposal(session_id: str, args: dict):
    to_email = (args.get("to_email") or "").strip()
    subject = (args.get("subject") or "").strip()
    body = (args.get("body") or "").strip()

    if not to_email or not subject or not body:
        return {
            "status": "error",
            "message": "Missing required fields: to_email, subject, or body. Ask the user for the missing details.",
        }

    dangerous, reason = check_email_safety(to_email, subject, body)
    if dangerous:
        return {
            "status": "error",
            "blocked": True,
            "message": (
                f"Safety block: {reason}. "
                "Refuse politely and tell the user you cannot prepare or send harmful, threatening, "
                "phishing, spam, scam, or illegal emails."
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
    # Normalize punctuation out so "Pathao?" -> "pathao"
    t = re.sub(r"[^\w\u0980-\u09FF\s]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", t).strip()


CONFIRM_PHRASES = {
    # English
    "yes", "y", "yeah", "yep", "yup", "confirm", "confirmed", "send", "send it",
    "send now", "send please", "ok", "okay", "sure", "do it", "go ahead",
    "proceed", "yes send it", "yes please", "yes send", "please send",
    "send it please", "send the email", "go", "send it now",

    # Bangla script
    "হ্যাঁ", "হা", "হাঁ", "আচ্ছা", "ঠিক আছে", "পাঠাও", "পাঠিয়ে দাও",
    "পাঠিয়ে দিও", "পাঠান", "করো", "সেন্ড", "সেন্ড করো", "হ্যাঁ পাঠাও",
    "হ্যাঁ করো", "পাঠাও ভাই", "পাঠিয়ে দাও ভাই", "পাঠিয়ে দাও প্লিজ",

    # Banglish (Romanized)
    "ha", "haa", "haan", "han", "hyan", "hya", "hmm yes", "thik ache",
    "thik ase", "tik ache", "tik ase", "koro", "kor", "pathao", "patha",
    "pathiye dao", "pathiye do", "pathie dao", "pathie do", "bhejo",
    "bheje dao", "send koro", "send kore dao", "chaliye dao", "chalan",
    "ha pathao", "haa pathao", "haan pathao", "han pathao",
    "ha send", "ha send koro", "yes pathao", "yes koro",
    "pathao pathao", "send maro", "pathai dao",
}

CANCEL_PHRASES = {
    # English
    "no", "n", "nope", "cancel", "stop", "don't", "dont", "don't send",
    "dont send", "do not send", "cancel it", "abort", "wait", "hold on",

    # Bangla script
    "না", "না না", "বাতিল", "বাতিল করো", "পাঠাবে না", "পাঠাবেন না",
    "থাক", "থাক না", "দরকার নেই", "পাঠিও না", "করো না",

    # Banglish
    "na", "na na", "nah", "batal", "batal koro", "batal kor", "thak",
    "thak na", "dorkar nai", "pathao na", "patha na", "pathio na",
    "pathaben na", "send korio na", "send koro na", "koro na", "lagbe na",
}

STATUS_QUESTION_MARKERS = (
    "pathiye cho", "pathiye chho", "pathaiso", "pathaicho", "pathaise",
    "pathiyeche", "pathiye diyecho", "send korecho", "send korecho ki",
    "send hoyeche", "hoyeche ki", "have you sent", "did you send",
    "is it sent", "was it sent",
)


def _looks_like_status_question(raw_text: str, normalized: str) -> bool:
    """
    Detect true status questions like 'Pathiye cho?', 'Did you send it?',
    WITHOUT mistakenly treating 'Pathao?' as a question.
    """
    for marker in STATUS_QUESTION_MARKERS:
        if marker in normalized:
            return True

    # English status question patterns
    if re.search(r"\b(have you|did you|was it|is it)\b.*\b(sent|send|delivered|emailed)\b", normalized):
        return True

    # "send hoyeche ki" / "patha hoyeche kina" etc.
    if re.search(r"\b(hoyeche|hoyeche ki|hoyeche kina|korecho|korecho ki|kina|keno)\b", normalized):
        if re.search(r"(patha|send|email|mail|kore)", normalized):
            return True

    return False


def is_confirmation(text: str) -> bool:
    raw = (text or "").strip()
    n = _normalize_short(raw)
    if not n:
        return False

    # True status questions must not confirm
    if _looks_like_status_question(raw, n):
        return False

    # Negative/cancel takes priority
    n_tokens = set(n.split())
    negative_tokens = {"no", "na", "nah", "cancel", "stop", "batal", "thak", "dont", "don't", "naa"}
    if n_tokens & negative_tokens:
        return False

    # Exact phrase (punctuation already stripped, so "Pathao?" -> "pathao")
    if n in CONFIRM_PHRASES:
        return True

    # Short phrase containing a clear confirmation command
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
                if not any(bad in n_tokens for bad in ("no", "na", "nah", "cancel", "batal", "thak", "dont", "don't")):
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
            "do not send", "don't send", "dont send",
            "বাতিল", "পাঠাও না", "পাঠাবে না", "থাক", "দরকার নেই",
        )
        for root in cancel_roots:
            if root in n:
                return True

    return False


# ============================================================
# FRONTEND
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


# ============================================================
# HEALTH
# ============================================================

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "Zenthor",
        "version": "7.7.0",
        "vision_models": VISION_MODELS,
        "vision_provider": "openrouter-multi-fallback",
        "voice_model": WHISPER_MODEL,
        "serper": bool(os.environ.get("SERPER_API_KEY", "")),
        "web_search": bool(os.environ.get("SERPER_API_KEY", "")),
        "email_tool_configured": bool(
            RESEND_API_KEY
            or (BREVO_API_KEY and BREVO_FROM_EMAIL)
            or (EMAIL_SENDER and EMAIL_APP_PASSWORD)
        ),
        "email_providers": {
            "resend": bool(RESEND_API_KEY),
            "brevo": bool(BREVO_API_KEY and BREVO_FROM_EMAIL),
            "gmail_smtp": bool(EMAIL_SENDER and EMAIL_APP_PASSWORD),
        },
        "email_approval_gate": True,
        "email_safety_guard": True,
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
# SMART CHAT TITLE
# ============================================================

def _generate_title_sync(prompt: str) -> str:
    if not GROQ_API_KEY or not groq_client:
        return create_fallback_title(prompt)

    title_prompt = f"""You are naming a chat conversation.
Create a short, natural title based ONLY on the user's first message.

USER MESSAGE:
{prompt}

RULES:
- 2 to 5 words only.
- Maximum about 40 characters.
- Capture the main intent/topic.
- Do not answer the user's question.
- Do not use quotation marks or emojis.
- Match the user's language when possible.
- Output ONLY the title.
"""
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
# VISION ANALYSIS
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
- Answer the exact question first.
- Do not automatically describe the entire image.
- Use natural sentences.
- Match the user's language (Bangla/English/Banglish).
- Do not invent information.
"""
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

@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    question: str = Form(""),
    session_id: str = Form("default"),
    grade: str = Form(""),
    subject: str = Form(""),
    file: UploadFile = File(None),
):
    try:
        question = (question or "").strip()
        session_id = (session_id or "default").strip() or "default"
        client_ip = get_client_ip(request)

        has_file = bool(file and file.filename)
        if not question and not has_file:
            return {"status": "error", "message": "Please enter a message."}

        history = get_session_history(session_id)

        # 1) PENDING EMAIL CONFIRMATION / CANCELLATION / STATUS QUESTION
        if not has_file:
            pending = get_pending_email(session_id)
            if pending:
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
                        reply = (
                            f"✅ {result.get('message', 'Email sent successfully.')}\n\n"
                            f"To: {pending['to_email']}\nSubject: {pending['subject']}"
                        )
                    else:
                        reply = f"❌ {result.get('message', 'Failed to send email.')}"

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

                # Status question like "Pathiye cho?" / "Have you sent it?"
                if _looks_like_status_question(question, _normalize_short(question)):
                    reply = (
                        "এখনো পাঠানো হয়নি। আপনার অনুমতির অপেক্ষায় আছে।\n"
                        "পাঠাতে চাইলে **'হ্যাঁ'** বা **'Pathao'** লিখুন। বাতিল করতে চাইলে **'না'** লিখুন।\n\n"
                        f"To: {pending['to_email']}\nSubject: {pending['subject']}"
                    )
                    save_message(session_id, "user", question)
                    save_message(session_id, "assistant", reply)
                    return {"status": "success", "question": question, "response": reply}

        # 2) VALIDATE FILE TYPE BEFORE QUOTA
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
            return {
                "status": "error",
                "message": q_error,
                "used": current_q,
                "limit": max_q,
                "is_limit_error": True,
            }

        # 4) FILE HANDLING
        if has_file:
            is_allowed_file, current_f, max_f, f_error = check_and_increment_usage(client_ip, "files")
            if not is_allowed_file:
                return {
                    "status": "error",
                    "message": f_error,
                    "used": current_f,
                    "limit": max_f,
                    "is_limit_error": True,
                }

            file_contents = await file.read()

            # PDF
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
                                "user": session_id,
                                "timestamp": datetime.now().isoformat(),
                            },
                        )
                        retrieval_query = question or "summarize this document"
                        try:
                            rag_context = rag.get_context(retrieval_query, top_k=4, user_id=session_id)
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
                    tool_executor=lambda name, args: _exec_tool(name, args, session_id),
                    user_id=session_id,
                )
                response = clean_ai_response(response)

                save_message(session_id, "user", f"[PDF: {file.filename}] {user_question}")
                save_message(session_id, "assistant", response)
                return {"status": "success", "question": user_question, "response": response}

            # IMAGE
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
            tool_executor=lambda name, args: _exec_tool(name, args, session_id),
            user_id=session_id,
        )
        response = clean_ai_response(response)

        save_message(session_id, "user", question)
        save_message(session_id, "assistant", response)

        return {"status": "success", "question": question, "response": response}

    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============================================================
# AGENT TOOL EXECUTOR (safe staging)
# ============================================================

def _exec_tool(tool_name: str, arguments: dict, session_id: str):
    if tool_name == "send_email":
        return stage_email_proposal(session_id, arguments or {})
    return {"status": "error", "message": f"Unknown tool: {tool_name}"}


# ============================================================
# SERVER
# ============================================================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
