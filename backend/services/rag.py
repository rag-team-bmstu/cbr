"""RAG answering service combining SearchEngine with Coarena LLM generation."""

from __future__ import annotations

import http.client
import json
import os
import time
from functools import partial
from pathlib import Path
from typing import Callable

from backend.search.catalog import SearchEngine
from demo.answer import (
    COARENA_FREE_MODELS,
    INSUFFICIENT,
    PROVIDER_NAME,
    GenerationError,
    answer_question,
    chat_completion,
)


ROOT = Path(__file__).resolve().parents[2]
API_KEY_VARIABLE = "COARENA_API_KEY"
OPENROUTER_KEY_VARIABLE = "OPENROUTER_API_KEY"
OPENROUTER_FALLBACK_MODELS = (
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "google/gemma-4-31b-it:free",
    "openrouter/free",
)


def _read_env_var(var_name: str, root: Path = ROOT) -> str:
    key = os.environ.get(var_name, "").strip()
    if key:
        return key
    env = root / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.partition("=")
            if separator and name.strip() == var_name:
                return value.strip().strip("\"'")
    return ""


def read_api_key(root: Path = ROOT) -> str:
    return _read_env_var(API_KEY_VARIABLE, root)


def read_openrouter_key(root: Path = ROOT) -> str:
    return _read_env_var(OPENROUTER_KEY_VARIABLE, root)


