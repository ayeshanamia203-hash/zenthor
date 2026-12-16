# ============================================================
# ZENTHOR - HORIZONTAL AI BRAIN (FIXED v7.1)
# Groq + Serper Google Search + RAG + Safe Function Calling
# ============================================================

import json
import re
import urllib.error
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
# RAG ENGINE (Safe Import)
# ============================================================

rag = None
RAG_AVAILABLE = False

try:
    from rag_engine import RAGEngine
    rag = RAGEngine(persist_directory=None)
    RAG_AVAILABLE = True
    print("RAG Engine loaded successfully (in-memory mode)")
except Exception as e:
    print(f"RAG Engine could not be loaded: {str(e)}")
    print("Zenthor will run without RAG functionality.")


# ============================================================
# GROQ CLIENT
# ============================================================

client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None


# ============================================================
# MODEL CACHE
# ============================================================

_available_models = None


# ============================================================
# AGENT TOOLS (Function Calling Schema)
# ============================================================

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": (
                "Stage an email proposal for user confirmation. "
                "This does NOT send immediately; the backend stores it as pending "
                "and only sends after the user explicitly confirms in the next turn. "
                "Call ONLY when you have recipient email, subject, and exact body."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to_email": {
                        "type": "string",
                        "description": "Recipient email address",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject line",
                    },
                    "body": {
                        "type": "string",
                        "description": "Email body text (plain text)",
                    },
                },
                "required": ["to_email", "subject", "body"],
            },
        },
    }
]


# ============================================================
# WEB SEARCH DETECTION (Tighter to reduce unnecessary search)
# ============================================================

CURRENT_KEYWORDS = [
    # English time-sensitive
    "latest", "today", "current", "currently", "now", "recent", "newest",
    "this week", "this month", "this year", "right now",
    "news", "update", "updates",
    "price", "cost", "worth", "net worth", "salary",
    "market cap", "stock price", "valuation", "valued at",
    "revenue", "funding", "raised",
    "score", "scores", "standings", "ranking", "rankings",
    "release date", "released", "launch", "launched",
    "weather", "forecast",
    "president", "prime minister", "election",

    # Bangla time-sensitive
    "আজ", "এখন", "বর্তমান", "বর্তমানে", "সর্বশেষ", "সাম্প্রতিক",
    "নতুন খবর", "খবর", "আপডেট", "দাম", "মূল্য",
    "বেতন", "সম্পদ", "নেট ওয়ার্থ", "স্কোর", "র‍্যাংক", "র‌্যাংক",
    "আবহাওয়া", "কত টাকা", "এই মুহূর্তে", "সর্বশেষ খবর",
    "মূল্যায়ন", "ভ্যালুয়েশন", "আয়", "রাজস্ব",
]

ACTION_KEYWORDS = [
    "email", "e-mail", "gmail", "mail", "send an email", "send email",
    "ইমেইল", "মেইল", "চিঠি পাঠাও", "পাঠাও", "পাঠিয়ে দাও",
]


def needs_web_search(question: str) -> bool:
    if not question:
        return False

    text = str(question).strip().lower()

    explicit_patterns = [
        r"\bsearch\b", r"\bgoogle\b", r"\bweb\b",
        r"\bonline\b", r"\binternet\b", r"\blook up\b", r"\bfind out\b",
        r"গুগলে", r"সার্চ", r"ওয়েবে", r"ইন্টারনেটে",
    ]
    for pattern in explicit_patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return True

    for keyword in CURRENT_KEYWORDS:
        if keyword in text:
            return True

    dynamic_patterns = [
        r"\bhow much\b.*\b(now|today|currently)\b",
        r"\bwho is\b.*\b(current|now|most|best|richest|top)\b",
        r"\bwhat is\b.*\b(current|now|today|most|best|richest|top)\b",
        r"\bwhat's\b.*\b(current|now|today|most|best|richest|top)\b",
        r"\bhow many\b.*\b(currently|today)\b",
        r"\b(most|best|top|largest|richest|highest)\b.*\b(valuable|ai|company|person|billionaire|world)\b",
        r"\b(20[2-9][0-9])\b.*\b(news|price|valuation|net worth|winner|score|release|update)\b",
        r"\b(news|price|valuation|net worth|winner|score|release|update)\b.*\b(20[2-9][0-9])\b",
        r"এখন.*কত", r"বর্তমানে.*কত", r"এখন.*কে", r"সবচেয়ে.*কে", r"সবচেয়ে.*কত",
    ]
    for pattern in dynamic_patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return True

    return False


