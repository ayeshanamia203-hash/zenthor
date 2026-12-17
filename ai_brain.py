# ============================================================
# ZENTHOR - AI BRAIN (v7.4)
# Groq + Serper Search Tool + Read URL Tool + Safe Email Agent
# ============================================================

import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from groq import Groq

from config import (
    GROQ_API_KEY,
    SERPER_API_KEY,
    SERPER_ENDPOINT,
    SERPER_RESULTS,
    SERPER_COUNTRY,
    SERPER_LANGUAGE,
    SYSTEM_PROMPT,
    PRIMARY_GROQ_MODEL,
    FALLBACK_GROQ_MODEL,
    DEFAULT_TEMPERATURE,
    FACTUAL_TEMPERATURE,
    DEFAULT_MAX_TOKENS,
    MAX_HISTORY_MESSAGES,
    MAX_AGENT_ITERATIONS,
)

# ============================================================
# RAG ENGINE
# ============================================================

rag = None
RAG_AVAILABLE = False
try:
    from rag_engine import RAGEngine
    rag = RAGEngine(persist_directory=None)
    RAG_AVAILABLE = True
    print("RAG Engine loaded successfully")
except Exception as e:
    print(f"RAG Engine could not be loaded: {e}")

client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
_available_models = None


# ============================================================
# AGENT TOOLS (3 Tools)
# ============================================================

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search Google for current information, news, prices, recent updates, "
                "or facts you are unsure about. Returns titles, snippets, and URLs. "
                "After searching, use read_url on the best URL(s) when you need full details."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_url",
            "description": (
                "Open a specific webpage URL and read its full text content. "
                "Use this after web_search to read the most relevant result(s) before answering."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full http/https URL to read"}
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": (
                "Stage an email proposal for user confirmation. Does NOT send immediately. "
                "Call only when recipient email, subject, and drafted body are ready."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to_email": {"type": "string"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["to_email", "subject", "body"],
            },
        },
    },
]


# ============================================================
# WEB SEARCH & READ URL TOOLS
# ============================================================

CURRENT_KEYWORDS = [
    "latest", "today", "current", "now", "recent", "news", "update",
    "price", "cost", "worth", "net worth", "salary", "market cap",
    "valuation", "score", "ranking", "weather", "release date",
    "আজ", "এখন", "বর্তমান", "সর্বশেষ", "খবর", "আপডেট", "দাম",
    "মূল্য", "নেট ওয়ার্থ", "আবহাওয়া", "স্কোর", "র‍্যাংক",
]


def needs_web_search(question: str) -> bool:
    if not question:
        return False
    t = str(question).lower()
    if any(k in t for k in CURRENT_KEYWORDS):
        return True
    if re.search(r"\b(search|google|web|look up|find out)\b|গুগলে|সার্চ|ওয়েবে", t):
        return True
    return False


