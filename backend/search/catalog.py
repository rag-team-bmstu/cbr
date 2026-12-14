"""Structured document catalog, legal citation graph, and cached BM25 engine."""

from __future__ import annotations

import hashlib
import os
import pickle
import re
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from cbr_bm25 import CORPUS_PATH, SearchIndex, load_corpus
from cbr_bm25.data import Passage


ENGINE_CACHE_VERSION = "v4"
SNAPSHOT_DATE = "2026-11-19"

STATUS_LABELS: dict[str, str] = {
    "active": "Действует",
    "reference": "Разъяснение",
    "archive": "Официальная публикация",
    "future": "Не вступил в силу",
    "expired": "Утратил силу",
}

TYPE_ORDER: tuple[str, ...] = (
    "Федеральный закон",
    "Кодекс",
    "Положение",
    "Указание",
    "Инструкция",
    "Разъяснение и справка",
    "Иной акт Банка России",
)

KIND_LABELS: dict[str, str] = {
    "effective_law": "Действующая редакция закона",
    "archive_publication": "Официальная публикация Банка России",
    "faq": "Вопросы и ответы",
    "explanation": "Разъяснение регулятора",
    "letter": "Информационное письмо",
    "guide": "Справочный материал",
    "news": "Новость регулятора",
    "presentation": "Презентация регулятора",
    "report": "Аналитический обзор",
    "notice": "Сообщение регулятора",
    "registry": "Сведения реестра",
    "recommendation": "Рекомендации регулятора",
    "law": "Справка по закону",
    "indicator": "Показатель Банка России",
}