def looks_like_email_action(question: str) -> bool:
    if not question:
        return False
    text = str(question).lower()
    return any(k in text for k in ACTION_KEYWORDS)


# ============================================================
# SERPER GOOGLE SEARCH
# ============================================================

def google_search(query: str) -> Optional[dict]:
    if not SERPER_API_KEY:
        return None

    query = (query or "").strip()
    if not query:
        return None

    payload = {
        "q": query,
        "gl": SERPER_COUNTRY,
        "hl": SERPER_LANGUAGE,
        "num": SERPER_RESULTS,
    }

    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        SERPER_ENDPOINT,
        data=data,
        method="POST",
        headers={
            "X-API-KEY": SERPER_API_KEY,
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8"))
    except Exception as e:
        print("SERPER SEARCH ERROR:", str(e))
        return None


# ============================================================
# FORMAT SEARCH RESULTS (with numbered sources for citation)
# ============================================================

def format_search_results(search_data: dict) -> str:
    if not search_data:
        return ""

    parts = []

    knowledge = search_data.get("knowledgeGraph") or {}
    if knowledge:
        kg_lines = []
        title = knowledge.get("title")
        description = knowledge.get("description")
        type_name = knowledge.get("type")

        if title:
            kg_lines.append(f"Name: {title}")
        if type_name:
            kg_lines.append(f"Type: {type_name}")
        if description:
            kg_lines.append(f"Description: {description}")

        for key, value in knowledge.items():
            if key in ["title", "description", "type", "imageUrl", "website"]:
                continue
            if isinstance(value, str):
                kg_lines.append(f"{key}: {value}")

        if kg_lines:
            parts.append("KNOWLEDGE GRAPH:\n" + "\n".join(kg_lines))

    organic = search_data.get("organic") or []
    result_lines = []
    for index, item in enumerate(organic[:SERPER_RESULTS], start=1):
        title = item.get("title") or ""
        snippet = item.get("snippet") or ""
        link = item.get("link") or ""
        date = item.get("date") or ""

        line = f"[{index}] {title}"
        if date:
            line += f" ({date})"
        if snippet:
            line += f"\nSnippet: {snippet}"
        if link:
            line += f"\nURL: {link}"
        result_lines.append(line)

    if result_lines:
        parts.append("GOOGLE SEARCH RESULTS:\n" + "\n\n".join(result_lines))

    answer_box = search_data.get("answerBox") or {}
    if answer_box:
        answer_parts = []
        for key in ["title", "answer", "snippet"]:
            value = answer_box.get(key)
            if value:
                answer_parts.append(f"{key}: {value}")
        if answer_parts:
            parts.append("GOOGLE ANSWER BOX:\n" + "\n".join(answer_parts))

    return "\n\n".join(parts).strip()


# ============================================================
# MODEL SELECTION (restricted fallback to strong text models)
# ============================================================

def get_available_models():
    global _available_models
    if _available_models is not None:
        return _available_models
    if not client:
        return []
    try:
        model_list = client.models.list()
        models = []
        for model in model_list.data:
            model_id = getattr(model, "id", None)
            if model_id:
                models.append(model_id)
        _available_models = models
        return models
    except Exception as e:
        print("MODEL LIST ERROR:", str(e))
        return []


def choose_models():
    available = get_available_models()

    preferred = []
    for m in [PRIMARY_GROQ_MODEL, FALLBACK_GROQ_MODEL, "llama-3.3-70b-versatile"]:
        if m and m not in preferred:
            preferred.append(m)

    if available:
        available_set = set(available)
        selected = [m for m in preferred if m in available_set]
        if selected:
            return selected
        # Only use strong text models from available, avoid tiny/random models
        strong_fallbacks = [
            m for m in available
            if any(x in m for x in ("gpt-oss", "llama-3.3", "llama-3.1-70b"))
        ]
        if strong_fallbacks:
            return strong_fallbacks[:3]

    return preferred


# ============================================================
# CLEAN RESPONSE
# ============================================================

def clean_response(text):
    if not text:
        return ""
    text = str(text).strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=(re.DOTALL | re.IGNORECASE))
    text = re.sub(r"^\s*(assistant|zenthor)\s*:\s*", "", text, flags=re.IGNORECASE)
    return text.strip()


