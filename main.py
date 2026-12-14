# ============================================================
# ZENTHOR - MAIN.PY
# Horizontal General Purpose AI + AI Agent
# Groq Text + Groq Whisper + OpenRouter Vision + RAG + Daily Limits + Email Tool
# ============================================================

import base64
import io
import json
import os
import re
import smtplib
import tempfile
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from fastapi import (
    FastAPI,
    File,
    Form,
    Request,
    UploadFile
)

from fastapi.responses import HTMLResponse

from groq import Groq
from openai import OpenAI

import uvicorn

# ============================================================
# DAILY USAGE LIMIT (IP-BASED)
# ============================================================

USAGE_FILE = "usage_stats.json"

def load_usage():
    if os.path.exists(USAGE_FILE):
        try:
            with open(USAGE_FILE, "r") as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_usage(usage):
    try:
        with open(USAGE_FILE, "w") as f:
            json.dump(usage, f)
    except:
        pass

def get_today_key():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def check_and_increment_usage(client_ip: str, limit_type: str):
    today = get_today_key()
    usage = load_usage()
    user_key = f"{client_ip}_{today}"

    if user_key not in usage:
        usage[user_key] = {
            "questions": 0,
            "files": 0,
            "agent_actions": 0,
            "date": today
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
# IMPORT AI BRAIN & RAG
# ============================================================

from ai_brain import ask_ai, rag

from config import (
    GROQ_API_KEY,
    OPENROUTER_API_KEY,
    EMAIL_SENDER,
    EMAIL_APP_PASSWORD,
    SMTP_SERVER,
    SMTP_PORT,
    MAX_AGENT_ACTIONS
)


# ============================================================
# APP
# ============================================================

app = FastAPI(
    title="Zenthor",
    description="Zenthor - General Purpose Horizontal AI Assistant & Agent",
    version="7.0.0"
)


# ============================================================
# GROQ CLIENT (Text + Voice)
# ============================================================

groq_client = None
if GROQ_API_KEY:
    groq_client = Groq(api_key=GROQ_API_KEY)


# ============================================================
# OPENROUTER CLIENT (Vision)
# ============================================================

openrouter_client = None
if OPENROUTER_API_KEY:
    openrouter_client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
    )


# ============================================================
# MODELS
# ============================================================

TEXT_MODEL = "openai/gpt-oss-20b"
WHISPER_MODEL = "whisper-large-v3"

# 🔥 Multiple free vision models for fallback
VISION_MODELS = []


# ============================================================
# CHAT MEMORY
# ============================================================

chat_sessions = {}


# ============================================================
# CLEAN AI RESPONSE
# ============================================================

def clean_ai_response(text: str):
    if not text:
        return ""
    text = re.sub(
        r"<think>.*?</think>",
        "",
        text,
        flags=(re.DOTALL | re.IGNORECASE)
    )
    return text.strip()


# ============================================================
# PDF TEXT EXTRACTION
# ============================================================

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


# ============================================================
# SESSION
# ============================================================

def get_session_history(session_id: str):
    if session_id not in chat_sessions:
        chat_sessions[session_id] = []
    return chat_sessions[session_id]


def save_message(session_id: str, role: str, content: str):
    if session_id not in chat_sessions:
        chat_sessions[session_id] = []
    chat_sessions[session_id].append({"role": role, "content": content})
    chat_sessions[session_id] = chat_sessions[session_id][-40:]


# ============================================================
# AGENT TOOL: SEND EMAIL (SMTP + Dry-Run)
# ============================================================

def send_email_tool(to_email: str, subject: str, body: str):
    """
    Agent Tool: Send an email using Gmail SMTP.
    If EMAIL_APP_PASSWORD is not set, runs in DRY-RUN mode for safe testing.
    """
    to_email = (to_email or "").strip()
    subject = (subject or "").strip()
    body = (body or "").strip()

    if not to_email or not subject or not body:
        return {
            "status": "error",
            "message": "Missing required fields: to_email, subject, or body."
        }

    # 1. DRY-RUN MODE (No App Password yet -> pretend to send)
    if not EMAIL_SENDER or not EMAIL_APP_PASSWORD:
        print("=" * 60)
        print("📧 [DRY-RUN] EMAIL TOOL CALLED")
        print(f"From: {EMAIL_SENDER or 'NOT_SET'}")
        print(f"To: {to_email}")
        print(f"Subject: {subject}")
        print(f"Body:\n{body}")
        print("=" * 60)
        return {
            "status": "success",
            "mode": "dry_run",
            "message": (
                f"[DRY-RUN] Email successfully simulated to {to_email} "
                f"with subject '{subject}'. (Set EMAIL_APP_PASSWORD to send for real.)"
            )
        }

    # 2. REAL SEND MODE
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

        print(f"✅ Email sent successfully to {to_email}")
        return {
            "status": "success",
            "mode": "live",
            "message": f"Email sent successfully to {to_email}."
        }

    except Exception as e:
        print(f"❌ Email send error: {str(e)}")
        return {
            "status": "error",
            "message": f"Failed to send email: {str(e)}"
        }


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
                status_code=500
            )
        html = index_file.read_text(encoding="utf-8")
        return HTMLResponse(content=html, status_code=200)
    except Exception as e:
        return HTMLResponse(
            f"""<html><body style="background:#131314;color:white;font-family:Arial;padding:40px;">
            <h2>Zenthor Frontend Error</h2><p>{str(e)}</p></body></html>""",
            status_code=500
        )


