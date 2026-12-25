# ============================================================
# ZENTHOR - AI BRAIN (v7.8)
# Global Agentic Tools:
# web_search + read_url + http_fetch_json + run_python
# + create_artifact_file + send_email
# ============================================================

import ast
import html
import ipaddress
import json
import re
import socket
import subprocess
import sys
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
    EMAIL_DRAFT_TEMPERATURE,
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
# AGENT TOOLS (6 Tools)
# ============================================================

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search Google for current information, news, prices, recent updates, "
                "or facts you are unsure about. Returns titles, snippets, and URLs."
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
                "Open a webpage URL and read its main text content (HTML/plain text)."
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
            "name": "http_fetch_json",
            "description": (
                "Fetch live machine-readable data from a public JSON API, RSS/XML feed, "
                "or text endpoint (e.g., GitHub API, Wikipedia API, crypto/weather public APIs, news RSS). "
                "Use this instead of read_url when you need structured/live API data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full http/https API URL (may include query parameters)",
                    }
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "Run a short, safe Python snippet for exact math, statistics, data filtering, "
                "sorting, percentage, date math, or CSV/JSON data analysis. "
                "Always use print(...) to output the final result. "
                "Allowed modules: math, statistics, json, re, datetime, collections, itertools, fractions, decimal, csv, io."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Short Python code that prints the result",
                    }
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_artifact_file",
            "description": (
                "Create a downloadable file (HTML report, CSV table, SVG chart, Markdown, JSON, or TXT) "
                "and return a public download URL. Use when the user asks for a report, table, chart, "
                "export, or downloadable file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Suggested filename, e.g. ai_report.html, data.csv, chart.svg",
                    },
                    "content_type": {
                        "type": "string",
                        "description": "One of: html, csv, svg, md, json, txt",
                    },
                    "content": {
                        "type": "string",
                        "description": "Full file content",
                    },
                },
                "required": ["filename", "content_type", "content"],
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
# KEYWORDS / INTENT HELPERS
# ============================================================

CURRENT_KEYWORDS = [
    "latest", "today", "current", "now", "recent", "news", "update",
    "price", "cost", "worth", "net worth", "salary", "market cap",
    "valuation", "score", "ranking", "weather", "release date",
    "আজ", "এখন", "বর্তমান", "সর্বশেষ", "খবর", "আপডেট", "দাম",
    "মূল্য", "নেট ওয়ার্থ", "আবহাওয়া", "স্কোর", "র‍্যাংক",
    "noticia", "noticias", "hoy", "últimas", "ultimas", "precio",
    "أخبار", "اليوم", "آخر", "سعر", "الطقس",
]

EMAIL_ACTION_HINTS = [
    "email", "e-mail", "eamil", "imeil", "gmail", "mail",
    "send email", "send an email", "send mail",
    "ইমেইল", "মেইল", "চিঠি",
    "correo", "enviar", "رسالة", "بريد",
]

DATA_ACTION_HINTS = [
    "calculate", "compute", "sum", "average", "mean", "percentage", "percent",
    "statistics", "data analysis", "csv", "json", "api", "rss", "github",
    "report", "chart", "graph", "table", "download", "export", "artifact",
    "file", "pdf", "spreadsheet",
    "হিসাব", "গণনা", "গড়", "শতাংশ", "রিপোর্ট", "টেবিল", "চার্ট", "ডাউনলোড",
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


def looks_like_email_action(question: str) -> bool:
    if not question:
        return False
    t = str(question).lower()
    if any(h in t for h in EMAIL_ACTION_HINTS):
        return True
    if any(w in t for w in ("formal", "banglai", "bangla", "draft", "likho", "লিখো", "লেখো")):
        return True
    return False


def looks_like_data_action(question: str) -> bool:
    if not question:
        return False
    t = str(question).lower()
    return any(h in t for h in DATA_ACTION_HINTS)


# ============================================================
# WEB SEARCH (SERPER)
# ============================================================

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


def _extract_sources_from_serper(data: dict) -> list:
    sources = []
    organic = data.get("organic") or []
    for item in organic[:SERPER_RESULTS]:
        link = (item.get("link") or "").strip()
        title = (item.get("title") or "").strip()
        if link:
            sources.append({
                "title": title or urllib.parse.urlparse(link).netloc,
                "url": link,
            })
    return sources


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
    sources = _extract_sources_from_serper(data)
    return {
        "status": "success",
        "query": query,
        "results": formatted,
        "sources": sources,
        "hint": "Use read_url on the best URL(s) for full details. Cite with Markdown links.",
    }


# ============================================================
# SAFE URL + READ_URL + HTTP_FETCH_JSON
# ============================================================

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


def _fetch_url_bytes(url: str, accept: str, max_bytes: int = 500_000, timeout: int = 12):
    safe, reason = _is_safe_url(url)
    if not safe:
        return None, None, None, reason

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; ZenthorBot/1.0)",
            "Accept": accept,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            raw_bytes = resp.read(max_bytes)
            charset = resp.headers.get_content_charset() or "utf-8"
        return raw_bytes, content_type, charset, ""
    except urllib.error.HTTPError as e:
        return None, None, None, f"HTTP {e.code} while fetching URL."
    except Exception as e:
        return None, None, None, f"Failed to fetch URL: {e}"