# ============================================================
# BUILD SYSTEM PROMPT
# ============================================================

def build_system_prompt(web_context: str = ""):
    prompt = str(SYSTEM_PROMPT or "").strip()

    if web_context:
        prompt += """

============================================================
LIVE WEB CONTEXT
============================================================

The following information was retrieved from Google Search.

Use this information when answering the user's question.

IMPORTANT:

- Prefer recent and relevant results.
- Do not invent unsupported details.
- If the results conflict, explain the uncertainty.
- ALWAYS use words like "Currently", "As of today", or "Now" when presenting this real-time data.
- Cite sources using their [1], [2] numbers where relevant.

---------------- WEB RESULTS ----------------

""" + web_context + """

---------------- END WEB RESULTS ----------------
"""
    return prompt


# ============================================================
# ASK GROQ (plain, no tools)
# ============================================================

def _ask_groq(messages, temperature=DEFAULT_TEMPERATURE):
    if not client:
        return None, "GROQ_API_KEY is not set."

    models_to_try = choose_models()
    if not models_to_try:
        return None, "No available Groq model found."

    errors = []
    for model_name in models_to_try:
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                max_tokens=DEFAULT_MAX_TOKENS,
            )
            if response and response.choices:
                answer = response.choices[0].message.content
                if answer:
                    return answer, None
        except Exception as e:
            errors.append(f"{model_name}: {str(e)}")
            continue

    return None, "Could not get response from Groq models.\n" + "\n".join(errors[-3:])


# ============================================================
# ASK GROQ WITH TOOLS (agent mode)
# ============================================================

def _ask_groq_agent(messages, tools=TOOLS, temperature=FACTUAL_TEMPERATURE):
    if not client:
        return None, "GROQ_API_KEY is not set."

    models_to_try = choose_models()
    if not models_to_try:
        return None, "No available Groq model found."

    errors = []
    for model_name in models_to_try:
        try:
            response = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                max_tokens=DEFAULT_MAX_TOKENS,
                tools=tools,
                tool_choice="auto",
            )
            if response and response.choices:
                return response.choices[0].message, None
        except Exception as e:
            errors.append(f"{model_name}: {str(e)}")
            continue

    return None, "Could not get response from Groq models (agent).\n" + "\n".join(errors[-3:])


# ============================================================
# AGENT LOOP (Think -> Act -> Observe -> Repeat)
# ============================================================

