# ============================================================
# ZENTHOR - AI BRAIN (v7.16)
# Built-in get_weather(city) Tool + create_watch Tool
# Tools: get_weather, web_search, read_url, http_fetch_json,
#        run_python, create_artifact_file, send_email, create_watch
# ============================================================

import ast
import html
import ipaddress
import json
import re
import socket
import subprocess
import sys
import time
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
    GITHUB_TOKEN,
)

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
# AGENT TOOLS (8 Tools - added create_watch)
# ============================================================

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Get current weather and up to 3-day forecast for any city worldwide. "
                "Use automatically when user asks about weather/temperature/forecast. "
                "User only gives city name; do NOT ask user for API URLs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "City name, e.g. Dhaka, Delhi, New York"},
                    "days": {"type": "integer", "description": "Forecast days (1 to 3), default 3"},
                },
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search Google for live/current information, news, prices. Returns titles, snippets, URLs.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_url",
            "description": "Read main text content of a webpage URL.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "http_fetch_json",
            "description": (
                "Fetch live structured data from a public JSON API or RSS feed. "
                "For GitHub repository search, per_page is automatically capped to 5."
            ),
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "Run short safe Python for exact math/data analysis. "
                "Write code in ONE SINGLE LINE using semicolons (;). "
                "NO newlines, NO triple quotes, NO raw JSON pasted inside. "
                "Always print() final result. "
                "Allowed imports: math, statistics, json, re, datetime, collections, itertools, fractions, decimal, csv, io."
            ),
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_artifact_file",
            "description": "Create downloadable HTML/CSV/SVG/MD/JSON/TXT file and return public URL. Keep content concise.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string"},
                    "content_type": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["filename", "content_type", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": "Stage an email proposal for user confirmation. Does NOT send directly.",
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
    {
        "type": "function",
        "function": {
            "name": "create_watch",
            "description": (
                "Create a background watch that runs every 15 minutes and emails the user when a condition is met. "
                "Use when user says 'alert me', 'tell me when', 'notify me if', 'keep checking', "
                "'খেয়াল রাখো', 'জানিও যখন', etc. "
                "IMPORTANT: You MUST have a notify_email. If the user did NOT give an email address, "
                "ASK them for it first (do NOT create the watch without it). "
                "Supported types: "
                "'weather' (needs city + at least one of temp_below / temp_above / condition), "
                "'keyword' (needs keyword, optional query; looks for keyword in latest web results). "
                "Examples: "
                "'tell me if Dhaka temp drops below 20°C, email x@y.com' -> watch_type=weather, city=Dhaka, temp_below=20, notify_email=x@y.com; "
                "'notify me when there is news about Nvidia, email x@y.com' -> watch_type=keyword, keyword=Nvidia, notify_email=x@y.com."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "watch_type": {"type": "string", "enum": ["weather", "keyword"], "description": "Type of watch to create"},
                    "notify_email": {"type": "string", "description": "Email to notify. Ask user if missing. Required."},
                    "city": {"type": "string", "description": "City name (for weather watch)"},
                    "temp_below": {"type": "number", "description": "Trigger when temperature drops below this (Celsius)"},
                    "temp_above": {"type": "number", "description": "Trigger when temperature rises above this (Celsius)"},
                    "condition": {"type": "string", "description": "Trigger when weather condition matches (e.g. rain, clear, cloud)"},
                    "keyword": {"type": "string", "description": "Word/phrase to look for (for keyword watch)"},
                    "query": {"type": "string", "description": "Search query to run (defaults to keyword)"},
                },
                "required": ["watch_type", "notify_email"],
            },
        },
    },
]


# ============================================================
# INTENT HELPERS
# ============================================================

CURRENT_KEYWORDS = [
    "latest", "today", "current", "now", "recent", "news", "update",
    "price", "cost", "worth", "net worth", "salary", "market cap",
    "valuation", "score", "ranking", "weather", "temperature", "forecast", "release date",
    "আজ", "এখন", "বর্তমান", "সর্বশেষ", "খবর", "আপডেট", "দাম",
    "মূল্য", "আবহাওয়া", "তাপমাত্রা", "স্কোর", "র‍্যাংক",
    "noticia", "noticias", "hoy", "precio", "clima", "temperatura", "أخبار", "اليوم", "الطقس",
]

EMAIL_ACTION_HINTS = [
    "email", "e-mail", "eamil", "imeil", "gmail", "mail", "send email",
    "ইমেইল", "মেইল", "চিঠি", "correo", "رسالة",
]