def run_read_url_tool(url: str) -> dict:
    url = (url or "").strip()
    if not url:
        return {"status": "error", "message": "Empty URL."}

    raw_bytes, content_type, charset, err = _fetch_url_bytes(
        url,
        accept="text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
    )
    if err:
        return {"status": "error", "message": err}

    raw_text = raw_bytes.decode(charset, errors="ignore")

    if "text/plain" in (content_type or ""):
        title = url
        text = raw_text[:4000]
    elif (
        "html" in (content_type or "")
        or raw_text.lstrip().lower().startswith("<!doctype html")
        or "<html" in raw_text[:500].lower()
    ):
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


def _trim_json_for_llm(obj, depth: int = 0, max_items: int = 30, max_str: int = 1500):
    if depth > 6:
        return "..."
    if isinstance(obj, dict):
        trimmed = {}
        for idx, (k, v) in enumerate(obj.items()):
            if idx >= 60:
                trimmed["..."] = "truncated"
                break
            trimmed[str(k)[:80]] = _trim_json_for_llm(v, depth + 1, max_items, max_str)
        return trimmed
    if isinstance(obj, list):
        items = [_trim_json_for_llm(v, depth + 1, max_items, max_str) for v in obj[:max_items]]
        if len(obj) > max_items:
            items.append(f"... ({len(obj) - max_items} more items)")
        return items
    if isinstance(obj, str):
        if len(obj) > max_str:
            return obj[:max_str] + "..."
        return obj
    return obj