def _run_agent_loop(messages, tool_executor, base_temperature=DEFAULT_TEMPERATURE):
    max_iterations = MAX_AGENT_ITERATIONS or 4

    for iteration in range(max_iterations):
        # After a tool result, use factual temperature for reliable finalization
        temp = FACTUAL_TEMPERATURE if iteration > 0 else base_temperature

        message_obj, error = _ask_groq_agent(messages, tools=TOOLS, temperature=temp)

        if error:
            if iteration == 0:
                print("Agent mode failed, falling back to plain chat:", error)
                fallback_answer, fallback_err = _ask_groq(messages, temperature=temp)
                if fallback_answer:
                    return fallback_answer, None
                return None, fallback_err
            return None, error

        tool_calls = getattr(message_obj, "tool_calls", None)

        if not tool_calls:
            content = (message_obj.content or "").strip()
            if content:
                return content, None
            return None, "Agent returned an empty response."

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
            raw_args = tc.function.arguments or "{}"
            try:
                args = json.loads(raw_args)
            except Exception:
                args = {}

            print(f"🔧 Tool call: {tool_name} | args: {args}")

            try:
                result = tool_executor(tool_name, args)
            except Exception as e:
                result = {"status": "error", "message": f"Tool error: {str(e)}"}

            print(f"📋 Tool result: {result}")

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    return None, "Agent exceeded maximum iterations without a final answer."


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

        final_question = str(user_question).strip() if user_question else ""
        if not final_question:
            return "Please enter a message."

        # 1. WEB SEARCH
        web_context = ""
        if needs_web_search(final_question):
            print("WEB SEARCH:", final_question)
            search_data = google_search(final_question)
            if search_data:
                web_context = format_search_results(search_data)
                print("WEB SEARCH SUCCESS")
            else:
                print("WEB SEARCH FAILED")

        # 2. RAG (only when no explicit document context_text is already provided)
        rag_context = ""
        if RAG_AVAILABLE and use_rag and not context_text and rag is not None:
            try:
                rag_docs = rag.get_context(final_question, top_k=4, user_id=user_id)
                if rag_docs:
                    rag_context = rag_docs
                    print("RAG SEARCH SUCCESS")
            except TypeError:
                # Backward compatibility with older RAGEngine
                try:
                    rag_docs = rag.get_context(final_question, top_k=4)
                    if rag_docs:
                        rag_context = rag_docs
                except Exception as e:
                    print(f"RAG SEARCH ERROR: {str(e)}")
            except Exception as e:
                print(f"RAG SEARCH ERROR: {str(e)}")

        # 3. DYNAMIC TEMPERATURE
        # Factual when search/RAG/document context is present or email action
        if web_context or rag_context or context_text or looks_like_email_action(final_question):
            base_temperature = FACTUAL_TEMPERATURE
        else:
            base_temperature = DEFAULT_TEMPERATURE

        # 4. BUILD SYSTEM PROMPT
        system_prompt = build_system_prompt(web_context)
        messages = [{"role": "system", "content": system_prompt}]

        # 5. HISTORY
        if chat_history:
            recent_history = chat_history[-MAX_HISTORY_MESSAGES:]
            for message in recent_history:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                content = message.get("content")
                if role not in ["user", "assistant"] or not content:
                    continue
                messages.append({"role": role, "content": str(content)})

        # 6. BUILD USER QUERY
        final_prompt = final_question
        if context_text:
            final_prompt = f"""
The user provided the following document context.

---------------- DOCUMENT ----------------
{str(context_text)[:12000]}
-------------- END DOCUMENT --------------

User's request:
{final_question}
"""
        elif rag_context:
            final_prompt = f"""
The following information was retrieved from the user's previously uploaded documents.

---------------- DOCUMENT CONTEXT ----------------
{rag_context}
-------------- END DOCUMENT CONTEXT --------------

User's request:
{final_question}
"""

        messages.append({"role": "user", "content": final_prompt})

        # 7. CALL GROQ (agent mode if tool_executor provided)
        if tool_executor is not None:
            answer, error = _run_agent_loop(
                messages,
                tool_executor,
                base_temperature=base_temperature,
            )
        else:
            answer, error = _ask_groq(messages, temperature=base_temperature)

        if error:
            return f"Zenthor could not respond. Error: {error}"

        return clean_response(answer)

    except Exception as e:
        return f"An error occurred in Zenthor: {str(e)}"


# ============================================================
# BACKWARD COMPATIBILITY
# ============================================================

def ask_ai_tutor(
    user_question,
    chat_history=None,
    grade=None,
    subject=None,
    context_text=None,
    image_file=None,
):
    extra_context = ""
    if grade:
        extra_context += f"\nUser level/context: {grade}"
    if subject:
        extra_context += f"\nSubject/context: {subject}"
    if context_text:
        extra_context += "\n\nDocument context:\n" + context_text

    return ask_ai(
        user_question=user_question,
        chat_history=chat_history,
        context_text=(extra_context.strip() if extra_context else None),
    )


def refresh_models():
    global _available_models
    _available_models = None
    return get_available_models()