_ACT_RE = re.compile(r"(?<!\w)(\d+)\s*[-‑–—]\s*(ФКЗ|ФЗ|П|У|И|МР|I)(?!\w)", re.IGNORECASE)
_ARCHIVE_PREFIX_RE = re.compile(
    r"^№\s*(\d+[-‑–—](?:П|У|И|МР|Т|ФЗ|ФКЗ))\s+от\s+(\d{4}-\d{2}-\d{2})\s*[·•-]\s*",
    re.IGNORECASE,
)
_LAW_DATE_RE = re.compile(r"от\s+(\d{2})\.(\d{2})\.(\d{4})")
_FULL_REPEAL_RE = re.compile(
    r"о признании утративш(?:им|ими) силу\s+(?!отдельных)(?:Указани|Положени|Инструкц)",
    re.IGNORECASE,
)
_AMEND_RE = re.compile(r"о внесении изменени[йя]\s+в\b", re.IGNORECASE)
_FUTURE_DATE_RE = re.compile(
    r"вступает в силу\s+(?:с\s+)?(\d{1,2})\s+"
    r"(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+"
    r"(202[6-9]|203\d)",
    re.IGNORECASE,
)
_MONTHS_RU = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}
_SPACE_RE = re.compile(r"\s+")
_QUERY_ACT_NORM_RE = re.compile(r"(?<!\w)(\d+)\s*[-‑–—]?\s*(фкз|фз|п|у|и|мр)(?!\w)", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(199\d|20[0-2]\d)\b")
_RU_WORD_RE = re.compile(r"[а-яё]{4,}", re.IGNORECASE)
_GARBAGE_PREVIEW_RE = re.compile(r"[~`^|\\<>•·▪■□◊♦_=*]{2,}|[A-Za-z][А-Яа-яЁё]|[А-Яа-яЁё][A-Za-z]")
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LETTER_RE = re.compile(r"[A-Za-zА-Яа-яЁё]")
_FINANCE_TITLE_RE = re.compile(
    r"банк|кредит|финанс|платеж|вклад|страхов|ценн\w*\s+бумаг|валют|налог|бирж|"
    r"ломбард|микрофинанс|пенсион|ипотек|осаго|обращен|легализац|отмыван|расчет|"
    r"денежн|цифров|инвестиц|клиринг|депозитар|банкротств|потребительск|заем|"
    r"центральн\w+\s+банк|кооператив|рынк|торг|счет|облигац|акционер",
    re.IGNORECASE,
)
_LEGAL_BOILERPLATE_ROOTS = frozenset({
    "федера", "закон", "законо", "россий", "отдель", "измене", "внесен", "акты", "актов",
    "кодекс", "призна", "утрати", "гражда", "госуда", "основа", "порядк", "настоя",
    "статья", "статьи", "статье", "пункта", "пункте", "части", "частью", "общих",
    "вопрос", "правов", "органи", "деятел", "устано", "регули", "положе", "указан",
    "требов", "исполн", "осущес", "лицами", "субъек", "федерац",
})


def _normalize_act_number(number: str, suffix: str) -> str:
    return f"{number}-{suffix.upper()}"


def _normalize_search_text(text: str) -> str:
    text = text.replace("№", " ").casefold().replace("ё", "е")
    text = re.sub(r"[‐‑‒–—−]", "-", text)
    text = _QUERY_ACT_NORM_RE.sub(r"\1-\2", text)
    return _SPACE_RE.sub(" ", text).strip()


def _is_clean_russian_text(text: str) -> bool:
    letters = len(_LETTER_RE.findall(text))
    if letters < 20:
        return False
    cyrillic = len(_CYRILLIC_RE.findall(text))
    if cyrillic / letters < 0.65:
        return False
    garbage = len(_GARBAGE_PREVIEW_RE.findall(text))
    return garbage <= max(2, letters // 60)


def _pick_clean_preview(doc_passages: list[Passage], limit: int = 280) -> str:
    for p in doc_passages[:4]:
        sample = p.text[:600]
        if _is_clean_russian_text(sample):
            return _clean_preview(p.text, limit=limit)
    return "Официальная публикация Банка России. Откройте карточку документа или PDF-оригинал для просмотра текста."


def _clean_preview(text: str, limit: int = 280) -> str:
    collapsed = _SPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit].rsplit(" ", 1)[0]
    return (cut or collapsed[:limit]).rstrip(".,;:") + "…"


def _detect_organisation(url: str, kind: str) -> str:
    host = (urlsplit(url).hostname or "").casefold()
    if host.endswith("cbr.ru"):
        return "Банк России"
    if host.endswith("nalog.gov.ru"):
        return "ФНС России"
    if host.endswith("fincult.info"):
        return "Финансовая культура (Банк России)"
    if host.endswith("pravo.gov.ru") or kind == "effective_law":
        return "Федеральный законодатель (ЭБПИ)"
    if host.endswith("consultant.ru"):
        return "КонсультантПлюс (справочный материал)"
    return "Официальный источник"


def _detect_type(title: str, kind: str, number: str | None) -> str:
    if kind == "effective_law" or kind == "law":
        low = title.casefold()
        if "кодекс" in low:
            return "Кодекс"
        return "Федеральный закон"
    if kind == "archive_publication":
        low = title.casefold()
        suffix = number.rsplit("-", 1)[-1] if number and "-" in number else ""
        if suffix == "У" or "указание банка россии" in low:
            return "Указание"
        if suffix == "П" or "положение банка россии" in low:
            return "Положение"
        if suffix == "И" or "инструкция банка россии" in low:
            return "Инструкция"
        return "Иной акт Банка России"
    return "Разъяснение и справка"


def _parse_title_metadata(raw_title: str, kind: str) -> tuple[str, str | None, str | None]:
    """Return (clean_title, primary_number, adopted_date_iso)."""
    adopted_date: str | None = None
    number: str | None = None
    clean_title = raw_title.strip()

    if kind == "archive_publication":
        prefix_match = _ARCHIVE_PREFIX_RE.match(clean_title)
        if prefix_match:
            number = re.sub(r"[‐‑‒–—−]", "-", prefix_match.group(1)).upper()
            adopted_date = prefix_match.group(2)
            stripped = clean_title[prefix_match.end():].strip()
            if stripped:
                clean_title = stripped

    if number is None:
        act_match = _ACT_RE.search(raw_title)
        if act_match:
            number = _normalize_act_number(act_match.group(1), act_match.group(2))

    if adopted_date is None:
        date_match = _LAW_DATE_RE.search(raw_title)
        if date_match:
            day, month, year = int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
            try:
                adopted_date = date(year, month, day).isoformat()
            except ValueError:
                adopted_date = None

    return clean_title, number, adopted_date


@dataclass
class DocumentRecord:
    document_id: str
    title: str
    raw_title: str
    number: str | None
    doc_type: str
    kind: str
    organisation: str
    status: str
    date_label: str
    effective_from: str | None
    effective_to: str | None
    adopted_date: str | None
    url: str
    references: tuple[str, ...]
    preview: str
    passage_count: int
    passages: tuple[Passage, ...]
    repealed_by: str | None = None
    repealed_by_title: str | None = None
    related_explicit: tuple[tuple[str, str], ...] = ()
    search_blob: str = ""
    number_norm: str = ""

    def to_card(self, *, fragment: str | None = None, section: str | None = None,
                passage_id: str | None = None, passage_url: str | None = None,
                rank: int | None = None, score: float | None = None,
                citation_number: int | None = None, relation: str | None = None) -> dict:
        card = {
            "id": self.document_id,
            "title": self.title,
            "number": self.number,
            "type": self.doc_type,
            "kind": self.kind,
            "kindLabel": KIND_LABELS.get(self.kind, self.doc_type),
            "organisation": self.organisation,
            "status": self.status,
            "statusLabel": STATUS_LABELS[self.status],
            "dateLabel": self.date_label,
            "effectiveFrom": self.effective_from,
            "effectiveTo": self.effective_to,
            "adoptedDate": self.adopted_date,
            "url": passage_url or self.url,
            "documentUrl": self.url,
            "fragment": fragment if fragment is not None else self.preview,
            "section": section if section is not None else (self.passages[0].section if self.passages else ""),
            "passageId": passage_id if passage_id is not None else (self.passages[0].passage_id if self.passages else ""),
            "passageCount": self.passage_count,
            "references": list(self.references),
        }
        if self.repealed_by:
            card["repealedBy"] = {"id": self.repealed_by, "title": self.repealed_by_title}
        if rank is not None:
            card["rank"] = rank
        if score is not None:
            card["score"] = round(score, 4)
        if citation_number is not None:
            card["citationNumber"] = citation_number
        if relation is not None:
            card["relation"] = relation
        return card


class DocumentCatalog:
    """In-memory catalog of all corpus documents with legal citation graph."""

    def __init__(self, passages: list[Passage]):
        grouped: dict[str, list[Passage]] = defaultdict(list)
        for passage in passages:
            grouped[passage.document_id].append(passage)

        self.documents: dict[str, DocumentRecord] = {}
        self.passages_by_id: dict[str, Passage] = {p.passage_id: p for p in passages}
        by_act_number: dict[str, list[str]] = defaultdict(list)
        today = date.today()

        # Pass 1: build base DocumentRecords
        for doc_id, doc_passages in grouped.items():
            first = doc_passages[0]
            clean_title, number, adopted_date = _parse_title_metadata(first.title, first.kind)
            doc_type = _detect_type(first.title, first.kind, number)
            organisation = _detect_organisation(first.url, first.kind)
            updated = next((p.updated for p in doc_passages if p.updated), None)

            if first.kind == "effective_law":
                status = "active"
                date_label = "Редакция действует с"
                effective_from = updated or adopted_date
            elif first.kind == "archive_publication":
                status = "archive"
                date_label = "Официально опубликовано"
                effective_from = updated or adopted_date
                # Check if act explicitly enters into force strictly in the future
                for passage in doc_passages[-3:]:
                    future_match = _FUTURE_DATE_RE.search(passage.text)
                    if future_match:
                        try:
                            eff_date = date(
                                int(future_match.group(3)),
                                _MONTHS_RU[future_match.group(2).casefold()],
                                int(future_match.group(1)),
                            )
                        except ValueError:
                            eff_date = None
                        if eff_date and eff_date > today:
                            status = "future"
                            date_label = "Вступает в силу"
                            effective_from = eff_date.isoformat()
                            break
            else:
                status = "reference"
                date_label = "Обновлено" if updated else "Актуально на"
                effective_from = updated or SNAPSHOT_DATE

            # Extract the first reference number as fallback display number for curated FAQs?
            # Keep `number` strictly as the document's own official number so we never mislead.
            record = DocumentRecord(
                document_id=doc_id,
                title=clean_title,
                raw_title=first.title,
                number=number,
                doc_type=doc_type,
                kind=first.kind,
                organisation=organisation,
                status=status,
                date_label=date_label,
                effective_from=effective_from,
                effective_to=None,
                adopted_date=adopted_date,
                url=first.url,
                references=first.references,
                preview=_pick_clean_preview(doc_passages),
                passage_count=len(doc_passages),
                passages=tuple(doc_passages),
                search_blob=_normalize_search_text(
                    " ".join((clean_title, first.title, number or "", doc_type, organisation, *first.references))
                ),
                number_norm=_normalize_search_text(number) if number else "",
            )
            self.documents[doc_id] = record
            if number:
                by_act_number[number].append(doc_id)

        # Pass 2: build bidirectional legal citation graph & detect full repeals
        relations: dict[str, dict[str, str]] = defaultdict(dict)

        def add_relation(src: str, dst: str, label: str, reverse_label: str) -> None:
            if src == dst or src not in self.documents or dst not in self.documents:
                return
            relations[src].setdefault(dst, label)
            relations[dst].setdefault(src, reverse_label)

        def resolve_targets(src_record: DocumentRecord, act_num: str, context_before: str = "") -> list[str]:
            candidates = [cid for cid in by_act_number.get(act_num, ()) if cid != src_record.document_id]
            if len(candidates) <= 1:
                return candidates

            # If a year appears right before the law number ("от 10 июля 2002 года № 86-ФЗ"), match that year
            years = _YEAR_RE.findall(context_before[-70:]) if context_before else []
            if years:
                year = years[-1]
                year_matched = [
                    cid for cid in candidates
                    if (self.documents[cid].adopted_date or "").startswith(year)
                ]
                if year_matched:
                    return year_matched

            # Otherwise disambiguate ambiguous -ФЗ/-ФКЗ numbers using non-boilerplate lexical + financial relevance
            src_text = f"{src_record.title} {src_record.passages[0].text[:450] if src_record.passages else ''}"
            src_roots = {
                w[:6].casefold()
                for w in _RU_WORD_RE.findall(src_text)
                if w[:6].casefold() not in _LEGAL_BOILERPLATE_ROOTS
            }
            best_id: str | None = None
            best_score = 0.0
            for cid in candidates:
                cand = self.documents[cid]
                cand_text = f"{cand.title} {cand.passages[0].text[:400] if cand.passages else ''}"
                cand_roots = {
                    w[:6].casefold()
                    for w in _RU_WORD_RE.findall(cand_text)
                    if w[:6].casefold() not in _LEGAL_BOILERPLATE_ROOTS
                }
                overlap = len(src_roots & cand_roots)
                fin_hits = len(_FINANCE_TITLE_RE.findall(cand.title))
                if fin_hits == 0 and cand.status == "reference":
                    fin_hits = min(2, len(_FINANCE_TITLE_RE.findall(cand_text)))
                # Require genuine financial domain relevance OR strong non-boilerplate topical overlap
                if fin_hits == 0 and overlap < 2:
                    continue
                ref_bonus = 2.0 if cand.status == "reference" and src_record.status == "reference" else 0.0
                score = overlap * 2.5 + fin_hits * 3.0 + ref_bonus
                if score > best_score:
                    best_score = score
                    best_id = cid
            return [best_id] if best_id and best_score >= 3.0 else []

        for doc_id, record in self.documents.items():
            raw_low = record.raw_title.casefold()
            # 2a. Full repeal detection for archive CBR acts
            if record.kind == "archive_publication" and _FULL_REPEAL_RE.search(record.raw_title):
                pos = raw_low.find("признании утративш")
                segment = record.raw_title[pos:]
                for m in _ACT_RE.finditer(segment):
                    target_num = _normalize_act_number(m.group(1), m.group(2))
                    for target_id in resolve_targets(record, target_num, segment[: m.start()]):
                        target = self.documents[target_id]
                        if target.kind == "archive_publication":
                            target.status = "expired"
                            target.effective_to = record.effective_from or record.adopted_date
                            target.repealed_by = doc_id
                            target.repealed_by_title = record.number or record.title[:80]
                            add_relation(doc_id, target_id, "Отменяет акт", "Отменён актом")

            # 2b. Amendment links from title ("О внесении изменений в ...")
            if _AMEND_RE.search(record.raw_title):
                pos = raw_low.find("внесении изменен")
                segment = record.raw_title[pos:]
                for m in _ACT_RE.finditer(segment):
                    target_num = _normalize_act_number(m.group(1), m.group(2))
                    for target_id in resolve_targets(record, target_num, segment[: m.start()]):
                        add_relation(doc_id, target_id, "Вносит изменения", "Изменён актом")

            # 2c. Explicit curated references (FAQ / explanations -> laws & CBR acts)
            for ref in record.references:
                for m in _ACT_RE.finditer(ref):
                    target_num = _normalize_act_number(m.group(1), m.group(2))
                    for target_id in resolve_targets(record, target_num, ref[: m.start()]):
                        if record.status == "reference":
                            add_relation(doc_id, target_id, "Разъясняет норму", "Официальное разъяснение")
                        else:
                            add_relation(doc_id, target_id, "Связанный акт", "Связанный акт")

            # 2d. Title & opening passage citations (disambiguated by year & domain)
            seen_nums: set[str] = set()
            for text_source in (record.raw_title, record.passages[0].text[:1200] if record.passages else ""):
                for m in _ACT_RE.finditer(text_source):
                    target_num = _normalize_act_number(m.group(1), m.group(2))
                    if target_num == record.number or target_num in seen_nums:
                        continue
                    seen_nums.add(target_num)
                    for target_id in resolve_targets(record, target_num, text_source[: m.start()])[:2]:
                        add_relation(doc_id, target_id, "Упоминает документ", "Упоминается в документе")

        # Prioritize higher-signal relations first per document
        priority = {
            "Отменён актом": 0,
            "Отменяет акт": 1,
            "Официальное разъяснение": 2,
            "Разъясняет норму": 3,
            "Изменён актом": 4,
            "Вносит изменения": 5,
            "Связанный акт": 6,
            "Упоминает документ": 7,
            "Упоминается в документе": 8,
        }
        for doc_id, rel_map in relations.items():
            ordered = sorted(
                rel_map.items(),
                key=lambda item: (priority.get(item[1], 9), self.documents[item[0]].title),
            )
            self.documents[doc_id].related_explicit = tuple(ordered[:12])

        # Default display order for catalog: references & active laws first (newest/curated), then archive
        status_rank = {"reference": 0, "active": 1, "future": 2, "archive": 3, "expired": 4}
        self._ordered_ids: tuple[str, ...] = tuple(
            sorted(
                self.documents.keys(),
                key=lambda doc_id: (
                    status_rank.get(self.documents[doc_id].status, 9),
                    -(int((self.documents[doc_id].effective_from or "0000")[:4]) if (self.documents[doc_id].effective_from or "")[:4].isdigit() else 0),
                    self.documents[doc_id].title,
                ),
            )
        )
        self.available_types: tuple[str, ...] = tuple(
            t for t in TYPE_ORDER if any(doc.doc_type == t for doc in self.documents.values())
        )
        self._by_act_number: dict[str, tuple[str, ...]] = {
            num: tuple(ids) for num, ids in by_act_number.items()
        }

    def find_by_act_number(self, act_number: str) -> list[DocumentRecord]:
        m = _ACT_RE.search(act_number)
        if not m:
            return []
        norm = _normalize_act_number(m.group(1), m.group(2))
        return [self.documents[doc_id] for doc_id in self._by_act_number.get(norm, ()) if doc_id in self.documents]

    def query_catalog(
        self,
        *,
        q: str = "",
        status: str = "",
        doc_type: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        page = max(1, page)
        page_size = max(1, min(page_size, 50))
        norm_q = _normalize_search_text(q)
        tokens = norm_q.split() if norm_q else []

        # Compute status counts under current q + doc_type (so user sees live counts per pill!)
        status_counts: Counter[str] = Counter()
        filtered: list[tuple[int, DocumentRecord]] = []

        for doc_id in self._ordered_ids:
            doc = self.documents[doc_id]
            if doc_type and doc.doc_type != doc_type:
                continue
            rank_score = 0
            if tokens:
                if not all(tok in doc.search_blob for tok in tokens):
                    continue
                if doc.number_norm and (norm_q == doc.number_norm or doc.number_norm in tokens):
                    rank_score = -3
                elif norm_q in doc.title.casefold():
                    rank_score = -2
                else:
                    rank_score = -1
            status_counts[doc.status] += 1
            if status and doc.status != status:
                continue
            filtered.append((rank_score, doc))

        if tokens:
            filtered.sort(key=lambda pair: pair[0])

        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        start = (page - 1) * page_size
        page_docs = [doc for _, doc in filtered[start : start + page_size]]

        return {
            "items": [doc.to_card(rank=start + i + 1) for i, doc in enumerate(page_docs)],
            "total": total,
            "allTotal": sum(status_counts.values()),
            "page": page,
            "pageSize": page_size,
            "totalPages": total_pages,
            "statusCounts": {key: status_counts.get(key, 0) for key in STATUS_LABELS},
            "statuses": [{"key": k, "label": v, "count": status_counts.get(k, 0)} for k, v in STATUS_LABELS.items()],
            "types": list(self.available_types),
        }


class SearchEngine:
    """Combines BM25 SearchIndex + DocumentCatalog with fast disk caching."""

    def __init__(self, index: SearchIndex, catalog: DocumentCatalog):
        self.index = index
        self.catalog = catalog
        self._related_cache: dict[str, list[dict]] = {}
        self._related_lock = threading.Lock()

    @classmethod
    def from_passages(cls, passages: list[Passage], *, tokenizer: str = "stem") -> "SearchEngine":
        index = SearchIndex(passages, tokenizer=tokenizer)
        catalog = DocumentCatalog(passages)
        return cls(index, catalog)

    @classmethod
    def load(cls, corpus_path: Path = CORPUS_PATH, *, cache_dir: Path | None = None, tokenizer: str = "stem") -> "SearchEngine":
        corpus_path = Path(corpus_path)
        cache_file: Path | None = None
        if cache_dir is not None:
            cache_dir = Path(cache_dir)
            cache_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(corpus_path.read_bytes()).hexdigest()[:12]
            cache_file = cache_dir / f"engine-{ENGINE_CACHE_VERSION}-{tokenizer}-{digest}.pkl"
            if cache_file.is_file():
                try:
                    t0 = time.perf_counter()
                    with cache_file.open("rb") as fh:
                        index, catalog = pickle.load(fh)
                    elapsed = time.perf_counter() - t0
                    print(f"Поисковый индекс загружен из кэша за {elapsed:.2f} с ({len(catalog.documents)} документов)", flush=True)
                    return cls(index, catalog)
                except Exception:
                    # Corrupted or stale cache -> rebuild cleanly
                    pass

        t0 = time.perf_counter()
        passages = load_corpus(corpus_path)
        engine = cls.from_passages(passages, tokenizer=tokenizer)
        elapsed = time.perf_counter() - t0
        print(
            f"Поисковый индекс собран за {elapsed:.2f} с "
            f"({len(engine.catalog.documents)} документов, {len(passages)} фрагментов)",
            flush=True,
        )
        if cache_file is not None:
            tmp_file = cache_file.with_suffix(".pkl.tmp")
            try:
                with tmp_file.open("wb") as fh:
                    pickle.dump((engine.index, engine.catalog), fh, protocol=pickle.HIGHEST_PROTOCOL)
                os.replace(tmp_file, cache_file)
            except OSError:
                tmp_file.unlink(missing_ok=True)
        return engine

    def _build_related_seed(self, record: DocumentRecord) -> str:
        """Select up to 6 highest-IDF non-boilerplate words from title for fast, focused similarity lookup."""
        raw_text = f"{record.title} {record.passages[0].section if record.passages else ''}"[:300]
        raw_words = re.findall(r"[А-Яа-яЁё0-9]+(?:-[А-Яа-яЁё]+)?", raw_text)
        sub_indices = [idx for idx in (self.index._references, self.index._laws, self.index._archive) if idx is not None]
        if not sub_indices or not raw_words:
            return raw_text[:120]
        tokenize = sub_indices[0]._tokenize
        scored: list[tuple[float, str]] = []
        seen_stems: set[str] = set()
        for word in raw_words:
            low = word.casefold().replace("ё", "е")
            if len(low) < 4 or low[:6] in _LEGAL_BOILERPLATE_ROOTS:
                continue
            stems = tokenize(word)
            if not stems:
                continue
            stem = stems[0]
            if stem in seen_stems:
                continue
            seen_stems.add(stem)
            max_idf = max((idx._idf.get(stem, 0.0) for idx in sub_indices), default=0.0)
            if max_idf > 1.5:
                scored.append((max_idf, word))
        if not scored:
            return raw_text[:120]
        scored.sort(key=lambda item: item[0], reverse=True)
        return " ".join(word for _, word in scored[:6])

    def warm_related(self, doc_ids: list[str], *, limit: int = 6) -> None:
        """Pre-populate related-documents cache in a background thread so source drawer opens immediately."""
        missing = []
        with self._related_lock:
            for doc_id in doc_ids:
                if doc_id and doc_id not in self._related_cache and doc_id in self.catalog.documents:
                    missing.append(doc_id)
        if not missing:
            return

        def _worker() -> None:
            for doc_id in missing:
                try:
                    self.get_related_documents(doc_id, limit=limit)
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    def get_related_documents(self, document_id: str, *, limit: int = 6) -> list[dict]:
        with self._related_lock:
            cached = self._related_cache.get(document_id)
            if cached is not None:
                return cached[:limit]

        record = self.catalog.documents.get(document_id)
        if record is None:
            return []

        results: list[dict] = []
        seen = {document_id}

        for target_id, rel_label in record.related_explicit:
            if target_id in seen:
                continue
            target = self.catalog.documents.get(target_id)
            if target is None:
                continue
            seen.add(target_id)
            results.append(target.to_card(relation=rel_label))
            if len(results) >= limit:
                break

        # Supplement with fast high-IDF BM25 similarity so every document has meaningful related links
        if len(results) < min(4, limit):
            seed_query = self._build_related_seed(record)
            try:
                hits = self.index.search(seed_query, top_k=limit + 2, passages_per_document=1)
            except ValueError:
                hits = []
            for hit in hits:
                if hit.score < 4.0:
                    continue
                target_id = hit.passage.document_id
                if target_id in seen:
                    continue
                target = self.catalog.documents.get(target_id)
                if target is None:
                    continue
                seen.add(target_id)
                results.append(target.to_card(relation="Похожая тема"))
                if len(results) >= limit:
                    break

        with self._related_lock:
            self._related_cache[document_id] = results
        return results[:limit]

    def get_document_detail(
        self,
        document_id: str,
        *,
        passage_id: str | None = None,
        passage_query: str = "",
        offset: int = 0,
        limit: int = 25,
        compact: bool = False,
        only_passage: bool = False,
    ) -> dict | None:
        record = self.catalog.documents.get(document_id)
        if record is None:
            return None

        selected_passage: Passage | None = None
        if passage_id:
            candidate = self.catalog.passages_by_id.get(passage_id)
            if candidate and candidate.document_id == document_id:
                selected_passage = candidate
        if selected_passage is None and record.passages:
            selected_passage = record.passages[0]

        selected_payload = (
            {
                "passageId": selected_passage.passage_id,
                "section": selected_passage.section,
                "text": selected_passage.text,
                "url": selected_passage.url,
                "updated": selected_passage.updated,
            }
            if selected_passage
            else None
        )
        if only_passage:
            return {"id": document_id, "selectedPassage": selected_payload}

        all_passages = record.passages
        if passage_query.strip():
            q_tokens = passage_query.casefold().replace("ё", "е").split()
            matching = []
            for p in all_passages:
                sec_low = p.section.casefold().replace("ё", "е")
                if all(tok in sec_low for tok in q_tokens):
                    matching.append(p)
                    continue
                txt_low = p.text.casefold().replace("ё", "е")
                if all((tok in sec_low or tok in txt_low) for tok in q_tokens):
                    matching.append(p)
        else:
            matching = list(all_passages)

        total_passages = len(matching)
        offset = max(0, offset)
        limit = max(1, min(limit, 50))
        sliced = matching[offset : offset + limit]

        detail = record.to_card(
            fragment=selected_passage.text if selected_passage else record.preview,
            section=selected_passage.section if selected_passage else "",
            passage_id=selected_passage.passage_id if selected_passage else "",
            passage_url=selected_passage.url if selected_passage else record.url,
        )
        detail["selectedPassage"] = selected_payload
        if compact:
            detail["passages"] = [
                {
                    "passageId": p.passage_id,
                    "section": p.section,
                    "url": p.url,
                    "updated": p.updated,
                }
                for p in sliced
            ]
        else:
            detail["passages"] = [
                {
                    "passageId": p.passage_id,
                    "section": p.section,
                    "text": p.text,
                    "url": p.url,
                    "updated": p.updated,
                }
                for p in sliced
            ]
        detail["passagesTotal"] = total_passages
        detail["passagesOffset"] = offset
        if not passage_query.strip():
            detail["relatedDocuments"] = self.get_related_documents(document_id, limit=6)
        return detail