def google_search(query: str) -> Optional[dict]:
    if not SERPER_API_KEY or not query:
        return None
    payload = {
        "q": query.strip(),
        "gl": SERPER_COUNTRY,
        "hl": SERPER_LANGUAGE,
        "num": SERPER_RESULTS,
    }
    req = urllib.request.Request(
        SERPER_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print("SERPER ERROR:", e)
        return None


def format_search_results(data: dict) -> str:
    if not data:
        return ""
    parts = []
    kg = data.get("knowledgeGraph") or {}
    if kg:
        lines = []
        for k in ("title", "type", "description"):
            if kg.get(k):
                lines.append(f"{k.title()}: {kg[k]}")
        if lines:
            parts.append("KNOWLEDGE GRAPH:\n" + "\n".join(lines))

    organic = data.get("organic") or []
    lines = []
    for i, item in enumerate(organic[:SERPER_RESULTS], 1):
        title = item.get("title") or ""
        snippet = item.get("snippet") or ""
        link = item.get("link") or ""
        date = item.get("date") or ""
        block = f"[{i}] {title}"
        if date:
            block += f" ({date})"
        if snippet:
            block += f"\nSnippet: {snippet}"
        if link:
            block += f"\nURL: {link}"
        lines.append(block)
    if lines:
        parts.append("SEARCH RESULTS:\n" + "\n\n".join(lines))
    return "\n\n".join(parts).strip()


def run_web_search_tool(query: str) -> dict:
    query = (query or "").strip()
    if not query:
        return {"status": "error", "message": "Empty search query."}
    data = google_search(query)
    if not data:
        return {"status": "error", "message": "Web search failed."}
    formatted = format_search_results(data)
    if not formatted:
        return {"status": "error", "message": "No search results found."}
    return {
        "status": "success",
        "query": query,
        "results": formatted,
        "hint": "Use read_url on the most relevant URL(s) if you need full page details.",
    }


def _is_safe_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False, "Only http/https URLs are allowed."
        host = parsed.hostname
        if not host:
            return False, "Invalid URL host."
        if host.lower() in ("localhost", "127.0.0.1", "::1"):
            return False, "Local URLs are not allowed."
        # Resolve DNS and block private/internal IPs (SSRF protection)
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip_str = info[4][0]
            ip = ipaddress.ip_address(ip_str)
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False, "Internal/private network URLs are blocked."
        return True, ""
    except Exception as e:
        return False, f"URL validation failed: {e}"


def _extract_html_text(raw_html: str) -> tuple[str, str]:
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.I | re.S)
    if m:
        title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()

    text = re.sub(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    text = re.sub(r"<(br|p|div|li|h[1-6]|tr)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return title, text.strip()


def run_read_url_tool(url: str) -> dict:
    url = (url or "").strip()
    if not url:
        return {"status": "error", "message": "Empty URL."}

    safe, reason = _is_safe_url(url)
    if not safe:
        return {"status": "error", "message": reason}

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; ZenthorBot/1.0; +https://zenthor.app)",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            raw_bytes = resp.read(500_000)  # 500KB cap for Render free RAM
            charset = resp.headers.get_content_charset() or "utf-8"
        raw_text = raw_bytes.decode(charset, errors="ignore")

        if "text/plain" in content_type:
            title = url
            text = raw_text[:4000]
        elif "html" in content_type or raw_text.lstrip().lower().startswith("<!doctype html") or "<html" in raw_text[:500].lower():
            title, text = _extract_html_text(raw_text)
            text = text[:4000]
        else:
            return {
                "status": "error",
                "message": f"Unsupported content type: {content_type or 'unknown'}",
            }

        if not text:
            return {"status": "error", "message": "No readable text found on this page."}

        return {
            "status": "success",
            "url": url,
            "title": title[:200],
            "content": text,
        }
    except urllib.error.HTTPError as e:
        return {"status": "error", "message": f"HTTP {e.code} while reading URL."}
    except Exception as e:
        return {"status": "error", "message": f"Failed to read URL: {e}"}


# ============================================================
# MODEL SELECTION & GROQ HELPERS
# ============================================================

def get_available_models():
    global _available_models
    if _available_models is not None:
        return _available_models
    if not client:
        return []
    try:
        _available_models = [m.id for m in client.models.list().data if getattr(m, "id", None)]
        return _available_models
    except Exception:
        return []


def choose_models():
    available = get_available_models()
    preferred = []
    for m in [PRIMARY_GROQ_MODEL, FALLBACK_GROQ_MODEL, "llama-3.3-70b-versatile"]:
        if m and m not in preferred:
            preferred.append(m)
    if available:
        aset = set(available)
        selected = [m for m in preferred if m in aset]
        if selected:
            return selected
        strong = [m for m in available if any(x in m for x in ("gpt-oss", "llama-3.3", "llama-3.1-70b"))]
        if strong:
            return strong[:3]
    return preferred


def clean_response(text):
    if not text:
        return ""
    text = str(text).strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"^\s*(assistant|zenthor)\s*:\s*", "", text, flags=re.IGNORECASE)
    return text.strip()


def build_system_prompt():
    prompt = str(SYSTEM_PROMPT or "").strip()
    prompt += """

============================================================
TOOL USAGE GUIDE (IMPORTANT)
============================================================

You have these tools:
1. web_search(query) - search Google for live/current information.
2. read_url(url) - read the full text of a webpage.
3. send_email(...) - stage an email for user approval (does NOT send directly).

When the user asks about current news, prices, rankings, weather, recent releases,
or anything time-sensitive/uncertain:
1) Call web_search first.
2) Pick the most relevant URL(s) from the results and call read_url to read them.
3) Then answer clearly, citing sources like [1], [2] or the URL.
4) Never claim you browsed the web directly.

Do not call tools unnecessarily for simple general knowledge questions.
"""
    return prompt


def _ask_groq(messages, temperature=DEFAULT_TEMPERATURE):
    if not client:
        return None, "GROQ_API_KEY is not set."
    errors = []
    for model_name in choose_models():
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                max_tokens=DEFAULT_MAX_TOKENS,
            )
            if resp and resp.choices and resp.choices[0].message.content:
                return resp.choices[0].message.content, None
        except Exception as e:
            errors.append(f"{model_name}: {e}")
    return None, "Groq failed: " + " | ".join(errors[-2:])