def openrouter_chat_completion(
    messages: list[dict],
    *,
    api_key: str,
    models: tuple[str, ...] = OPENROUTER_FALLBACK_MODELS,
) -> tuple[str, str]:
    if not api_key:
        raise GenerationError("Резервный ключ OPENROUTER_API_KEY не задан.")
    last_error = "OpenRouter временно недоступен."
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "CBR Financial Regulatory RAG",
    }
    for model in models:
        payload = json.dumps(
            {
                "model": model,
                "messages": messages,
                "max_tokens": 2500,
                "temperature": 0.2,
                "reasoning": {"effort": "none"},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        conn = http.client.HTTPSConnection("openrouter.ai", timeout=40)
        try:
            conn.request("POST", "/api/v1/chat/completions", payload, headers)
            with conn.getresponse() as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if resp.status != 200:
                    last_error = f"OpenRouter вернул HTTP {resp.status}."
                    continue
                result = json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError):
            last_error = "Не удалось получить ответ от резервного провайдера OpenRouter."
            continue
        finally:
            conn.close()

        try:
            choice = result["choices"][0]
            answer = (choice["message"].get("content") or "").strip()
            resolved_model = str(result.get("model") or model)
            if choice.get("finish_reason") in {"error", "content_filter"} or not answer:
                last_error = "Резервная модель вернула пустой ответ."
                continue
            return answer, resolved_model
        except (KeyError, IndexError, TypeError):
            last_error = "Некорректный формат ответа OpenRouter."
            continue
    raise GenerationError(last_error)


class RAGService:
    """Executes BM25 retrieval + LLM generation and enriches sources with catalog metadata."""

    def __init__(
        self,
        engine: SearchEngine,
        *,
        api_key: str | None = None,
        openrouter_key: str | None = None,
        model: str = COARENA_FREE_MODELS[0],
        generate: Callable | None = None,
        review: Callable | None = None,
        db=None,
    ):
        self.engine = engine
        self.model = model
        self.db = db
        self.api_key = read_api_key() if api_key is None else api_key
        self.openrouter_key = read_openrouter_key() if openrouter_key is None else openrouter_key
        self._coarena_cooldown_until = 0.0
        self._last_provider = PROVIDER_NAME
        if generate is not None:
            self.generate = generate
            self.review = review
        else:
            self.generate = self._generate_with_fallback
            self.review = self._review_with_fallback if model == COARENA_FREE_MODELS[0] else None

    def _call_primary_or_backup(self, messages: list[dict], *, fast: bool) -> tuple[str, str]:
        now = time.monotonic()
        primary_err: GenerationError | None = None
        if self.api_key and now >= self._coarena_cooldown_until:
            try:
                ans, resolved = chat_completion(messages, api_key=self.api_key, model=self.model, fast=fast)
                self._last_provider = PROVIDER_NAME
                return ans, resolved
            except GenerationError as exc:
                primary_err = exc
                # Cooldown so bursts don't stall on a down/maintaining primary provider
                self._coarena_cooldown_until = time.monotonic() + 300.0

        if self.openrouter_key:
            ans, resolved = openrouter_chat_completion(messages, api_key=self.openrouter_key)
            self._last_provider = "OpenRouter"
            return ans, resolved

        if primary_err is not None:
            raise primary_err
        raise GenerationError("Для генерации нужен COARENA_API_KEY или OPENROUTER_API_KEY в файле .env.")

    def _generate_with_fallback(self, messages: list[dict]) -> tuple[str, str]:
        return self._call_primary_or_backup(messages, fast=True)

    def _review_with_fallback(self, messages: list[dict]) -> tuple[str, str]:
        return self._call_primary_or_backup(messages, fast=False)

    def _find_passage_id(self, doc_id: str, section: str, text: str) -> str:
        record = self.engine.catalog.documents.get(doc_id)
        if record is None:
            return ""
        for p in record.passages:
            if p.section == section and p.text == text:
                return p.passage_id
        for p in record.passages:
            if p.text == text:
                return p.passage_id
        return record.passages[0].passage_id if record.passages else ""

    def _enrich_source(self, source: dict, *, rank: int, cited: bool) -> dict:
        doc_id = source["document_id"]
        passage_id = self._find_passage_id(doc_id, source.get("section", ""), source.get("text", ""))
        record = self.engine.catalog.documents.get(doc_id)
        if record is None:
            return {
                "id": doc_id,
                "title": source.get("title", doc_id),
                "number": None,
                "type": "Документ",
                "organisation": "Официальный источник",
                "status": "reference",
                "statusLabel": "Справка",
                "dateLabel": "Обновлено",
                "effectiveFrom": source.get("updated"),
                "effectiveTo": None,
                "url": source.get("url", ""),
                "documentUrl": source.get("url", ""),
                "fragment": source.get("text", ""),
                "section": source.get("section", ""),
                "passageId": passage_id,
                "citationNumber": source.get("number"),
                "rank": rank,
                "cited": cited,
            }
        card = record.to_card(
            fragment=source.get("text", record.preview),
            section=source.get("section", ""),
            passage_id=passage_id,
            passage_url=source.get("url", record.url),
            rank=rank,
            citation_number=source.get("number"),
        )
        card["cited"] = cited
        return card

    def answer(self, question: str, *, refresh: bool = False) -> dict:
        clean_q = question.strip()
        if self.db is not None and not refresh:
            cached = self.db.get_cached_answer(clean_q, max_age_seconds=24 * 3600)
            if cached and cached.get("status") == "answered":
                cached_copy = dict(cached)
                cached_copy["question"] = clean_q
                cached_copy["fromCache"] = True
                doc_ids = [d.get("id", "") for d in cached_copy.get("documents", []) if isinstance(d, dict)]
                self.engine.warm_related(doc_ids)
                return cached_copy

        raw = answer_question(self.engine.index, clean_q, self.generate, review=self.review)
        raw["provider"] = PROVIDER_NAME
        status = raw.get("status", "no_matches")

        citations: list[dict] = []
        documents: list[dict] = []
        seen_docs: dict[str, dict] = {}

        if status == "answered":
            for i, src in enumerate(raw.get("sources", []), 1):
                enriched = self._enrich_source(src, rank=i, cited=True)
                citations.append(enriched)
                doc_id = enriched["id"]
                if doc_id not in seen_docs:
                    doc_card = dict(enriched)
                    doc_card["rank"] = len(documents) + 1
                    doc_card["citationNumbers"] = [enriched["citationNumber"]]
                    seen_docs[doc_id] = doc_card
                    documents.append(doc_card)
                else:
                    num = enriched["citationNumber"]
                    if num not in seen_docs[doc_id]["citationNumbers"]:
                        seen_docs[doc_id]["citationNumbers"].append(num)

            # Supplement with up to 5 total distinct documents from BM25 so the user can inspect broader context
            if len(documents) < 5:
                extra_hits = self.engine.index.search(clean_q, top_k=8, passages_per_document=1)
                for hit in extra_hits:
                    doc_id = hit.passage.document_id
                    if doc_id in seen_docs:
                        continue
                    record = self.engine.catalog.documents.get(doc_id)
                    if record is None:
                        continue
                    card = record.to_card(
                        fragment=hit.passage.text,
                        section=hit.passage.section,
                        passage_id=hit.passage.passage_id,
                        passage_url=hit.passage.url,
                        rank=len(documents) + 1,
                        score=hit.score,
                    )
                    card["cited"] = False
                    card["citationNumbers"] = []
                    seen_docs[doc_id] = card
                    documents.append(card)
                    if len(documents) >= 5:
                        break

        elif status == "generation_error":
            # Graceful degradation: return top BM25 documents even when LLM is unavailable
            fallback_hits = self.engine.index.search(clean_q, top_k=5, passages_per_document=1)
            for idx, hit in enumerate(fallback_hits, 1):
                record = self.engine.catalog.documents.get(hit.passage.document_id)
                if record is None:
                    continue
                card = record.to_card(
                    fragment=hit.passage.text,
                    section=hit.passage.section,
                    passage_id=hit.passage.passage_id,
                    passage_url=hit.passage.url,
                    rank=idx,
                    score=hit.score,
                )
                card["cited"] = False
                card["citationNumbers"] = []
                documents.append(card)

        result = {
            "status": status,
            "question": clean_q,
            "answer": raw.get("answer", ""),
            "model": raw.get("model"),
            "provider": self._last_provider,
            "error": raw.get("error"),
            "citations": citations,
            "sources": raw.get("sources", []),
            "documents": documents,
            "insufficientMessage": INSUFFICIENT,
        }

        if self.db is not None:
            if status == "answered":
                try:
                    self.db.set_cached_answer(clean_q, result)
                except Exception:
                    pass
            elif status == "generation_error":
                cached = self.db.get_cached_answer(clean_q)
                if cached and cached.get("status") == "answered":
                    cached_copy = dict(cached)
                    cached_copy["question"] = clean_q
                    cached_copy["fromCache"] = True
                    return cached_copy

        if documents:
            self.engine.warm_related([d["id"] for d in documents if d.get("id")])

        return result

    def summarize_document_match(self, extracted_text: str, matches: list[dict], detected_acts: list[str]) -> dict | None:
        """Optionally produce a concise LLM analysis comparing uploaded OCR text with matched corpus acts."""
        if (not self.api_key and not self.openrouter_key) or not matches or not extracted_text.strip():
            return None
        snippet = extracted_text.strip()[:2200]
        context_lines = []
        for idx, doc in enumerate(matches[:3], 1):
            num = f" № {doc['number']}" if doc.get("number") else ""
            context_lines.append(
                f"[{idx}] {doc['title']}{num} ({doc['statusLabel']}, {doc['organisation']})\n"
                f"Раздел: {doc.get('section', '')}\n"
                f"Фрагмент: {doc.get('fragment', '')[:700]}"
            )
        acts_hint = f"Обнаруженные реквизиты в файле: {', '.join(detected_acts)}." if detected_acts else ""
        messages = [
            {
                "role": "system",
                "content": (
                    "Ты помощник по нормативным документам финансовой сферы РФ. "
                    "Пользователь загрузил скан или файл документа, и система распознала текст через OCR и нашла "
                    "наиболее похожие документы в базе Банка России и ЭБПИ. "
                    "Кратко (2–4 предложения, обычным текстом без Markdown) объясни, о чём загруженный фрагмент "
                    "и как он соотносится с найденными нормативными документами [1]–[3]. "
                    "Ссылайся только на переданный текст и найденные фрагменты, не выдумывай номера и нормы."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"{acts_hint}\n\nРаспознанный текст загруженного файла:\n{snippet}\n\n"
                    f"Найденные похожие документы в базе:\n" + "\n\n".join(context_lines)
                ),
            },
        ]
        try:
            summary, resolved_model = self.generate(messages)
        except GenerationError:
            return None
        return {"text": summary, "model": resolved_model, "provider": self._last_provider}
