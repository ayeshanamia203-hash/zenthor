# ============================================================
# RAG ENGINE - COMPACT FIXED VERSION (v7.1)
# In-memory keyword RAG for Render free tier
# Fixes: score>0, chunking, proper token match, user isolation
# ============================================================

import re
import uuid
from typing import List, Optional, Dict

TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[\u0980-\u09FF]+")


def _tokenize(text: str) -> set:
    if not text:
        return set()
    return {t for t in TOKEN_RE.findall(str(text).lower()) if len(t) > 1}


def _chunk_text(text: str, size: int = 900, overlap: int = 150) -> List[str]:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        piece = text[start:end].strip()
        if len(piece) > 30:
            chunks.append(piece)
        if end >= len(text):
            break
        start = max(0, end - overlap)
    return chunks


class RAGEngine:
    def __init__(self, persist_directory: Optional[str] = None):
        # persist_directory kept for compatibility; in-memory only
        self._chunks: List[Dict] = []
        print("RAG Engine initialized (compact in-memory mode).")

    def add_document(self, text: str, metadata: Optional[dict] = None) -> Optional[str]:
        if not text or len(str(text).strip()) < 10:
            return None

        doc_id = str(uuid.uuid4())
        meta = dict(metadata or {})
        chunks = _chunk_text(text)

        for idx, piece in enumerate(chunks):
            self._chunks.append({
                "doc_id": doc_id,
                "chunk_index": idx,
                "text": piece,
                "tokens": _tokenize(piece),
                "metadata": meta,
            })

        # cap memory for Render free tier (~500 chunks)
        if len(self._chunks) > 500:
            self._chunks = self._chunks[-500:]

        print(f"RAG: Added '{meta.get('filename', 'doc')}' ({len(chunks)} chunks)")
        return doc_id

    def search_with_sources(
        self,
        query: str,
        top_k: int = 5,
        user_id: Optional[str] = None,
    ) -> List[Dict]:
        q_tokens = _tokenize(query)
        if not q_tokens or not self._chunks:
            return []

        scored = []
        for ch in self._chunks:
            # user isolation
            if user_id is not None:
                owner = ch["metadata"].get("user")
                if str(owner) != str(user_id):
                    continue

            matched = q_tokens & ch["tokens"]
            if not matched:
                continue  # 🔥 FIX: never return zero-score chunks

            # simple relevance score
            score = len(matched)
            # filename bonus
            fname = str(ch["metadata"].get("filename", "")).lower()
            if fname and (q_tokens & _tokenize(fname)):
                score += 1

            scored.append((score, ch))

        scored.sort(key=lambda x: x[0], reverse=True)

        results = []
        seen = set()
        for score, ch in scored:
            key = ch["text"][:120]
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "score": score,
                "text": ch["text"],
                "metadata": ch["metadata"],
                "chunk_index": ch["chunk_index"],
            })
            if len(results) >= top_k:
                break
        return results

    def search(self, query: str, top_k: int = 5, user_id: Optional[str] = None) -> List[str]:
        return [r["text"] for r in self.search_with_sources(query, top_k, user_id)]

    def get_context(self, query: str, top_k: int = 4, user_id: Optional[str] = None) -> str:
        results = self.search_with_sources(query, top_k, user_id)
        if not results:
            return ""
        parts = []
        for i, r in enumerate(results, 1):
            fname = r["metadata"].get("filename", "document")
            part = r["chunk_index"] + 1
            parts.append(f"[Source {i}: {fname}, Part {part}]\n{r['text']}")
        return "\n\n---\n\n".join(parts)

    def clear_all(self):
        self._chunks = []
        print("RAG: All documents cleared.")

    def get_document_count(self) -> int:
        return len({c["doc_id"] for c in self._chunks})