DATA_ACTION_HINTS = [
    "calculate", "compute", "sum", "average", "percentage", "percent",
    "statistics", "csv", "json", "api", "rss", "github", "report",
    "chart", "table", "download", "export", "artifact", "file", "compare", "comparison",
    "হিসাব", "গণনা", "গড়", "শতাংশ", "রিপোর্ট", "টেবিল", "ডাউনলোড", "তুলনা",
]


def needs_web_search(question: str) -> bool:
    if not question:
        return False
    t = str(question).lower()
    if any(k in t for k in CURRENT_KEYWORDS):
        return True
    if re.search(r"\b(search|google|web|look up|find out)\b|গুগলে|সার্চ", t):
        return True
    return False


def looks_like_email_action(question: str) -> bool:
    t = str(question or "").lower()
    if any(h in t for h in EMAIL_ACTION_HINTS):
        return True
    if any(w in t for w in ("formal", "banglai", "bangla", "draft", "likho", "লিখো")):
        return True
    return False


def looks_like_data_action(question: str) -> bool:
    t = str(question or "").lower()
    return any(h in t for h in DATA_ACTION_HINTS)


def is_bangla_like(text: str) -> bool:
    return bool(re.search(r"[\u0980-\u09FF]", text or "")) or bool(
        re.search(r"\b(koro|pathao|likho|chai|daw|bolo|kemne|keno|hoyeche|amar)\b", (text or "").lower())
    )


def friendly_busy_message(user_question: str) -> str:
    if is_bangla_like(user_question):
        return (
            "একটু বেশি রিকোয়েস্ট হয়ে গেছে, তাই সার্ভার সাময়িকভাবে ব্যস্ত। "
            "অনুগ্রহ করে ৩০–৬০ সেকেন্ড পর আবার একই প্রশ্ন করুন। 🙏"
        )
    return (
        "Too many requests right now, so the AI service is temporarily busy. "
        "Please try again in 30–60 seconds. 🙏"
    )


def friendly_tool_fail_message(user_question: str) -> str:
    if is_bangla_like(user_question):
        return (
            "দুঃখিত, বাইরের ডেটা সার্ভিস এই মুহূর্তে রেট-লিমিটে আটকে গেছে। "
            "অনুগ্রহ করে ১ মিনিট পর আবার চেষ্টা করুন, অথবা একটু ছোট করে জিজ্ঞেস করুন।"
        )
    return (
        "Sorry, the external data service is rate-limited right now. "
        "Please try again in about a minute, or ask a slightly simpler question."
    )


# ============================================================
# SAFE URL & FETCH (Auto GitHub Token + per_page=5)
# ============================================================

def _is_safe_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False, "Only http/https URLs allowed."
        host = parsed.hostname
        if not host or host.lower() in ("localhost", "127.0.0.1", "::1"):
            return False, "Local URLs not allowed."
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False, "Internal/private URLs blocked."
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


def _auto_fix_url_for_tokens(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if host == "api.github.com" and "/search/" in parsed.path:
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                per_page = int((qs.get("per_page") or ["0"])[0])
            except Exception:
                per_page = 0
            if per_page <= 0 or per_page > 5:
                qs["per_page"] = ["5"]
                new_query = urllib.parse.urlencode(qs, doseq=True)
                return urllib.parse.urlunparse(parsed._replace(query=new_query))
    except Exception:
        pass
    return url


def _fetch_url_bytes(url: str, accept: str, max_bytes: int = 300_000, timeout: int = 12):
    safe, reason = _is_safe_url(url)
    if not safe:
        return None, None, None, reason

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; ZenthorBot/1.0)",
        "Accept": accept,
    }

    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host == "api.github.com" and GITHUB_TOKEN:
            headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
    except Exception:
        pass

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ct = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(max_bytes)
            charset = resp.headers.get_content_charset() or "utf-8"
        return raw, ct, charset, ""
    except urllib.error.HTTPError as e:
        extra = ""
        try:
            body = e.read().decode("utf-8", errors="ignore")[:200]
            if body:
                extra = f" | {body}"
        except Exception:
            pass
        if e.code == 403 and "api.github.com" in (url or "").lower():
            return None, None, None, "HTTP 403 (GitHub API rate limit). Do NOT retry this URL."
        return None, None, None, f"HTTP {e.code}{extra}"
    except Exception as e:
        return None, None, None, f"Fetch failed: {e}"


# ============================================================
# BUILT-IN GET_WEATHER TOOL
# ============================================================

