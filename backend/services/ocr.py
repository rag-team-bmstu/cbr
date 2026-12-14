"""Local document OCR (Apple Vision + Poppler PDF text layer) and corpus matching."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from pathlib import Path

from backend.search.catalog import SearchEngine
from cbr_bm25.search import make_tokenizer


ROOT = Path(__file__).resolve().parents[2]
SWIFT_SOURCE = Path(__file__).resolve().with_name("ocr_macos.swift")
ALLOWED_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".pdf", ".webp", ".tif", ".tiff", ".heic"})
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 10

_ACT_RE = re.compile(
    r"(?<!\w)(\d+)\s*[-‑–—]\s*(ФК[З3]|Ф[З3]|П|P|У|Y|И|МР|MP|I)(?!\w)",
    re.IGNORECASE,
)
_ARTICLE_RE = re.compile(r"(?:\bстать(?:[яеию]|[её]й)|\bст\.)\s*(\d+(?:[.-]\d+)*)", re.IGNORECASE)
_SZRF_PAREN_RE = re.compile(r"\(Собрание законодательства[^)]{0,800}\)", re.IGNORECASE)
_DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})\b")
_ALNUM_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]")
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LETTER_RE = re.compile(r"[A-Za-zА-Яа-яЁё]")
_CYRILLIC_WORD_RE = re.compile(r"[А-Яа-яЁё]{3,}")
_GARBAGE_CHAR_RE = re.compile(r"[~`^|\\<>•·▪■□◊♦_=*]{2,}|[A-Za-z][А-Яа-яЁё]|[А-Яа-яЁё][A-Za-z]")
_ACT_SUFFIX_MAP = {
    "ФЗ": "ФЗ",
    "Ф3": "ФЗ",
    "ФКЗ": "ФКЗ",
    "ФК3": "ФКЗ",
    "П": "П",
    "P": "П",
    "У": "У",
    "Y": "У",
    "И": "И",
    "МР": "МР",
    "MP": "МР",
    "I": "I",
}

# Boilerplate stems/words frequent in Russian regulatory headers that add little topical signal
_BOILERPLATE_STEMS = frozenset({
    "российск", "федерац", "банк", "росс", "настоящ", "указан", "положен",
    "инструкц", "федеральн", "закон", "стат", "пункт", "част", "глав",
    "год", "приложен", "москв", "документ", "утвержд", "подлежащ", "официальн",
    "опубликован", "вступа", "сил", "соответств", "установлен", "порядк",
    "настоя", "лиц", "орган", "номер", "дат", "стр", "страниц",
})


class OCRError(ValueError):
    """User-facing OCR or upload validation error."""


def _validate_magic(ext: str, content: bytes) -> bool:
    if len(content) < 8:
        return False
    if ext == ".pdf":
        return content.startswith(b"%PDF-")
    if ext == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in {".jpg", ".jpeg"}:
        return content.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    if ext in {".tif", ".tiff"}:
        return content[:4] in {b"II*\x00", b"MM\x00*"}
    if ext == ".heic":
        return b"ftyp" in content[:16]
    return False


def _alnum_count(text: str) -> int:
    return len(_ALNUM_RE.findall(text))


def _is_usable_text_layer(text: str) -> bool:
    """Detect clean Russian/Latin embedded PDF text vs garbled legacy OCR layers."""
    stripped = text.strip()
    alnums = _alnum_count(stripped)
    if alnums < 40:
        return False
    letters = len(_LETTER_RE.findall(stripped))
    if letters < 25:
        return False
    cyrillic = len(_CYRILLIC_RE.findall(stripped))
    cyrillic_words = len(_CYRILLIC_WORD_RE.findall(stripped))
    garbage_hits = len(_GARBAGE_CHAR_RE.findall(stripped))
    # Broken Cyrillic-encoded PDFs often produce ASCII soup with tiny Cyrillic ratio or lots of mixed scripts/symbols
    if garbage_hits > max(6, letters // 25):
        return False
    if cyrillic / letters < 0.35:
        # Allow clean English-only documents only if normal lowercase English words dominate (not uppercase/symbol soup)
        en_words = re.findall(r"\b[a-z]{4,}\b", stripped)
        if len(en_words) < max(8, len(stripped.split()) // 4):
            return False
    elif cyrillic_words < 5:
        return False
    return True


def _normalize_ocr_act(number: str, raw_suffix: str) -> str:
    mapped = _ACT_SUFFIX_MAP.get(raw_suffix.upper(), raw_suffix.upper())
    return f"{number}-{mapped}"


def _normalize_whitespace(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.splitlines()]
    cleaned: list[str] = []
    blank = False
    for line in lines:
        if not line:
            if not blank and cleaned:
                cleaned.append("")
            blank = True
        else:
            cleaned.append(line)
            blank = False
    return "\n".join(cleaned).strip()


def _extract_requisites(text: str) -> dict:
    acts = list(dict.fromkeys(
        _normalize_ocr_act(m.group(1), m.group(2))
        for m in _ACT_RE.finditer(text)
    ))[:10]
    header_acts = list(dict.fromkeys(
        _normalize_ocr_act(m.group(1), m.group(2))
        for m in _ACT_RE.finditer(text[:900])
    ))[:5]
    # Remove SZRF bibliographic citations before extracting substantive article numbers
    clean_for_articles = _SZRF_PAREN_RE.sub(" ", text)
    articles = list(dict.fromkeys(
        m.group(1) for m in _ARTICLE_RE.finditer(clean_for_articles)
        if len(m.group(1).split(".")[0]) <= 3
    ))[:8]
    dates = list(dict.fromkeys(m.group(1) for m in _DATE_RE.finditer(text)))[:6]
    return {
        "acts": acts,
        "headerActs": header_acts,
        "articles": articles,
        "dates": dates,
    }


def _build_suggested_query(text: str, requisites: dict) -> str:
    skip_re = re.compile(
        r"регистрацион|зарегистрирован|минюст|собрание законодательства|центральный банк российской|российская федерация",
        re.IGNORECASE,
    )
    lines = [line.strip() for line in text.splitlines() if len(_CYRILLIC_WORD_RE.findall(line)) >= 3]
    candidate = ""
    # Prefer the regulatory title line ("О порядке...", "Об утверждении...", "О внесении изменений...")
    for i, line in enumerate(lines[:18]):
        if skip_re.search(line) or line.isupper():
            continue
        if re.match(r"^[«\"']?\s*О[б]?\s+[а-яё]", line):
            # Combine with next line if title wraps across lines
            combined = line
            if i + 1 < len(lines) and len(combined) < 85 and not skip_re.search(lines[i + 1]):
                combined = f"{combined} {lines[i + 1]}"
            candidate = combined
            break
    if not candidate:
        for line in lines[:18]:
            if len(line) >= 24 and not line.isupper() and not skip_re.search(line):
                candidate = line
                break
    if not candidate and lines:
        candidate = " ".join(lines[:2])
    candidate = re.sub(r"\s+", " ", candidate).strip(" «»\"'.,;:-|")
    words = candidate.split()
    if len(words) > 14:
        candidate = " ".join(words[:14])
    if requisites["headerActs"] and requisites["headerActs"][0].casefold() not in candidate.casefold():
        candidate = f"{requisites['headerActs'][0]} {candidate}".strip()
    return candidate[:180]


def _pick_best_excerpt(text: str, query_tokens: set[str], max_len: int = 520) -> str:
    # Split into paragraphs or chunks of ~3-4 lines
    raw_chunks = [c.strip() for c in re.split(r"\n\s*\n", text) if _alnum_count(c) >= 20]
    if len(raw_chunks) <= 1:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        raw_chunks = [
            " ".join(lines[i : i + 5])
            for i in range(0, len(lines), 4)
            if lines[i : i + 5]
        ]
    if not raw_chunks:
        return text[:max_len].strip()

    tokenize = make_tokenizer("stem")
    best_chunk = raw_chunks[0]
    best_score = -1.0
    for chunk in raw_chunks[:40]:
        toks = set(tokenize(chunk))
        overlap = len(toks & query_tokens)
        score = overlap + min(len(chunk), 350) / 1000.0
        if score > best_score:
            best_score = score
            best_chunk = chunk

    best_chunk = re.sub(r"\s+", " ", best_chunk).strip()
    if len(best_chunk) > max_len:
        best_chunk = best_chunk[:max_len].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    return best_chunk


class OCRService:
    """Runs local OCR / PDF text extraction and matches extracted text against the corpus."""

    def __init__(self, cache_dir: Path | None = None):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else ROOT / ".cache"
        self._compile_lock = threading.Lock()
        self._helper_path: Path | None = None
        self._tokenize_stem = make_tokenizer("stem")
        self._tokenize_basic = make_tokenizer("basic")

    def _ensure_macos_helper(self) -> Path | None:
        if sys.platform != "darwin" or not SWIFT_SOURCE.is_file():
            return None
        if shutil.which("swiftc") is None:
            return None
        with self._compile_lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            executable = self.cache_dir / "ocr_helper"
            modules_dir = self.cache_dir / "swift_modules"
            needs_build = (
                not executable.is_file()
                or executable.stat().st_mtime < SWIFT_SOURCE.stat().st_mtime
            )
            if needs_build:
                modules_dir.mkdir(parents=True, exist_ok=True)
                tmp_exe = self.cache_dir / f"ocr_helper.{os.getpid()}.tmp"
                result = subprocess.run(
                    [
                        "swiftc",
                        "-O",
                        "-module-cache-path",
                        str(modules_dir),
                        str(SWIFT_SOURCE),
                        "-o",
                        str(tmp_exe),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if result.returncode != 0:
                    tmp_exe.unlink(missing_ok=True)
                    raise OCRError(f"Не удалось инициализировать модуль распознавания Apple Vision: {result.stderr.strip()[:200]}")
                os.replace(tmp_exe, executable)
                executable.chmod(0o755)
            self._helper_path = executable
            return executable

    def warmup(self) -> bool:
        """Pre-compile the native Apple Vision helper at startup so first upload is instant."""
        try:
            return self._ensure_macos_helper() is not None
        except OCRError:
            return False

    def _run_macos_vision(self, file_path: Path, max_pages: int = MAX_PDF_PAGES) -> dict:
        helper = self._ensure_macos_helper()
        if helper is None:
            raise OCRError("Локальный модуль OCR (Apple Vision) недоступен в текущей среде.")
        proc = subprocess.run(
            [str(helper), str(file_path), str(max_pages)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 0:
            raise OCRError("Не удалось прочитать файл для распознавания. Убедитесь, что изображение или PDF не повреждены.")
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise OCRError("Ошибка разбора результата распознавания.") from exc

    def _run_tesseract_fallback(self, file_path: Path) -> dict | None:
        tesseract = shutil.which("tesseract")
        if not tesseract:
            return None
        proc = subprocess.run(
            [tesseract, str(file_path), "stdout", "-l", "rus+eng"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return None
        text = proc.stdout.strip()
        return {
            "engine": "Tesseract OCR",
            "total_pages": 1,
            "processed_pages": 1,
            "pages": [{"page": 1, "text": text, "confidence": 0.8, "lines": len(text.splitlines())}],
        }

    def _extract_pdf_text_layer(self, file_path: Path, max_pages: int = MAX_PDF_PAGES) -> tuple[int, list[str]] | None:
        pdftotext = shutil.which("pdftotext")
        if not pdftotext:
            return None
        total_pages = 0
        pdfinfo = shutil.which("pdfinfo")
        if pdfinfo:
            info = subprocess.run([pdfinfo, str(file_path)], capture_output=True, text=True, timeout=15)
            if info.returncode == 0:
                m = re.search(r"^Pages:\s*(\d+)", info.stdout, re.MULTILINE)
                if m:
                    total_pages = int(m.group(1))
        proc = subprocess.run(
            [pdftotext, "-f", "1", "-l", str(max_pages), "-enc", "UTF-8", str(file_path), "-"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        raw_pages = proc.stdout.split("\f")
        # pdftotext appends a trailing form-feed after the last page
        if raw_pages and not raw_pages[-1].strip():
            raw_pages.pop()
        if not total_pages:
            total_pages = len(raw_pages)
        return total_pages, raw_pages

    def extract(self, filename: str, content: bytes, *, max_pages: int = MAX_PDF_PAGES) -> dict:
        if not filename:
            raise OCRError("Не указано имя файла.")
        if not content:
            raise OCRError("Загруженный файл пуст.")
        if len(content) > MAX_UPLOAD_BYTES:
            raise OCRError(f"Файл слишком большой. Максимальный размер — {MAX_UPLOAD_BYTES // (1024 * 1024)} МБ.")

        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise OCRError("Неподдерживаемый формат. Загрузите PNG, JPG, JPEG, WEBP, TIFF или PDF.")
        if not _validate_magic(ext, content):
            raise OCRError("Содержимое файла не соответствует формату или файл повреждён.")

        with tempfile.NamedTemporaryFile(prefix="cbr_ocr_", suffix=ext, delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)

        try:
            if ext == ".pdf":
                return self._extract_pdf(tmp_path, filename, max_pages=max_pages)
            return self._extract_image(tmp_path, filename)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _extract_pdf(self, file_path: Path, filename: str, *, max_pages: int) -> dict:
        text_layer = self._extract_pdf_text_layer(file_path, max_pages=max_pages)
        layer_pages: list[str] = []
        total_pages = 0
        if text_layer is not None:
            total_pages, layer_pages = text_layer

        good_layer_pages = sum(1 for page_text in layer_pages if _is_usable_text_layer(page_text))
        needs_vision = not layer_pages or good_layer_pages < len(layer_pages)

        vision_data: dict | None = None
        if needs_vision:
            try:
                vision_data = self._run_macos_vision(file_path, max_pages=max_pages)
            except OCRError:
                if good_layer_pages == 0:
                    raise

        final_pages: list[dict] = []
        if vision_data is not None:
            total_pages = max(total_pages, int(vision_data.get("total_pages", 0)))
            vision_by_page = {int(p["page"]): p for p in vision_data.get("pages", [])}
            page_count = max(len(layer_pages), len(vision_by_page))
            used_layer = 0
            used_vision = 0
            for idx in range(1, page_count + 1):
                layer_txt = layer_pages[idx - 1] if idx - 1 < len(layer_pages) else ""
                v_entry = vision_by_page.get(idx)
                v_txt = v_entry.get("text", "") if v_entry else ""
                if _is_usable_text_layer(layer_txt) and _alnum_count(layer_txt) >= int(_alnum_count(v_txt) * 0.75):
                    used_layer += 1
                    final_pages.append({
                        "page": idx,
                        "text": _normalize_whitespace(layer_txt),
                        "confidence": 1.0,
                        "source": "pdf_text",
                    })
                elif v_txt.strip():
                    used_vision += 1
                    final_pages.append({
                        "page": idx,
                        "text": _normalize_whitespace(v_txt),
                        "confidence": round(float(v_entry.get("confidence", 0.9)), 3),
                        "source": "ocr",
                    })
            if used_layer and used_vision:
                method = "pdf_hybrid"
                engine_label = "Текстовый слой PDF + Apple Vision OCR"
            elif used_vision:
                method = "ocr_pdf"
                engine_label = vision_data.get("engine", "Apple Vision OCR")
            else:
                method = "pdf_text"
                engine_label = "Текстовый слой PDF"
        else:
            method = "pdf_text"
            engine_label = "Текстовый слой PDF"
            for idx, txt in enumerate(layer_pages, 1):
                norm = _normalize_whitespace(txt)
                if norm:
                    final_pages.append({"page": idx, "text": norm, "confidence": 1.0, "source": "pdf_text"})

        combined_text = "\n\n".join(p["text"] for p in final_pages if p["text"]).strip()
        if _alnum_count(combined_text) < 10:
            raise OCRError(
                "В PDF не удалось распознать читаемый текст. Проверьте качество скана или загрузите другой файл."
            )

        avg_conf = (
            sum(p["confidence"] for p in final_pages) / len(final_pages)
            if final_pages
            else 0.0
        )
        requisites = _extract_requisites(combined_text)
        return {
            "filename": filename,
            "method": method,
            "engine": engine_label,
            "totalPages": max(total_pages, len(final_pages), 1),
            "processedPages": len(final_pages),
            "confidence": round(avg_conf, 3),
            "charCount": len(combined_text),
            "wordCount": len(combined_text.split()),
            "extractedText": combined_text,
            "requisites": requisites,
            "suggestedQuery": _build_suggested_query(combined_text, requisites),
        }

    def _extract_image(self, file_path: Path, filename: str) -> dict:
        try:
            vision_data = self._run_macos_vision(file_path, max_pages=1)
        except OCRError:
            fallback = self._run_tesseract_fallback(file_path)
            if fallback is None:
                raise
            vision_data = fallback

        pages = vision_data.get("pages", [])
        text = _normalize_whitespace("\n\n".join(p.get("text", "") for p in pages))
        if _alnum_count(text) < 10:
            raise OCRError(
                "Не удалось распознать текст на изображении. Попробуйте загрузить скан или снимок более высокого качества."
            )
        avg_conf = (
            sum(float(p.get("confidence", 0.0)) for p in pages) / len(pages)
            if pages
            else 0.0
        )
        requisites = _extract_requisites(text)
        return {
            "filename": filename,
            "method": "ocr_image",
            "engine": vision_data.get("engine", "Apple Vision OCR"),
            "totalPages": 1,
            "processedPages": 1,
            "confidence": round(avg_conf, 3),
            "charCount": len(text),
            "wordCount": len(text.split()),
            "extractedText": text,
            "requisites": requisites,
            "suggestedQuery": _build_suggested_query(text, requisites),
        }

    def _select_high_signal_query(self, engine: SearchEngine, text: str, requisites: dict) -> tuple[str, set[str]]:
        # Use basic tokens mapped to stems so we can pass clean tokens into SearchIndex.search (which stems them again)
        basic_tokens = self._tokenize_basic(text[:12000])
        if not basic_tokens:
            return "", set()

        # Gather corpus IDF weights across all sub-indices
        sub_indices = [idx for idx in (engine.index._references, engine.index._laws, engine.index._archive) if idx is not None]
        counts = Counter(basic_tokens)
        scored_words: list[tuple[float, str, str]] = []
        seen_stems: set[str] = set()

        for word, tf in counts.items():
            if len(word) < 3 and not any(ch.isdigit() for ch in word):
                continue
            stems = self._tokenize_stem(word)
            if not stems:
                continue
            stem = stems[0]
            if stem in seen_stems or stem in _BOILERPLATE_STEMS:
                continue
            seen_stems.add(stem)
            max_idf = max((idx._idf.get(stem, 0.0) for idx in sub_indices), default=0.0)
            if max_idf <= 0.0:
                continue
            # Emphasize rare domain-specific terms and act numbers
            act_bonus = 2.2 if "-" in word and any(ch.isdigit() for ch in word) else 1.0
            tf_weight = 1.0 + min(tf, 6) * 0.25
            scored_words.append((max_idf * tf_weight * act_bonus, word, stem))

        scored_words.sort(key=lambda item: item[0], reverse=True)
        top_items = scored_words[:36]
        query_words = [word for _, word, _ in top_items]
        query_stems = {stem for _, _, stem in top_items}

        # Ensure header act numbers are always included
        for act in requisites.get("headerActs", []):
            if act.casefold() not in {w.casefold() for w in query_words}:
                query_words.insert(0, act)
                query_stems.update(self._tokenize_stem(act))

        return " ".join(query_words), query_stems

    def match_corpus(
        self,
        engine: SearchEngine,
        extracted_text: str,
        *,
        requisites: dict | None = None,
        top_k: int = 5,
    ) -> dict:
        clean_text = extracted_text.strip()
        if _alnum_count(clean_text) < 10:
            raise OCRError("Слишком мало текста для сопоставления с базой документов.")

        requisites = requisites or _extract_requisites(clean_text)
        high_signal_query, query_stems = self._select_high_signal_query(engine, clean_text, requisites)
        if not high_signal_query:
            return {
                "bestMatch": None,
                "similarDocuments": [],
                "relatedDocuments": [],
                "highlightedExcerpt": _pick_best_excerpt(clean_text, set()),
                "requisites": requisites,
                "suggestedQuery": _build_suggested_query(clean_text, requisites),
            }

        # Query ALL three sub-indices independently so laws, CBR archive acts, and FAQs compete fairly!
        scored_docs: dict[str, tuple[float, object]] = {}
        sub_indices = [
            ("reference", engine.index._references),
            ("law", engine.index._laws),
            ("archive", engine.index._archive),
        ]
        header_acts_set = set(requisites.get("headerActs", []))
        all_acts_set = set(requisites.get("acts", []))

        for _, sub_index in sub_indices:
            if sub_index is None:
                continue
            hits = sub_index.search(high_signal_query, top_k=12, passages_per_document=1)
            for hit in hits:
                doc_id = hit.passage.document_id
                record = engine.catalog.documents.get(doc_id)
                if record is None:
                    continue
                boosted = hit.score
                # Strong boost when the uploaded file's header explicitly names this exact document's act number
                if record.number and record.number in header_acts_set:
                    boosted *= 1.45
                elif record.number and record.number in all_acts_set:
                    boosted *= 1.15
                prev = scored_docs.get(doc_id)
                if prev is None or boosted > prev[0]:
                    scored_docs[doc_id] = (boosted, hit)

        # Also check exact act-number catalog matches in case OCR was short/noisy
        for act_num in requisites.get("headerActs", []):
            for record in engine.catalog.find_by_act_number(act_num)[:2]:
                if record.document_id not in scored_docs and record.passages:
                    # Run targeted BM25 within this document's passages or use opening passage
                    sub = (
                        engine.index._laws
                        if record.kind == "effective_law"
                        else engine.index._archive
                        if record.kind == "archive_publication"
                        else engine.index._references
                    )
                    hits = (
                        sub.search(
                            high_signal_query,
                            top_k=1,
                            passages_per_document=1,
                            accept=lambda p, target=record.document_id: p.document_id == target,
                        )
                        if sub is not None
                        else []
                    )
                    if hits:
                        scored_docs[record.document_id] = (hits[0].score * 1.45, hits[0])

        ranked = sorted(scored_docs.values(), key=lambda pair: pair[0], reverse=True)[:top_k]
        matches: list[dict] = []
        for idx, (score, hit) in enumerate(ranked, 1):
            record = engine.catalog.documents[hit.passage.document_id]
            matches.append(
                record.to_card(
                    fragment=hit.passage.text,
                    section=hit.passage.section,
                    passage_id=hit.passage.passage_id,
                    passage_url=hit.passage.url,
                    rank=idx,
                    score=score,
                )
            )

        best_match = matches[0] if matches else None
        related = engine.get_related_documents(best_match["id"], limit=6) if best_match else []

        return {
            "bestMatch": best_match,
            "similarDocuments": matches[1:] if len(matches) > 1 else [],
            "allMatches": matches,
            "relatedDocuments": related,
            "highlightedExcerpt": _pick_best_excerpt(clean_text, query_stems),
            "requisites": requisites,
            "suggestedQuery": _build_suggested_query(clean_text, requisites),
        }
