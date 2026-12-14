"""Unified stdlib HTTP server for frontend assets, RAG search, catalog, auth, history, and OCR."""

from __future__ import annotations

import gzip
import json
import mimetypes
import re
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from backend.database.storage import AuthError, Database
from backend.search.catalog import SearchEngine
from backend.services.ocr import MAX_UPLOAD_BYTES, OCRError, OCRService
from backend.services.rag import RAGService
from demo.answer import PROVIDER_NAME


ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = ROOT / "frontend"
DEMO_FILES_DIR = FRONTEND_DIR / "demo-files"
SESSION_COOKIE = "cbr_session"
MAX_QUESTION = 1200
MAX_JSON_BODY = 256 * 1024
MAX_MULTIPART_BODY = MAX_UPLOAD_BYTES + 256 * 1024

_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)")
_FILENAME_RE = re.compile(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)')
_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass
class AppContext:
    engine: SearchEngine
    db: Database
    rag: RAGService
    ocr: OCRService
    frontend_dir: Path = FRONTEND_DIR
    demo_files_dir: Path = DEMO_FILES_DIR
    public: bool = False
    allowed_origins: tuple[str, ...] = ()


def _normalize_host(raw: str) -> str:
    host = (raw or "").strip().casefold()
    if host.endswith(":80"):
        return host[:-3]
    if host.endswith(":443"):
        return host[:-4]
    return host


def parse_multipart_file(content_type: str, body: bytes) -> tuple[str, bytes]:
    """Losslessly extract the first uploaded file from a multipart/form-data payload."""
    match = _BOUNDARY_RE.search(content_type or "")
    if not match:
        raise OCRError("Некорректный заголовок multipart/form-data.")
    boundary = (match.group(1) or match.group(2)).encode("latin-1")
    delimiter = b"--" + boundary
    parts = body.split(delimiter)
    for part in parts[1:]:
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]
        header_end = part.find(b"\r\n\r\n")
        sep_len = 4
        if header_end == -1:
            header_end = part.find(b"\n\n")
            sep_len = 2
        if header_end == -1:
            continue
        raw_headers = part[:header_end].decode("utf-8", errors="replace")
        file_bytes = part[header_end + sep_len :]
        if file_bytes.endswith(b"\r\n"):
            file_bytes = file_bytes[:-2]
        elif file_bytes.endswith(b"\n"):
            file_bytes = file_bytes[:-1]

        filename = ""
        for header_line in raw_headers.splitlines():
            if header_line.lower().startswith("content-disposition:"):
                star = _FILENAME_STAR_RE.search(header_line)
                if star:
                    filename = unquote(star.group(1).strip())
                else:
                    plain = _FILENAME_RE.search(header_line)
                    if plain:
                        filename = (plain.group(1) or plain.group(2) or "").strip()
        if filename:
            return Path(filename).name, file_bytes
    raise OCRError("Файл не найден в запросе.")


class AppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, request, client_address, server, *, ctx: AppContext):
        self.ctx = ctx
        super().__init__(request, client_address, server)

    def log_message(self, format: str, *args) -> None:
        # Compact, clean server logging
        print(f"[{self.command}] {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)

    # ---------- Response helpers ----------

    def _send_bytes(
        self,
        status: int,
        content: bytes,
        media_type: str,
        *,
        headers: dict[str, str] | None = None,
        cache_control: str = "no-store",
    ) -> None:
        compressed = False
        accept_enc = (self.headers.get("Accept-Encoding") or "").casefold()
        if (
            status == HTTPStatus.OK
            and len(content) >= 1024
            and "gzip" in accept_enc
            and media_type.startswith(("text/", "application/json", "application/javascript"))
        ):
            content = gzip.compress(content, compresslevel=5)
            compressed = True

        self.send_response(status)
        if status != HTTPStatus.NO_CONTENT:
            if media_type.startswith(("text/", "application/json", "application/javascript")):
                self.send_header("Content-Type", f"{media_type}; charset=utf-8")
            else:
                self.send_header("Content-Type", media_type)
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        cors = self._cors_headers()
        vary_parts = []
        if "Vary" in cors:
            vary_parts.append(cors.pop("Vary"))
        if compressed:
            vary_parts.append("Accept-Encoding")
        if vary_parts:
            self.send_header("Vary", ", ".join(vary_parts))
        for name, value in cors.items():
            self.send_header(name, value)
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.end_headers()
        if content and status != HTTPStatus.NO_CONTENT:
            self.wfile.write(content)

    def _send_json(
        self,
        status: int,
        payload: dict,
        *,
        headers: dict[str, str] | None = None,
        cache_control: str = "no-store",
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json", headers=headers, cache_control=cache_control)

    # ---------- Request & auth helpers ----------

    def _is_https_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().casefold()
        if proto == "https":
            return True
        cf_visitor = (self.headers.get("CF-Visitor") or "").casefold()
        if '"https"' in cf_visitor:
            return True
        origin = (self.headers.get("Origin") or "").strip().casefold()
        return origin.startswith("https://")

    def _is_allowed_origin(self, origin: str) -> bool:
        if not origin:
            return True
        parsed = urlsplit(origin.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        norm_origin = f"{parsed.scheme}://{_normalize_host(parsed.netloc)}"
        origin_netloc = _normalize_host(parsed.netloc)
        norm_host = _normalize_host(self.headers.get("Host", ""))
        port = self.server.server_port

        if norm_host and origin_netloc == norm_host:
            return True
        if not self.ctx.public:
            return origin_netloc in {f"127.0.0.1:{port}", f"localhost:{port}"}

        # In --public mode allow Vercel frontends, local dev servers, and explicitly configured domains
        host_lc = parsed.hostname.casefold()
        if parsed.scheme == "https" and (host_lc == "vercel.app" or host_lc.endswith(".vercel.app")):
            return True
        if host_lc in {"127.0.0.1", "localhost"}:
            return True
        for entry in self.ctx.allowed_origins:
            clean = entry.strip().rstrip("/").casefold()
            if not clean:
                continue
            ep = urlsplit(clean if "://" in clean else f"https://{clean}")
            if f"{ep.scheme}://{_normalize_host(ep.netloc)}" == norm_origin:
                return True
        return False

    def _cors_headers(self) -> dict[str, str]:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin or not self.ctx.public or not self._is_allowed_origin(origin):
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }

    def _check_local_origin(self) -> bool:
        port = self.server.server_port
        raw_host = self.headers.get("Host", "")
        norm_host = _normalize_host(raw_host)
        if not self.ctx.public:
            allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}
            if norm_host and norm_host not in allowed_hosts:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Сервис доступен только по локальному адресу."})
                return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not self._is_allowed_origin(origin):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Недопустимый источник запроса."})
            return False
        return True

    def _session_token(self) -> str | None:
        auth_header = (self.headers.get("Authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            if token:
                return token
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _current_user(self) -> dict | None:
        return self.ctx.db.get_user_by_session(self._session_token())

    def _session_cookie_header(self, token: str | None) -> dict[str, str]:
        secure = "; Secure" if self._is_https_request() else ""
        if token is None:
            return {"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}"}
        max_age = 30 * 24 * 60 * 60
        return {"Set-Cookie": f"{SESSION_COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"}

    def _read_json_body(self, *, max_bytes: int = MAX_JSON_BODY) -> dict | None:
        if self.headers.get_content_type() != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Ожидается JSON."})
            return None
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный Content-Length."})
            return None
        if not 0 < size <= max_bytes:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Недопустимый размер тела запроса."})
            return None
        raw = self.rfile.read(size)
        try:
            parsed = json.loads(raw)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный формат JSON."})
            return None
        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Ожидается JSON-объект."})
            return None
        return parsed

    # ---------- Static files ----------

    def _serve_static(self, path: str) -> None:
        if path in {"/", "/index.html"}:
            target = self.ctx.frontend_dir / "index.html"
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), "text/html")
            return
        if path == "/styles.css":
            target = self.ctx.frontend_dir / "styles.css"
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), "text/css")
            return
        if path == "/script.js":
            target = self.ctx.frontend_dir / "script.js"
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), "application/javascript")
            return
        if path == "/config.js":
            target = self.ctx.frontend_dir / "config.js"
            if target.is_file():
                self._send_bytes(HTTPStatus.OK, target.read_bytes(), "application/javascript")
                return
            self._send_bytes(HTTPStatus.OK, b"window.APP_CONFIG = window.APP_CONFIG || {};\n", "application/javascript")
            return
        if path == "/favicon.ico":
            self._send_bytes(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            return
        if path.startswith("/assets/"):
            name = path.removeprefix("/assets/")
            if "/" in name or "\\" in name or name in {"", ".", ".."}:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Файл не найден."})
                return
            target = (self.ctx.frontend_dir / "assets" / name).resolve()
            assets_root = (self.ctx.frontend_dir / "assets").resolve()
            if assets_root not in target.parents or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Файл не найден."})
                return
            media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), media_type, cache_control="public, max-age=3600")
            return
        if path.startswith("/demo-files/"):
            name = unquote(path.removeprefix("/demo-files/"))
            if "/" in name or "\\" in name or name in {"", ".", ".."}:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Файл не найден."})
                return
            demo_root = self.ctx.demo_files_dir.resolve()
            target = (demo_root / name).resolve()
            if demo_root not in target.parents or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Файл не найден."})
                return
            media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), media_type, cache_control="public, max-age=3600")
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ресурс не найден."})

    # ---------- HTTP methods ----------

    def do_OPTIONS(self) -> None:
        origin = (self.headers.get("Origin") or "").strip()
        if not self.ctx.public or not origin or not self._is_allowed_origin(origin):
            self._send_bytes(HTTPStatus.FORBIDDEN, b"", "text/plain")
            return
        self._send_bytes(
            HTTPStatus.NO_CONTENT,
            b"",
            "text/plain",
            headers={
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Filename, X-Pinggy-No-Screen",
                "Access-Control-Max-Age": "600",
            },
        )

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "documents": len(self.ctx.engine.catalog.documents),
                    "passages": len(self.ctx.engine.catalog.passages_by_id),
                    "ocrReady": True,
                    "llmConfigured": bool(self.ctx.rag.api_key or self.ctx.rag.openrouter_key),
                    "model": self.ctx.rag.model,
                    "provider": PROVIDER_NAME,
                },
            )
            return

        if path == "/api/demo-files":
            items = []
            demo_dir = self.ctx.demo_files_dir
            manifest_path = demo_dir / "manifest.json"
            labels: dict[str, str] = {}
            if manifest_path.is_file():
                try:
                    raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(raw_manifest, dict):
                        labels = {str(k): str(v) for k, v in raw_manifest.items()}
                except ValueError:
                    pass
            if demo_dir.is_dir():
                for file_path in sorted(demo_dir.iterdir()):
                    if not file_path.is_file() or file_path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".pdf"}:
                        continue
                    items.append({
                        "filename": file_path.name,
                        "label": labels.get(file_path.name, file_path.stem),
                        "size": file_path.stat().st_size,
                        "ext": file_path.suffix.lstrip(".").upper(),
                        "url": f"/demo-files/{file_path.name}",
                    })
            self._send_json(HTTPStatus.OK, {"items": items})
            return

        if path == "/api/auth/me":
            user = self._current_user()
            self._send_json(HTTPStatus.OK, {"authenticated": user is not None, "user": user})
            return

        if path == "/api/catalog":
            q = (params.get("q", [""])[0] or "").strip()
            status = (params.get("status", [""])[0] or "").strip()
            doc_type = (params.get("type", [""])[0] or "").strip()
            try:
                page = int(params.get("page", ["1"])[0])
                page_size = int(params.get("page_size", ["20"])[0])
            except ValueError:
                page, page_size = 1, 20
            result = self.ctx.engine.catalog.query_catalog(
                q=q,
                status=status,
                doc_type=doc_type,
                page=page,
                page_size=page_size,
            )
            self._send_json(HTTPStatus.OK, result, cache_control="public, max-age=300")
            return

        if path.startswith("/api/documents/"):
            doc_id = unquote(path.removeprefix("/api/documents/")).strip()
            if not _DOC_ID_RE.match(doc_id):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный идентификатор документа."})
                return
            passage_id = (params.get("passage_id", [""])[0] or "").strip() or None
            passage_q = (params.get("q", [""])[0] or "").strip()
            compact = (params.get("compact", ["0"])[0] or "0").strip() in {"1", "true", "yes"}
            only_passage = (params.get("only_passage", ["0"])[0] or "0").strip() in {"1", "true", "yes"}
            try:
                offset = int(params.get("offset", ["0"])[0])
                limit = int(params.get("limit", ["25"])[0])
            except ValueError:
                offset, limit = 0, 25
            detail = self.ctx.engine.get_document_detail(
                doc_id,
                passage_id=passage_id,
                passage_query=passage_q,
                offset=offset,
                limit=limit,
                compact=compact,
                only_passage=only_passage,
            )
            if detail is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Документ не найден."})
                return
            self._send_json(HTTPStatus.OK, detail, cache_control="public, max-age=300")
            return

        if path == "/api/history":
            user = self._current_user()
            if user is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Требуется вход в аккаунт."})
                return
            items = self.ctx.db.list_history(user["id"])
            self._send_json(HTTPStatus.OK, {"items": items})
            return

        if path.startswith("/api/history/"):
            user = self._current_user()
            if user is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Требуется вход в аккаунт."})
                return
            raw_id = path.removeprefix("/api/history/").strip()
            if not raw_id.isdigit():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID записи истории."})
                return
            entry = self.ctx.db.get_history_entry(user["id"], int(raw_id))
            if entry is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Запись истории не найдена."})
                return
            self._send_json(HTTPStatus.OK, entry)
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        if not self._check_local_origin():
            return
        path = urlsplit(self.path).path

        if path == "/api/auth/register":
            payload = self._read_json_body(max_bytes=8192)
            if payload is None:
                return
            name = payload.get("name", "")
            email = payload.get("email", "")
            password = payload.get("password", "")
            repeat = payload.get("repeat")
            if repeat is not None and password != repeat:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Пароли не совпадают."})
                return
            try:
                user = self.ctx.db.register_user(str(name), str(email), str(password))
            except AuthError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            token = self.ctx.db.create_session(user["id"])
            self._send_json(
                HTTPStatus.CREATED,
                {"authenticated": True, "user": user, "token": token},
                headers=self._session_cookie_header(token),
            )
            return

        if path == "/api/auth/login":
            payload = self._read_json_body(max_bytes=8192)
            if payload is None:
                return
            try:
                user = self.ctx.db.authenticate_user(str(payload.get("email", "")), str(payload.get("password", "")))
            except AuthError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": str(exc)})
                return
            token = self.ctx.db.create_session(user["id"])
            self._send_json(
                HTTPStatus.OK,
                {"authenticated": True, "user": user, "token": token},
                headers=self._session_cookie_header(token),
            )
            return

        if path == "/api/auth/logout":
            self.ctx.db.delete_session(self._session_token())
            self._send_json(
                HTTPStatus.OK,
                {"authenticated": False, "user": None},
                headers=self._session_cookie_header(None),
            )
            return

        if path in {"/api/search", "/api/answer"}:
            payload = self._read_json_body(max_bytes=8192)
            if payload is None:
                return
            question = payload.get("question")
            if not isinstance(question, str) or not 0 < len(question.strip()) <= MAX_QUESTION:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"Введите вопрос длиной от 1 до {MAX_QUESTION} символов."},
                )
                return
            refresh = bool(payload.get("refresh", False))
            result = self.ctx.rag.answer(question.strip(), refresh=refresh)
            save_history = payload.get("saveHistory", path == "/api/search")
            user = self._current_user()
            if user is not None and bool(save_history):
                result["historyEntry"] = self.ctx.db.add_history(user["id"], question.strip(), result)
            self._send_json(HTTPStatus.OK, result)
            return

        if path in {"/api/ocr/extract", "/api/ocr/analyze"}:
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный размер файла."})
                return
            if size <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Файл не передан."})
                return
            if size > MAX_MULTIPART_BODY:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"Файл слишком большой. Максимальный размер — {MAX_UPLOAD_BYTES // (1024 * 1024)} МБ."},
                )
                return

            body = self.rfile.read(size)
            content_type = self.headers.get("Content-Type", "")
            try:
                if "multipart/form-data" in content_type.lower():
                    filename, file_bytes = parse_multipart_file(content_type, body)
                else:
                    raw_name = self.headers.get("X-Filename", "")
                    filename = Path(unquote(raw_name)).name if raw_name else ""
                    file_bytes = body
                extracted = self.ctx.ocr.extract(filename, file_bytes)
            except OCRError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/ocr/extract":
                self._send_json(HTTPStatus.OK, extracted)
                return

            # Combined /api/ocr/analyze
            try:
                matched = self.ctx.ocr.match_corpus(
                    self.ctx.engine,
                    extracted["extractedText"],
                    requisites=extracted["requisites"],
                )
            except OCRError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            ai_summary = self.ctx.rag.summarize_document_match(
                extracted["extractedText"],
                matched.get("allMatches", []),
                extracted["requisites"].get("acts", []),
            )
            self._send_json(HTTPStatus.OK, {**extracted, **matched, "aiSummary": ai_summary})
            return

        if path == "/api/ocr/match":
            payload = self._read_json_body(max_bytes=512 * 1024)
            if payload is None:
                return
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Не передан распознанный текст для поиска."})
                return
            requisites = payload.get("requisites") if isinstance(payload.get("requisites"), dict) else None
            include_summary = bool(payload.get("includeSummary", True))
            try:
                matched = self.ctx.ocr.match_corpus(self.ctx.engine, text, requisites=requisites)
            except OCRError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            ai_summary = (
                self.ctx.rag.summarize_document_match(
                    text,
                    matched.get("allMatches", []),
                    matched["requisites"].get("acts", []),
                )
                if include_summary
                else None
            )
            matched["aiSummary"] = ai_summary
            self._send_json(HTTPStatus.OK, matched)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Метод API не найден."})

    def do_DELETE(self) -> None:
        if not self._check_local_origin():
            return
        path = urlsplit(self.path).path

        if path == "/api/history":
            user = self._current_user()
            if user is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Требуется вход в аккаунт."})
                return
            count = self.ctx.db.clear_history(user["id"])
            self._send_json(HTTPStatus.OK, {"deletedCount": count})
            return

        if path.startswith("/api/history/"):
            user = self._current_user()
            if user is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Требуется вход в аккаунт."})
                return
            raw_id = path.removeprefix("/api/history/").strip()
            if not raw_id.isdigit():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID записи истории."})
                return
            deleted = self.ctx.db.delete_history_entry(user["id"], int(raw_id))
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Запись истории не найдена."})
                return
            self._send_json(HTTPStatus.OK, {"deleted": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Метод API не найден."})


def create_server(ctx: AppContext, *, host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    handler = partial(AppHandler, ctx=ctx)
    return ThreadingHTTPServer((host, port), handler)