def _weather_via_wttr(city: str, days: int = 3):
    encoded = urllib.parse.quote(city.strip())
    url = f"https://wttr.in/{encoded}?format=j1"
    raw_bytes, content_type, charset, err = _fetch_url_bytes(
        url, "application/json, text/plain, */*", max_bytes=200_000, timeout=10
    )
    if err:
        return None, err
    try:
        data = json.loads(raw_bytes.decode(charset or "utf-8", errors="ignore"))
    except Exception as e:
        return None, f"wttr JSON parse error: {e}"

    current = (data.get("current_condition") or [{}])[0]
    desc = ""
    try:
        desc = (current.get("weatherDesc") or [{}])[0].get("value") or ""
    except Exception:
        pass

    forecast = []
    for day in (data.get("weather") or [])[: max(1, min(3, days))]:
        forecast.append({
            "date": day.get("date"),
            "max_c": day.get("maxtempC"),
            "min_c": day.get("mintempC"),
        })

    return {
        "status": "success",
        "city": city,
        "source": "wttr.in",
        "current": {
            "temp_c": current.get("temp_C"),
            "feels_like_c": current.get("FeelsLikeC"),
            "condition": desc,
            "humidity": current.get("humidity"),
            "wind_kmph": current.get("windspeedKmph"),
        },
        "forecast": forecast,
    }, ""


def _weather_via_open_meteo(city: str, days: int = 3):
    geo_url = (
        "https://geocoding-api.open-meteo.com/v1/search?name="
        + urllib.parse.quote(city.strip())
        + "&count=1&language=en&format=json"
    )
    raw, _, charset, err = _fetch_url_bytes(geo_url, "application/json", max_bytes=100_000, timeout=10)
    if err:
        return None, err
    try:
        geo = json.loads(raw.decode(charset or "utf-8", errors="ignore"))
        result = (geo.get("results") or [None])[0]
        if not result:
            return None, f"City not found: {city}"
        lat, lon = result["latitude"], result["longitude"]
        resolved_name = result.get("name") or city
        country = result.get("country") or ""
    except Exception as e:
        return None, f"Geocoding error: {e}"

    fc_url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,relative_humidity_2m,wind_speed_10m"
        f"&daily=temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days={max(1, min(3, days))}"
    )
    raw2, _, charset2, err2 = _fetch_url_bytes(fc_url, "application/json", max_bytes=100_000, timeout=10)
    if err2:
        return None, err2
    try:
        fc = json.loads(raw2.decode(charset2 or "utf-8", errors="ignore"))
    except Exception as e:
        return None, f"Forecast parse error: {e}"

    current = fc.get("current") or {}
    daily = fc.get("daily") or {}
    dates = daily.get("time") or []
    maxs = daily.get("temperature_2m_max") or []
    mins = daily.get("temperature_2m_min") or []

    forecast = []
    for i, d in enumerate(dates[: max(1, min(3, days))]):
        forecast.append({
            "date": d,
            "max_c": maxs[i] if i < len(maxs) else None,
            "min_c": mins[i] if i < len(mins) else None,
        })

    return {
        "status": "success",
        "city": f"{resolved_name}, {country}".strip(", "),
        "source": "open-meteo",
        "current": {
            "temp_c": current.get("temperature_2m"),
            "humidity": current.get("relative_humidity_2m"),
            "wind_kmph": current.get("wind_speed_10m"),
        },
        "forecast": forecast,
    }, ""


def run_get_weather_tool(city: str, days: int = 3) -> dict:
    city = (city or "").strip()
    if not city:
        return {"status": "error", "message": "City name is empty."}
    try:
        days = int(days or 3)
    except Exception:
        days = 3
    days = max(1, min(3, days))

    res, err = _weather_via_wttr(city, days)
    if res:
        return res
    res2, err2 = _weather_via_open_meteo(city, days)
    if res2:
        return res2
    return {
        "status": "error",
        "message": f"Could not fetch weather for '{city}'. wttr error: {err}; open-meteo error: {err2}",
    }


# ============================================================
# WEB SEARCH
# ============================================================

def _is_youtube_url(url: str) -> bool:
    u = (url or "").lower()
    return "youtube.com" in u or "youtu.be" in u


def _is_technical_raw_url(url: str) -> bool:
    u = (url or "").lower()
    return (
        "api.github.com" in u
        or "raw.githubusercontent.com" in u
        or u.endswith(".json")
    )


def _wants_video(query: str) -> bool:
    q = (query or "").lower()
    return any(k in q for k in ("youtube", "video", "watch", "ভিডিও", "টিউটোরিয়াল"))