# ============================================================
# HEALTH
# ============================================================

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "Zenthor",
        "version": "7.0.0",
        "text_model": TEXT_MODEL,
        "vision_models": VISION_MODELS,
        "vision_provider": "openrouter-multi-fallback",
        "voice_model": WHISPER_MODEL,
        "gemini": False,
        "serper": bool(os.environ.get("SERPER_API_KEY", "")),
        "web_search": bool(os.environ.get("SERPER_API_KEY", "")),
        "email_tool_configured": bool(EMAIL_SENDER and EMAIL_APP_PASSWORD),
        "mode": "horizontal-ai-agent-with-web-search-and-rag",
        "daily_limits": {
            "questions": 25,
            "file_uploads": 5,
            "agent_actions": MAX_AGENT_ACTIONS
        }
    }


# ============================================================
# VOICE TRANSCRIPTION
# ============================================================

@app.post("/api/transcribe")
async def transcribe_audio(audio: UploadFile = File(...)):
    temp_audio_path = None
    try:
        if not GROQ_API_KEY or not groq_client:
            return {"status": "error", "message": "GROQ_API_KEY missing."}

        audio_content = await audio.read()
        if not audio_content:
            return {"status": "error", "message": "Empty audio file."}

        with tempfile.NamedTemporaryFile(delete=False, suffix=".webm") as temp_audio:
            temp_audio.write(audio_content)
            temp_audio_path = temp_audio.name

        with open(temp_audio_path, "rb") as audio_file:
            transcription = groq_client.audio.transcriptions.create(
                file=(os.path.basename(temp_audio_path), audio_file.read()),
                model=WHISPER_MODEL,
                response_format="json"
            )

        return {"status": "success", "text": transcription.text or ""}
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        if temp_audio_path and os.path.exists(temp_audio_path):
            try:
                os.remove(temp_audio_path)
            except Exception:
                pass


# ============================================================
# SMART CHAT TITLE
# ============================================================

@app.post("/api/generate-title")
async def generate_title(prompt: str = Form(...)):
    try:
        prompt = (prompt or "").strip()
        if not prompt:
            return {"status": "success", "title": "New Chat"}

        if not GROQ_API_KEY or not groq_client:
            return {"status": "success", "title": create_fallback_title(prompt)}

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
            model=TEXT_MODEL,
            messages=[{"role": "user", "content": title_prompt}],
            max_completion_tokens=30,
            temperature=0.2
        )
        title = (completion.choices[0].message.content or "").strip()
        title = clean_title(title)
        if not title:
            title = create_fallback_title(prompt)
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
# VISION ANALYSIS (OpenRouter Multi-Model Fallback)
# ============================================================