def _ask_groq_agent(messages, temperature=FACTUAL_TEMPERATURE):
    if not client:
        return None, "GROQ_API_KEY is not set."
    errors = []
    for model_name in choose_models():
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                max_tokens=DEFAULT_MAX_TOKENS,
                tools=TOOLS,
                tool_choice="auto",
            )
            if resp and resp.choices:
                return resp.choices[0].message, None
        except Exception as e:
            errors.append(f"{model_name}: {e}")
    return None, "Groq agent failed: " + " | ".join(errors[-2:])


# ============================================================
# AGENT LOOP
# ============================================================

def _exec_tool_local(tool_name, args, fallback_executor):
    if tool_name == "web_search":
        return run_web_search_tool(args.get("query", ""))
    if tool_name == "read_url":
        return run_read_url_tool(args.get("url", ""))
    if fallback_executor is not None:
        return fallback_executor(tool_name, args)
    return {"status": "error", "message": f"Unknown tool: {tool_name}"}


def _run_agent_loop(messages, tool_executor, base_temperature=DEFAULT_TEMPERATURE):
    max_iterations = max(5, MAX_AGENT_ITERATIONS or 4)

    for iteration in range(max_iterations):
        temp = FACTUAL_TEMPERATURE if iteration > 0 else base_temperature
        message_obj, error = _ask_groq_agent(messages, temperature=temp)

        if error:
            if iteration == 0:
                fb, fb_err = _ask_groq(messages, temperature=temp)
                if fb:
                    return fb, None
                return None, fb_err
            return None, error

        tool_calls = getattr(message_obj, "tool_calls", None)
        if not tool_calls:
            content = (message_obj.content or "").strip()
            return (content, None) if content else (None, "Empty response.")

        messages.append({
            "role": "assistant",
            "content": message_obj.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in tool_calls
            ],
        })

        for tc in tool_calls:
            tool_name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except Exception:
                args = {}
            print(f"🔧 Tool: {tool_name} | args: {args}")
            try:
                result = _exec_tool_local(tool_name, args, tool_executor)
            except Exception as e:
                result = {"status": "error", "message": f"Tool error: {e}"}
            print(f"📋 Result: {str(result)[:200]}")
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    return None, "Agent exceeded max iterations."


# ============================================================
# MAIN AI ENGINE
# ============================================================

def ask_ai(
    user_question,
    chat_history=None,
    context_text=None,
    use_rag=True,
    tool_executor=None,
    user_id=None,
):
    try:
        if not GROQ_API_KEY:
            return "GROQ_API_KEY is not set."

        final_question = str(user_question or "").strip()
        if not final_question:
            return "Please enter a message."

        # RAG only if no explicit document context_text
        rag_context = ""
        if RAG_AVAILABLE and use_rag and not context_text and rag is not None:
            try:
                rag_context = rag.get_context(final_question, top_k=4, user_id=user_id) or ""
                if rag_context:
                    print("RAG SEARCH SUCCESS")
            except Exception as e:
                print(f"RAG ERROR: {e}")

        # Dynamic temperature
        if rag_context or context_text or needs_web_search(final_question):
            base_temperature = FACTUAL_TEMPERATURE
        else:
            base_temperature = DEFAULT_TEMPERATURE

        messages = [{"role": "system", "content": build_system_prompt()}]

        if chat_history:
            for msg in chat_history[-MAX_HISTORY_MESSAGES:]:
                if isinstance(msg, dict) and msg.get("role") in ("user", "assistant") and msg.get("content"):
                    messages.append({"role": msg["role"], "content": str(msg["content"])})

        final_prompt = final_question
        if context_text:
            final_prompt = f"""DOCUMENT CONTEXT:
{str(context_text)[:12000]}

User request:
{final_question}"""
        elif rag_context:
            final_prompt = f"""RETRIEVED DOCUMENT CONTEXT:
{rag_context}

User request:
{final_question}"""

        messages.append({"role": "user", "content": final_prompt})

        if tool_executor is not None:
            answer, error = _run_agent_loop(messages, tool_executor, base_temperature=base_temperature)
        else:
            answer, error = _ask_groq(messages, temperature=base_temperature)

        if error:
            return f"Zenthor could not respond. Error: {error}"
        return clean_response(answer)
    except Exception as e:
        return f"An error occurred in Zenthor: {e}"


def refresh_models():
    global _available_models
    _available_models = None
    return get_available_models()