def google_search(query: str) -> Optional[dict]:
    if not SERPER_API_KEY or not query:
        return None
    payload = {"q": query.strip(), "gl": SERPER_COUNTRY, "hl": SERPER_LANGUAGE, "num": SERPER_RESULTS}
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


def _filter_organic_results(organic: list, query: str) -> list:
    if not organic:
        return []
    if _wants_video(query):
        return organic[:SERPER_RESULTS]

    non_yt = [
        it for it in organic
        if not _is_youtube_url(it.get("link") or "")
        and not _is_technical_raw_url(it.get("link") or "")
    ]
    yt = [it for it in organic if _is_youtube_url(it.get("link") or "")]

    q = (query or "").lower()
    if "github" in q or "repository" in q or "repositories" in q or "repo" in q:
        gh = [it for it in non_yt if "github.com" in (it.get("link") or "").lower()]
        others = [it for it in non_yt if "github.com" not in (it.get("link") or "").lower()]
        non_yt = gh + others

    return (non_yt + yt)[:SERPER_RESULTS]


def format_search_results(data: dict, query: str = "") -> str:
    if not data:
        return ""
    parts = []
    kg = data.get("knowledgeGraph") or {}
    if kg:
        lines = [f"{k.title()}: {kg[k]}" for k in ("title", "type", "description") if kg.get(k)]
        if lines:
            parts.append("KNOWLEDGE GRAPH:\n" + "\n".join(lines))

    organic = _filter_organic_results(data.get("organic") or [], query)
    lines = []
    for i, item in enumerate(organic, 1):
        block = f"[{i}] {item.get('title') or ''}"
        if item.get("date"):
            block += f" ({item.get('date')})"
        if item.get("snippet"):
            block += f"\nSnippet: {item.get('snippet')}"
        if item.get("link"):
            block += f"\nURL: {item.get('link')}"
        lines.append(block)
    if lines:
        parts.append("SEARCH RESULTS:\n" + "\n\n".join(lines))
    return "\n\n".join(parts).strip()


def _extract_sources_from_serper(data: dict, query: str = "") -> list:
    organic = _filter_organic_results((data or {}).get("organic") or [], query)
    sources = []
    for item in organic:
        link = (item.get("link") or "").strip()
        if link and not _is_technical_raw_url(link):
            sources.append({
                "title": (item.get("title") or "").strip() or urllib.parse.urlparse(link).netloc,
                "url": link,
            })
    return sources


def run_web_search_tool(query: str) -> dict:
    query = (query or "").strip()
    if not query:
        return {"status": "error", "message": "Empty query."}
    data = google_search(query)
    if not data:
        return {"status": "error", "message": "Web search failed."}
    formatted = format_search_results(data, query)
    if not formatted:
        return {"status": "error", "message": "No results."}
    return {
        "status": "success",
        "query": query,
        "results": formatted[:3000],
        "sources": _extract_sources_from_serper(data, query),
    }


def run_read_url_tool(url: str) -> dict:
    url = (url or "").strip()
    if not url:
        return {"status": "error", "message": "Empty URL."}
    url = _auto_fix_url_for_tokens(url)
    raw_bytes, content_type, charset, err = _fetch_url_bytes(url, "text/html,text/plain;q=0.9,*/*;q=0.5")
    if err:
        return {"status": "error", "message": err}
    raw_text = raw_bytes.decode(charset, errors="ignore")
    if "text/plain" in (content_type or "") or url.lower().endswith((".md", ".txt")):
        title, text = url, raw_text[:2000]
    else:
        title, text = _extract_html_text(raw_text)
        text = text[:2000]
    if not text:
        return {"status": "error", "message": "No readable text."}
    return {"status": "success", "url": url, "title": title[:150], "content": text}


# ============================================================
# SMART JSON TRIMMER
# ============================================================

NOISE_KEYS = {
    "avatar_url", "gravatar_id", "node_id", "site_admin",
    "followers_url", "following_url", "gists_url", "starred_url",
    "subscriptions_url", "organizations_url", "repos_url",
    "events_url", "received_events_url", "forks_url", "keys_url",
    "collaborators_url", "teams_url", "hooks_url", "issue_events_url",
    "assignees_url", "branches_url", "tags_url", "blobs_url",
    "git_tags_url", "git_refs_url", "trees_url", "statuses_url",
    "languages_url", "stargazers_url", "contributors_url",
    "subscribers_url", "subscription_url", "commits_url",
    "git_commits_url", "comments_url", "issue_comment_url",
    "contents_url", "compare_url", "merges_url", "archive_url",
    "downloads_url", "issues_url", "pulls_url", "milestones_url",
    "notifications_url", "labels_url", "releases_url",
    "deployments_url", "git_url", "ssh_url", "clone_url", "svn_url",
    "homepage", "has_pages", "disabled", "archived", "visibility",
    "default_branch", "permissions", "private", "fork",
    "user_view_type", "incomplete_results", "total_count",
}