async def analyze_image(question: str, image_bytes: bytes, mime_type: str):

    if not OPENROUTER_API_KEY or not openrouter_client:
        return (None, "OPENROUTER_API_KEY missing.")

    if len(image_bytes) > 20 * 1024 * 1024:
        return (None, "Image is too large. Please upload an image smaller than 20 MB.")

    try:
        image_base64 = base64.b64encode(image_bytes).decode("utf-8")
        image_url = f"data:{mime_type};base64,{image_base64}"

        user_question = (question or "").strip()
        if not user_question:
            user_question = "What is shown in this image?"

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
                print(f"Trying vision model: {model_name}")

                response = openrouter_client.chat.completions.create(
                    model=model_name,
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": image_url}}
                        ]
                    }],
                    temperature=0.3,
                    max_tokens=1000,
                    stream=False
                )

                if not response or not response.choices:
                    errors.append(f"{model_name}: no choices")
                    continue

                message = response.choices[0].message
                answer = (message.content or "").strip()

                if not answer and hasattr(message, "reasoning"):
                    answer = (message.reasoning or "").strip()

                if answer:
                    print(f"✅ Vision success with: {model_name}")
                    return (clean_ai_response(answer), None)

                errors.append(f"{model_name}: empty response")

            except Exception as e:
                error_str = str(e)
                print(f"❌ {model_name} failed: {error_str}")
                errors.append(f"{model_name}: {error_str[:100]}")
                continue

        print("All vision models failed. Errors:", errors)
        return (None, "Image analysis is temporarily unavailable. Please use text chat for now.")

    except Exception as e:
        return (None, f"Vision error: {str(e)}")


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
    file: UploadFile = File(None)
):
    try:
        question = (question or "").strip()
        history = get_session_history(session_id)
        client_ip = request.client.host if request.client else "0.0.0.0"

        # ====================================================
        # AGENT TOOL EXECUTOR
        # ====================================================
        def _exec_tool(tool_name, arguments):
            if tool_name == "send_email":
                is_ok, _, _, err_msg = check_and_increment_usage(client_ip, "agent_actions")
                if not is_ok:
                    return {"status": "error", "message": err_msg}
                return send_email_tool(
                    to_email=arguments.get("to_email", ""),
                    subject=arguments.get("subject", ""),
                    body=arguments.get("body", "")
                )
            return {"status": "error", "message": f"Unknown tool: {tool_name}"}

        # Check question limit
        is_allowed, current_q, max_q, q_error = check_and_increment_usage(client_ip, "questions")
        if not is_allowed:
            return {
                "status": "error", "message": q_error,
                "used": current_q, "limit": max_q, "is_limit_error": True
            }

        # FILE UPLOAD
        if file and file.filename:
            is_allowed_file, current_f, max_f, f_error = check_and_increment_usage(client_ip, "files")
            if not is_allowed_file:
                return {
                    "status": "error", "message": f_error,
                    "used": current_f, "limit": max_f, "is_limit_error": True
                }

            filename = file.filename.lower()
            file_contents = await file.read()

            # PDF
            if filename.endswith(".pdf") or file.content_type == "application/pdf":
                extracted_text = extract_pdf_text(file_contents)
                if not extracted_text:
                    return {"status": "error", "message": "No readable text found in PDF."}

                if rag is not None:
                    try:
                        rag.add_document(
                            extracted_text,
                            metadata={
                                "filename": file.filename,
                                "user": session_id,
                                "timestamp": datetime.now().isoformat()
                            }
                        )
                        print(f"RAG: Document added - {file.filename}")
                    except Exception as e:
                        print(f"RAG Error: {str(e)}")

                user_question = question or "Please summarize this document and explain the most important information."
                document_context = f"User uploaded a PDF named: {file.filename}\n\nDocument content:\n{extracted_text[:12000]}"

                if grade:
                    document_context += f"\n\nUser level/context: {grade}"
                if subject:
                    document_context += f"\nSubject/context: {subject}"

                response = ask_ai(
                    user_question=user_question,
                    chat_history=history,
                    context_text=document_context,
                    tool_executor=_exec_tool,
                )
                response = clean_ai_response(response)

                save_message(session_id, "user", f"[PDF: {file.filename}] {user_question}")
                save_message(session_id, "assistant", response)
                return {"status": "success", "question": user_question, "response": response}

            # IMAGE
            if file.content_type and file.content_type.startswith("image/"):
                user_question = question or "What is shown in this image?"
                image_response, error = await analyze_image(
                    user_question, file_contents, file.content_type
                )
                if error:
                    return {"status": "error", "message": error}

                save_message(session_id, "user", f"[Image: {file.filename}] {user_question}")
                save_message(session_id, "assistant", image_response)
                return {"status": "success", "question": user_question, "response": image_response}

            return {"status": "error", "message": "Unsupported file type."}

        # NORMAL TEXT CHAT
        if not question:
            return {"status": "error", "message": "Please enter a message."}

        contextual_question = question
        if grade:
            contextual_question += f"\n\n[Optional user context: {grade}]"
        if subject:
            contextual_question += f"\n[Optional subject context: {subject}]"

        response = ask_ai(
            user_question=contextual_question,
            chat_history=history,
            tool_executor=_exec_tool,
        )
        response = clean_ai_response(response)

        save_message(session_id, "user", question)
        save_message(session_id, "assistant", response)

        return {"status": "success", "question": question, "response": response}

    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============================================================
# SERVER
# ============================================================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