def _extract_rss_xml(raw_text: str) -> str:
    items = re.findall(r"<(item|entry)[^>]*>(.*?)</\1>", raw_text, flags=re.I | re.S)
    lines = []
    for _, body in items[:20]:
        t = re.search(r"<title[^>]*>(.*?)</title>", body, flags=re.I | re.S)
        l = re.search(r"<link[^>]*>(.*?)</link>", body, flags=re.I | re.S)
        d = re.search(r"<(pubDate|updated|published)[^>]*>(.*?)</\1>", body, flags=re.I | re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", t.group(1))).strip() if t else ""
        link = html.unescape(re.sub(r"<[^>]+>", "", l.group(1))).strip() if l else ""
        date = html.unescape(re.sub(r"<[^>]+>", "", d.group(2))).strip() if d else ""
        line = f"- {title}"
        if date:
            line += f" ({date})"
        if link:
            line += f"\n  URL: {link}"
        lines.append(line)
    return "\n".join(lines) if lines else raw_text[:3000]


def run_http_fetch_json_tool(url: str) -> dict:
    url = (url or "").strip()
    if not url:
        return {"status": "error", "message": "Empty URL."}

    raw_bytes, content_type, charset, err = _fetch_url_bytes(
        url,
        accept="application/json, application/rss+xml, application/xml, text/xml, text/plain, */*",
    )
    if err:
        return {"status": "error", "message": err}

    raw_text = raw_bytes.decode(charset, errors="ignore").strip()
    if not raw_text:
        return {"status": "error", "message": "Empty response from URL."}

    # Try JSON first
    try:
        parsed = json.loads(raw_text)
        trimmed = _trim_json_for_llm(parsed)
        pretty = json.dumps(trimmed, ensure_ascii=False, indent=2)
        if len(pretty) > 14000:
            pretty = pretty[:14000] + "\n... [truncated]"
        return {
            "status": "success",
            "url": url,
            "content_type": "json",
            "data": pretty,
        }
    except Exception:
        pass

    # Try RSS/XML
    if "<rss" in raw_text.lower() or "<feed" in raw_text.lower() or "<rdf" in raw_text.lower():
        extracted = _extract_rss_xml(raw_text)
        return {
            "status": "success",
            "url": url,
            "content_type": "rss/xml",
            "data": extracted[:8000],
        }

    # Fallback plain text / HTML text
    if "<html" in raw_text[:500].lower():
        title, text = _extract_html_text(raw_text)
        return {
            "status": "success",
            "url": url,
            "content_type": "html",
            "title": title[:200],
            "data": text[:6000],
        }

    return {
        "status": "success",
        "url": url,
        "content_type": content_type or "text",
        "data": raw_text[:6000],
    }


# ============================================================
# SAFE RUN_PYTHON TOOL
# ============================================================

ALLOWED_PY_IMPORTS = {
    "math", "statistics", "json", "re", "datetime",
    "collections", "itertools", "fractions", "decimal", "csv", "io",
}

BANNED_PY_NAMES = {
    "open", "__import__", "eval", "exec", "compile", "input",
    "globals", "locals", "vars", "dir", "getattr", "setattr", "delattr",
    "breakpoint", "exit", "quit",
    "os", "sys", "subprocess", "socket", "shutil", "pathlib",
    "urllib", "requests", "http", "ctypes", "pickle", "marshal",
    "importlib", "builtins",
}


def _validate_python_code(code: str) -> tuple[bool, str]:
    if not code or len(code) > 5000:
        return False, "Code is empty or too long (max 5000 chars)."

    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return False, f"Syntax error in Python code: {e}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_PY_IMPORTS:
                    return False, f"Import not allowed: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in ALLOWED_PY_IMPORTS:
                return False, f"Import not allowed: {node.module}"
        elif isinstance(node, ast.Name):
            if node.id in BANNED_PY_NAMES:
                return False, f"Banned name used: {node.id}"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                return False, "Dunder attribute access is not allowed."
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BANNED_PY_NAMES:
                return False, f"Banned function call: {node.func.id}"

    return True, ""


def run_python_tool(code: str) -> dict:
    code = str(code or "").strip()
    ok, reason = _validate_python_code(code)
    if not ok:
        return {"status": "error", "message": reason}

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=6,
            env={"PYTHONIOENCODING": "utf-8", "PATH": "/usr/bin:/bin"},
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "message": "Python code timed out after 6 seconds."}
    except Exception as e:
        return {"status": "error", "message": f"Failed to run Python: {e}"}

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    if proc.returncode != 0 and not stdout:
        return {
            "status": "error",
            "message": f"Python error: {stderr[:1500] or 'unknown error'}",
        }

    if not stdout and not stderr:
        return {
            "status": "error",
            "message": "Code ran successfully but printed nothing. Use print(...) to output the result.",
        }

    return {
        "status": "success",
        "stdout": stdout[:4000],
        "stderr": stderr[:1000] if stderr else "",
    }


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
TOOL USAGE GUIDE (GLOBAL AGENTIC WORKFLOWS)
============================================================

You have these tools:
1. web_search(query) - search Google for live/current information.
2. read_url(url) - read main text of a webpage (HTML/plain text).
3. http_fetch_json(url) - fetch live structured API/RSS/JSON data.
4. run_python(code) - execute short safe Python code for exact math/data analysis.
5. create_artifact_file(filename, content_type, content) - create downloadable HTML/CSV/SVG/MD/JSON/TXT file and return a public URL.
6. send_email(to_email, subject, body) - stage an email proposal (requires user confirmation).

WHEN TO USE WHICH TOOL:
- Current news/prices/rankings -> web_search then read_url on best links.
- Structured/live data (GitHub API, Wikipedia API, crypto/weather APIs, news RSS) -> http_fetch_json.
- Exact math, percentages, averages, sorting/filtering, JSON/CSV analysis -> run_python (ALWAYS print() the result).
- Reports, tables, charts, downloads -> create_artifact_file (HTML/CSV/SVG/MD/JSON/TXT) and share the returned URL.
- Emails -> send_email (only after drafting and safety checks; NEVER sends immediately).

MULTI-STEP AGENT EXAMPLES:
1) "Fetch top AI agent repos on GitHub and create a downloadable CSV report"
   -> http_fetch_json -> run_python -> create_artifact_file -> return link.
2) "Search latest AI news, compute count of today's stories, and draft an email to my co-founder with a summary"
   -> web_search -> read_url -> run_python (if needed) -> send_email (staged draft).

============================================================
SOURCE CITATION RULE (STRICT)
============================================================

When you use web_search / read_url / http_fetch_json:
1. ALWAYS include the source name AND a clickable Markdown link when available.
2. Do NOT write only "[1]" without a URL.
3. Never invent a URL or source. Only cite URLs that actually appeared in tool results.
4. Write source labels in the SAME language as the user's question.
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
# SOURCE FOOTER HELPERS
# ============================================================