PRIORITY_KEYS = {
    "full_name", "name", "stargazers_count", "forks_count",
    "language", "description", "html_url", "updated_at", "pushed_at",
    "title", "url", "value", "temp", "temperature_2m_max",
    "temperature_2m_min", "time", "rates", "amount", "result",
}


def _trim_json_for_llm(obj, depth: int = 0, max_items: int = 5, max_keys: int = 12, max_str: int = 120):
    if depth > 4:
        return "..."
    if isinstance(obj, dict):
        trimmed = {}

        if "owner" in obj and isinstance(obj.get("owner"), dict):
            login = obj["owner"].get("login")
            if login:
                trimmed["owner_login"] = login

        for pk in PRIORITY_KEYS:
            if pk in obj:
                k_low = pk.lower()
                if k_low in NOISE_KEYS:
                    continue
                trimmed[pk] = _trim_json_for_llm(obj[pk], depth + 1, max_items, max_keys, max_str)

        kept = len(trimmed)
        for k, v in obj.items():
            k_str = str(k)
            k_low = k_str.lower()
            if k_str in trimmed or k_low == "owner":
                continue
            if k_low in NOISE_KEYS:
                continue
            if k_low.endswith("_url") and k_low not in ("html_url", "url"):
                continue
            if kept >= max_keys:
                trimmed["..."] = "truncated"
                break
            trimmed[k_str[:40]] = _trim_json_for_llm(v, depth + 1, max_items, max_keys, max_str)
            kept += 1

        return trimmed

    if isinstance(obj, list):
        items = [
            _trim_json_for_llm(v, depth + 1, max_items, max_keys, max_str)
            for v in obj[:max_items]
        ]
        if len(obj) > max_items:
            items.append(f"... ({len(obj) - max_items} more)")
        return items

    if isinstance(obj, str):
        return obj[:max_str] + "..." if len(obj) > max_str else obj

    return obj


def _extract_rss_xml(raw_text: str) -> str:
    items = re.findall(r"<(item|entry)[^>]*>(.*?)</\1>", raw_text, flags=re.I | re.S)
    lines = []
    for _, body in items[:6]:
        t = re.search(r"<title[^>]*>(.*?)</title>", body, flags=re.I | re.S)
        l = re.search(r"<link[^>]*>(.*?)</link>", body, flags=re.I | re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", t.group(1))).strip() if t else ""
        link = html.unescape(re.sub(r"<[^>]+>", "", l.group(1))).strip() if l else ""
        lines.append(f"- {title}" + (f"\n  URL: {link}" if link else ""))
    return "\n".join(lines)[:2000] if lines else raw_text[:1800]


def run_http_fetch_json_tool(url: str) -> dict:
    url = (url or "").strip()
    if not url:
        return {"status": "error", "message": "Empty URL."}

    url = _auto_fix_url_for_tokens(url)

    raw_bytes, content_type, charset, err = _fetch_url_bytes(
        url, "application/json, application/rss+xml, application/xml, text/plain, */*"
    )
    if err:
        return {"status": "error", "message": err, "hint": "Do NOT retry the same URL if HTTP 403/404."}

    raw_text = raw_bytes.decode(charset, errors="ignore").strip()
    if not raw_text:
        return {"status": "error", "message": "Empty response."}

    try:
        parsed = json.loads(raw_text)
        trimmed = _trim_json_for_llm(parsed)
        pretty = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
        if len(pretty) > 2500:
            pretty = pretty[:2500] + "...[truncated]"
        return {
            "status": "success",
            "url": url,
            "content_type": "json",
            "data": pretty,
            "hint": (
                "Compact trimmed JSON with priority fields like full_name and stargazers_count preserved. "
                "Do NOT paste raw JSON into run_python. Use extracted values in ONE single-line Python."
            ),
        }
    except Exception:
        pass

    if "<rss" in raw_text.lower() or "<feed" in raw_text.lower() or "<rdf" in raw_text.lower():
        return {
            "status": "success",
            "url": url,
            "content_type": "rss/xml",
            "data": _extract_rss_xml(raw_text),
        }

    if "<html" in raw_text[:500].lower():
        title, text = _extract_html_text(raw_text)
        return {
            "status": "success",
            "url": url,
            "content_type": "html",
            "title": title[:150],
            "data": text[:1800],
        }

    return {
        "status": "success",
        "url": url,
        "content_type": content_type or "text",
        "data": raw_text[:1800],
    }


# ============================================================
# SAFE RUN_PYTHON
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
    if not code or len(code) > 3000:
        return False, "Code empty or too long. Keep it short (one line)."
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return False, f"Syntax error: {e}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_PY_IMPORTS:
                    return False, f"Import not allowed: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] not in ALLOWED_PY_IMPORTS:
                return False, f"Import not allowed: {node.module}"
        elif isinstance(node, ast.Name) and node.id in BANNED_PY_NAMES:
            return False, f"Banned name: {node.id}"
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False, "Dunder attribute not allowed."
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_PY_NAMES:
            return False, f"Banned call: {node.func.id}"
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
        return {"status": "error", "message": "Python timed out."}
    except Exception as e:
        return {"status": "error", "message": f"Run failed: {e}"}

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0 and not stdout:
        return {"status": "error", "message": f"Python error: {stderr[:800]}"}
    if not stdout:
        return {"status": "error", "message": "Nothing printed. Use print(...)."}
    return {"status": "success", "stdout": stdout[:1500], "stderr": stderr[:400] if stderr else ""}


# ============================================================
# MODEL SELECTION & GROQ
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
    for m in [
        PRIMARY_GROQ_MODEL,
        FALLBACK_GROQ_MODEL,
        "llama-3.3-70b-versatile",
        "qwen/qwen3-32b",
        "llama-3.1-8b-instant",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]:
        if m and m not in preferred:
            preferred.append(m)

    if available:
        aset = set(available)
        selected = [m for m in preferred if m in aset]
        if selected:
            return selected[:4]
    return preferred[:4]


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
TOOL GUIDE (NATURAL USER QUERIES - NO URL NEEDED)
============================================================

Normal users do NOT know API URLs, JSON, or Python. They ask naturally in any language.
Automatically choose the right tool without asking the user for URLs or technical details.

1. get_weather(city, days=3) -> current weather + 3-day forecast.
   Use automatically when user asks about weather/temperature/forecast in any language.

2. web_search(query) -> live Google results for news/current events.

3. read_url(url) -> read main text of a webpage.

4. http_fetch_json(url) -> compact structured API/RSS data.

5. run_python(code) -> exact math/data comparison/analysis.
   Write Python in ONE SINGLE LINE using semicolons (;). No newlines or raw JSON.
   Always print() the result. Allowed imports ONLY: math, statistics, json, re, datetime, collections, itertools, fractions, decimal, csv, io.

6. create_artifact_file(filename, content_type, content) -> downloadable HTML/CSV/SVG/MD file + URL.

7. send_email(to_email, subject, body) -> stage email proposal (requires user confirmation).

8. create_watch(watch_type, notify_email, ...) -> create a background watch that checks every 15 minutes and emails when triggered.
   - watch_type='weather' -> needs city + (temp_below OR temp_above OR condition)
   - watch_type='keyword' -> needs keyword (optional query) - searches web for the keyword
   - IMPORTANT: notify_email is REQUIRED. If the user did NOT provide an email in this conversation,
     ASK them for it first. NEVER invent an email. NEVER create a watch without it.
   - Examples that SHOULD trigger create_watch:
     * "Tell me if Dhaka temp drops below 20°C, email me at x@y.com"
     * "Notify me when there's news about Nvidia, email x@y.com"
     * "ঢাকার তাপমাত্রা ১৫-এর নিচে নামলে ইমেইল করো, amar email x@y.com"

OUTPUT & SOURCES RULES:
- NEVER show raw API URLs (like api.github.com or wttr.in) in final Sources.
- Cite human-friendly links only (github.com, official docs, articles).
- If a tool returns HTTP 429/403/rate limit, do NOT retry blindly. Tell the user politely in their language.
"""
    return prompt


def _is_rate_limit_error(err: str) -> bool:
    e = (err or "").lower()
    return "429" in e or "rate_limit_exceeded" in e or "rate limit reached" in e


def _ask_groq(messages, temperature=DEFAULT_TEMPERATURE):
    if not client:
        return None, "GROQ_API_KEY not set."
    errors = []
    models = choose_models()
    for idx, model_name in enumerate(models):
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
            err_str = str(e)
            errors.append(f"{model_name}: {err_str[:200]}")
            if _is_rate_limit_error(err_str) and idx < len(models) - 1:
                time.sleep(0.5)
                continue
    return None, "Groq failed: " + " | ".join(errors[-2:])


def _ask_groq_agent(messages, temperature=FACTUAL_TEMPERATURE):
    if not client:
        return None, "GROQ_API_KEY not set."
    errors = []
    models = choose_models()
    for idx, model_name in enumerate(models):
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                max_tokens=DEFAULT_MAX_TOKENS,
                tools=TOOLS,
                tool_choice="auto",
                parallel_tool_calls=False,
            )
            if resp and resp.choices:
                return resp.choices[0].message, None
        except Exception as e:
            err_str = str(e)
            errors.append(f"{model_name}: {err_str[:250]}")
            print(f"❌ Agent error ({model_name}): {err_str[:220]}")
            if _is_rate_limit_error(err_str) and idx < len(models) - 1:
                time.sleep(0.5)
                continue
    return None, "Groq agent failed: " + " | ".join(errors[-3:])


# ============================================================
# CLEAN SOURCE FOOTER
# ============================================================

def _dedupe_sources(sources: list) -> list:
    seen, result = set(), []
    for src in sources:
        url = (src.get("url") or "").strip()
        if not url or _is_technical_raw_url(url):
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        title = (src.get("title") or "").strip() or urllib.parse.urlparse(url).netloc
        result.append({"title": re.sub(r"\s+", " ", title)[:100], "url": url})
    return result


def _footer_label_for_question(question: str) -> str:
    q_raw = question or ""
    q = q_raw.lower()
    if re.search(r"[\u0600-\u06FF]", q_raw):
        return "**المصادر:**"
    if re.search(r"[\u0980-\u09FF]", q_raw):
        return "**সূত্র:**"
    if any(h in q for h in ("¿", "qué", "noticia", "hoy", "correo", "mañana", "inteligencia", "últimas", "clima")):
        return "**Fuentes:**"
    if any(h in q for h in ("quelle", "aujourd", "bonjour", "nouvelles")):
        return "**Sources :**"
    if any(h in q for h in ("was ist", "heute", "nachrichten", "danke")):
        return "**Quellen:**"
    if re.search(r"[\u0900-\u097F]", q_raw):
        return "**स्रोत:**"
    return "**Sources:**"


def _append_source_footer(answer: str, sources: list, question: str = "") -> str:
    if not answer or not sources:
        return answer
    deduped = _dedupe_sources(sources)[:3]
    if not deduped:
        return answer
    missing = [s for s in deduped if s["url"] not in answer and s["url"].rstrip("/") not in answer]
    if not missing:
        return answer
    lines = ["", "---", _footer_label_for_question(question)]
    for src in missing:
        safe_title = src["title"].replace("[", "(").replace("]", ")")
        lines.append(f"- [{safe_title}]({src['url']})")
    return answer.rstrip() + "\n" + "\n".join(lines)


# ============================================================
# AGENT LOOP
# ============================================================

def _exec_tool_local(tool_name, args, fallback_executor):
    if tool_name == "get_weather":
        return run_get_weather_tool(args.get("city", ""), args.get("days", 3))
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


def _is_tool_parse_error(err: str) -> bool:
    e = (err or "").lower()
    return (
        "failed to parse tool call" in e
        or "tool_use_failed" in e
        or ("invalid_request_error" in e and "tool" in e)
    )


def _tool_signature(tool_name: str, args: dict) -> str:
    try:
        norm = json.dumps(args or {}, sort_keys=True, ensure_ascii=False)[:400]
    except Exception:
        norm = str(args)[:400]
    return f"{tool_name}:{norm}"


def _run_agent_loop(messages, tool_executor, base_temperature=DEFAULT_TEMPERATURE, user_question=""):
    max_iterations = max(5, min(8, (MAX_AGENT_ITERATIONS or 6) + 2))
    collected_sources = []
    read_urls_used = set()
    seen_tool_calls = set()
    retried_parse = 0
    rate_limited_once = False

    for iteration in range(max_iterations):
        temp = FACTUAL_TEMPERATURE if iteration > 0 else base_temperature
        message_obj, error = _ask_groq_agent(messages, temperature=temp)

        if error:
            if _is_rate_limit_error(error):
                if not rate_limited_once:
                    rate_limited_once = True
                    time.sleep(3)
                    continue
                return friendly_busy_message(user_question), None

            if _is_tool_parse_error(error) and retried_parse < 2:
                retried_parse += 1
                print(f"⚠️ Tool JSON parse error. Retry nudge #{retried_parse}")
                messages.append({
                    "role": "system",
                    "content": (
                        "TOOL FORMAT ERROR: Your last tool call arguments were invalid JSON. "
                        "Retry with STRICT valid JSON. "
                        "For run_python: ONE SINGLE LINE with semicolons (;), no newlines, no raw JSON. "
                        "Call only ONE tool at a time."
                    ),
                })
                continue

            if _is_tool_parse_error(error):
                messages.append({
                    "role": "system",
                    "content": (
                        "Tool formatting failed. Do NOT call tools. "
                        "Give a short clear answer in user's language using already available data."
                    ),
                })
                fb, _ = _ask_groq(messages, temperature=FACTUAL_TEMPERATURE)
                if fb:
                    return _append_source_footer(fb, collected_sources, user_question), None
                return friendly_tool_fail_message(user_question), None

            if iteration == 0:
                fb, fb_err = _ask_groq(messages, temperature=temp)
                return (fb, None) if fb else (friendly_busy_message(user_question), None)
            return friendly_tool_fail_message(user_question), None

        tool_calls = getattr(message_obj, "tool_calls", None)
        if not tool_calls:
            content = (message_obj.content or "").strip()
            if not content:
                return None, "Empty response."
            final_sources = (
                [s for s in collected_sources if s["url"] in read_urls_used]
                if read_urls_used
                else collected_sources
            )
            return _append_source_footer(content, final_sources, user_question), None

        messages.append({
            "role": "assistant",
            "content": message_obj.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in tool_calls
            ],
        })

        for tc in tool_calls:
            tool_name = tc.function.name
            raw_args = tc.function.arguments or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception as e:
                print(f"⚠️ Local JSON parse error: {e}")
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "status": "error",
                        "message": "Invalid JSON in tool arguments. Use short valid JSON on one line.",
                    }),
                })
                continue

            sig = _tool_signature(tool_name, args)
            if sig in seen_tool_calls:
                print(f"⛔ Duplicate tool call blocked: {tool_name}")
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({
                        "status": "error",
                        "message": (
                            "Duplicate call blocked. You already tried this exact tool+args and it failed. "
                            "Do NOT retry it. Summarize what you know or tell the user politely to try later."
                        ),
                    }),
                })
                continue
            seen_tool_calls.add(sig)

            print(f"🔧 Tool: {tool_name} | args: {str(args)[:160]}")
            try:
                result = _exec_tool_local(tool_name, args, tool_executor)
            except Exception as e:
                result = {"status": "error", "message": f"Tool error: {e}"}
            print(f"📋 Result: {str(result)[:160]}")

            if tool_name == "read_url" and isinstance(result, dict) and result.get("status") == "success":
                url = result.get("url")
                if url and not _is_technical_raw_url(url):
                    read_urls_used.add(url)
                    collected_sources.insert(0, {"title": result.get("title") or url, "url": url})
            elif tool_name == "web_search" and isinstance(result, dict) and result.get("status") == "success":
                collected_sources.extend(result.get("sources") or [])

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    print("⚠️ Max iterations reached. Asking model to summarize available data.")
    messages.append({
        "role": "system",
        "content": (
            "Max tool steps reached. Do NOT call any more tools. "
            "Give a concise, helpful answer in the user's language using the data already collected. "
            "If data was rate-limited, politely ask user to try again in a minute."
        ),
    })
    fb, _ = _ask_groq(messages, temperature=FACTUAL_TEMPERATURE)
    if fb:
        return _append_source_footer(fb, collected_sources, user_question), None
    return friendly_tool_fail_message(user_question), None


# ============================================================
# MAIN ENGINE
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
                rag_context = rag.get_context(final_question, top_k=3, user_id=user_id) or ""
            except Exception as e:
                print(f"RAG ERROR: {e}")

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
                    messages.append({"role": msg["role"], "content": str(msg["content"])[:1000]})

        final_prompt = final_question
        if context_text:
            final_prompt = f"DOCUMENT CONTEXT:\n{str(context_text)[:5000]}\n\nUser request:\n{final_question}"
        elif rag_context:
            final_prompt = f"RETRIEVED DOCUMENT CONTEXT:\n{rag_context[:2500]}\n\nUser request:\n{final_question}"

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
            return str(error)[:300]
        return clean_response(answer)
    except Exception as e:
        return f"An error occurred in Zenthor: {str(e)[:300]}"


def refresh_models():
    global _available_models
    _available_models = None
    return get_available_models()