def _dedupe_sources(sources: list) -> list:
    seen = set()
    result = []
    for src in sources:
        url = (src.get("url") or "").strip()
        if not url:
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        title = (src.get("title") or "").strip() or urllib.parse.urlparse(url).netloc
        title = re.sub(r"\s+", " ", title)[:120]
        result.append({"title": title, "url": url})
    return result


def _footer_label_for_question(question: str) -> str:
    q_raw = question or ""
    q = q_raw.lower()

    if re.search(r"[\u0600-\u06FF]", q_raw):
        return "**المصادر:**"
    if re.search(r"[\u0980-\u09FF]", q_raw):
        return "**সূত্র:**"

    spanish_hints = [
        "¿", "¡", "qué", "que es", "cuál", "cual", "noticia", "noticias",
        "hoy", "cómo", "como está", "escribe", "correo", "mañana",
        "gracias", "por favor", "inteligencia", "últimas", "ultimas",
        "cuéntame", "dime", "buscar", "busca",
    ]
    if any(h in q for h in spanish_hints):
        return "**Fuentes:**"

    if any(h in q for h in ("quelle", "aujourd", "bonjour", "merci", "nouvelles", "écris", "ecris")):
        return "**Sources :**"

    if any(h in q for h in ("was ist", "heute", "nachrichten", "danke", "bitte", "schreibe")):
        return "**Quellen:**"

    if re.search(r"[\u0900-\u097F]", q_raw):
        return "**स्रोत:**"

    return "**Sources:**"


def _append_source_footer(answer: str, sources: list, question: str = "") -> str:
    if not answer or not sources:
        return answer

    deduped = _dedupe_sources(sources)[:4]
    if not deduped:
        return answer

    missing = []
    for src in deduped:
        url = src["url"]
        if url not in answer and url.rstrip("/") not in answer:
            missing.append(src)

    if not missing:
        return answer

    label = _footer_label_for_question(question)
    footer_lines = ["", "---", label]
    for src in missing:
        safe_title = src["title"].replace("[", "(").replace("]", ")")
        footer_lines.append(f"- [{safe_title}]({src['url']})")

    return answer.rstrip() + "\n" + "\n".join(footer_lines)


# ============================================================
# AGENT LOOP
# ============================================================

def _exec_tool_local(tool_name, args, fallback_executor):
    if tool_name == "web_search":
        return run_web_search_tool(args.get("query", ""))
    if tool_name == "read_url":
        return run_read_url_tool(args.get("url", ""))
    if tool_name == "http_fetch_json":
        return run_http_fetch_json_tool(args.get("url", ""))
    if tool_name == "run_python":
        return run_python_tool(args.get("code", ""))
    if fallback_executor is not None:
        return fallback_executor(tool_name, args)
    return {"status": "error", "message": f"Unknown tool: {tool_name}"}


def _run_agent_loop(
    messages,
    tool_executor,
    base_temperature=DEFAULT_TEMPERATURE,
    user_question="",
):
    max_iterations = max(5, MAX_AGENT_ITERATIONS or 4)
    collected_sources = []
    read_urls_used = set()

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
            if not content:
                return None, "Empty response."
            final_sources = []
            if read_urls_used:
                final_sources = [s for s in collected_sources if s["url"] in read_urls_used]
            if not final_sources:
                final_sources = collected_sources
            content = _append_source_footer(content, final_sources, user_question)
            return content, None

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

            if tool_name == "read_url" and isinstance(result, dict) and result.get("status") == "success":
                url = result.get("url")
                if url:
                    read_urls_used.add(url)
                    collected_sources.insert(0, {
                        "title": result.get("title") or url,
                        "url": url,
                    })
            elif tool_name == "web_search" and isinstance(result, dict) and result.get("status") == "success":
                for src in result.get("sources") or []:
                    collected_sources.append(src)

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

        rag_context = ""
        if RAG_AVAILABLE and use_rag and not context_text and rag is not None:
            try:
                rag_context = rag.get_context(final_question, top_k=4, user_id=user_id) or ""
                if rag_context:
                    print("RAG SEARCH SUCCESS")
            except Exception as e:
                print(f"RAG ERROR: {e}")

        # Dynamic temperature
        if looks_like_email_action(final_question):
            base_temperature = EMAIL_DRAFT_TEMPERATURE
        elif rag_context or context_text or needs_web_search(final_question) or looks_like_data_action(final_question):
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
            answer, error = _run_agent_loop(
                messages,
                tool_executor,
                base_temperature=base_temperature,
                user_question=final_question,
            )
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
