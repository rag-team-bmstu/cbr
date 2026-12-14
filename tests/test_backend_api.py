"""End-to-end tests for auth, persistent history, catalog, citation graph, RAG API, and local OCR."""

from __future__ import annotations

import gzip
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from backend.api.server import AppContext, create_server, parse_multipart_file
from backend.database.storage import AuthError, Database
from backend.search.catalog import SearchEngine
from backend.services.ocr import OCRError, OCRService
from backend.services.rag import RAGService
from cbr_bm25.data import Passage
from demo.answer import GenerationError, INSUFFICIENT


def make_sample_passages() -> list[Passage]:
    return [
        Passage(
            document_id="appeals-faq",
            passage_id="appeals-faq#01",
            title="Как будут рассматриваться обращения после 1 июля 2024 года",
            url="https://www.cbr.ru/faq/zhaloby-v-bank-rossii-/442-fz/",
            kind="faq",
            section="Срок рассмотрения обращения",
            text="Общий срок ответа банка составляет 15 рабочих дней со дня регистрации обращения клиента.",
            references=("442-ФЗ",),
            updated="2026-04-13",
        ),
        Passage(
            document_id="ebpi-442fz",
            passage_id="ebpi-442fz#01",
            title="Федеральный закон от 04.08.2023 № 442-ФЗ О внесении изменений в Федеральный закон О Центральном банке",
            url="http://actual.pravo.gov.ru/content/content.html#pnum=442",
            kind="effective_law",
            section="Статья 1. Порядок рассмотрения обращений",
            text="Кредитная организация обязана рассмотреть обращение и направить ответ заявителю в течение 15 рабочих дней.",
            references=(),
            updated="2026-07-01",
        ),
        Passage(
            document_id="ebpi-442fz-social",
            passage_id="ebpi-442fz-social#01",
            title="Федеральный закон от 28.12.2013 № 442-ФЗ Об основах социального обслуживания граждан",
            url="http://actual.pravo.gov.ru/content/content.html#pnum=442old",
            kind="effective_law",
            section="Статья 1. Предмет регулирования",
            text="Настоящий Федеральный закон устанавливает правовые и организационные основы социального обслуживания граждан.",
            references=(),
            updated="2025-01-01",
        ),
        Passage(
            document_id="ebpi-115fz",
            passage_id="ebpi-115fz#01",
            title="Федеральный закон от 07.08.2001 № 115-ФЗ О противодействии легализации (отмыванию) доходов",
            url="http://actual.pravo.gov.ru/content/content.html#pnum=115",
            kind="effective_law",
            section="Статья 7. Права и обязанности организаций",
            text="Кредитная организация обязана до приема на обслуживание идентифицировать клиента и вправе отказать в проведении операции.",
            references=(),
            updated="2026-09-01",
        ),
        Passage(
            document_id="ebpi-442fz-social",
            passage_id="ebpi-442fz-social#01",
            title="Федеральный закон от 28.12.2013 № 442-ФЗ Об основах социального обслуживания граждан",
            url="http://actual.pravo.gov.ru/content/content.html#pnum=442old",
            kind="effective_law",
            section="Статья 1. Предмет регулирования",
            text="Настоящий Федеральный закон устанавливает правовые и организационные основы социального обслуживания граждан.",
            references=(),
            updated="2025-01-01",
        ),
        Passage(
            document_id="ebpi-115fz",
            passage_id="ebpi-115fz#02",
            title="Федеральный закон от 07.08.2001 № 115-ФЗ О противодействии легализации (отмыванию) доходов",
            url="http://actual.pravo.gov.ru/content/content.html#pnum=115",
            kind="effective_law",
            section="Статья 7.1. Реабилитация клиента",
            text="Клиент вправе представить документы и сведения об отсутствии оснований для отказа в совершении операции.",
            references=(),
            updated="2026-09-01",
        ),
        Passage(
            document_id="cbr-archive-762p",
            passage_id="cbr-archive-762p#01",
            title="№ 762-П от 2021-06-29 · Положение Банка России «О правилах осуществления перевода денежных средств»",
            url="https://www.cbr.ru/Queries/UniDbQuery/File/90134/2000#page=1",
            kind="archive_publication",
            section="Страница 1",
            text="Настоящее Положение устанавливает правила осуществления перевода денежных средств Банком России и кредитными организациями.",
            references=(),
            updated="2021-08-30",
        ),
        Passage(
            document_id="cbr-archive-old-u",
            passage_id="cbr-archive-old-u#01",
            title="№ 5625-У от 2020-11-19 · Указание Банка России «О документах для проверок»",
            url="https://www.cbr.ru/Queries/UniDbQuery/File/90134/1190#page=1",
            kind="archive_publication",
            section="Страница 1",
            text="Старый порядок представления документов при проведении проверок.",
            references=(),
            updated="2021-01-10",
        ),
        Passage(
            document_id="cbr-archive-repeal-u",
            passage_id="cbr-archive-repeal-u#01",
            title="№ 7496-У от 2026-04-20 · Указание Банка России «О признании утратившим силу Указания Банка России от 19 ноября 2020 года № 5625-У»",
            url="https://www.cbr.ru/Queries/UniDbQuery/File/90134/7496#page=1",
            kind="archive_publication",
            section="Страница 1",
            text="Признать утратившим силу Указание Банка России от 19 ноября 2020 года № 5625-У.",
            references=(),
            updated="2026-04-23",
        ),
        Passage(
            document_id="cbr-archive-future-u",
            passage_id="cbr-archive-future-u#01",
            title="№ 7086-У от 2025-06-17 · Указание Банка России «О требованиях к расчету пенсионных резервов»",
            url="https://www.cbr.ru/Queries/UniDbQuery/File/90134/6337#page=1",
            kind="archive_publication",
            section="Страница 1",
            text="Настоящее Указание вступает в силу с 1 января 2028 года.",
            references=(),
            updated="2025-07-01",
        ),
    ]


def build_multipart(field: str, filename: str, content: bytes, content_type: str = "application/octet-stream") -> tuple[str, bytes]:
    boundary = "----TestBoundary7MA4YWxkTrZu0gW"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body


def render_russian_text_png(text_lines: list[str], output_path: Path) -> bool:
    """Use macOS CoreGraphics via swift to render a clean high-contrast Russian text PNG for real OCR testing."""
    if sys.platform != "darwin" or shutil.which("swift") is None:
        return False
    swift_code = r"""
import AppKit
import Foundation

let args = CommandLine.arguments
let outPath = args[1]
let text = args[2]
let width = 1400
let height = 520
let image = NSImage(size: NSSize(width: width, height: height))
image.lockFocus()
NSColor.white.setFill()
NSRect(x: 0, y: 0, width: width, height: height).fill()
let attrs: [NSAttributedString.Key: Any] = [
    .font: NSFont.systemFont(ofSize: 34, weight: .regular),
    .foregroundColor: NSColor.black,
]
(text as NSString).draw(in: NSRect(x: 50, y: 40, width: width - 100, height: height - 80), withAttributes: attrs)
image.unlockFocus()
guard let tiff = image.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let png = rep.representation(using: .png, properties: [:]) else {
    exit(1)
}
try png.write(to: URL(fileURLWithPath: outPath))
"""
    proc = subprocess.run(
        ["swift", "-", str(output_path), "\n".join(text_lines)],
        input=swift_code,
        text=True,
        capture_output=True,
        timeout=30,
    )
    return proc.returncode == 0 and output_path.is_file()


class DatabaseTests(unittest.TestCase):
    def test_user_registration_login_sessions_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            user = db.register_user("Варвара", "Varvara@Example.com", "secret123")
            self.assertEqual(user["email"], "varvara@example.com")

            with self.assertRaises(AuthError):
                db.register_user("Дубль", "varvara@example.com", "secret123")
            with self.assertRaises(AuthError):
                db.authenticate_user("varvara@example.com", "wrong-pass")

            authed = db.authenticate_user("VARVARA@example.com", "secret123")
            self.assertEqual(authed["id"], user["id"])

            token = db.create_session(user["id"])
            self.assertEqual(db.get_user_by_session(token)["name"], "Варвара")

            entry = db.add_history(
                user["id"],
                "Срок рассмотрения обращения?",
                {"status": "answered", "answer": "15 рабочих дней [1].", "documents": [{"id": "appeals-faq"}]},
            )
            items = db.list_history(user["id"])
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], entry["id"])
            self.assertEqual(items[0]["count"], 1)

            loaded = db.get_history_entry(user["id"], entry["id"])
            self.assertEqual(loaded["result"]["answer"], "15 рабочих дней [1].")

            self.assertTrue(db.delete_history_entry(user["id"], entry["id"]))
            self.assertEqual(db.list_history(user["id"]), [])

            db.delete_session(token)
            self.assertIsNone(db.get_user_by_session(token))


class CatalogAndApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = SearchEngine.from_passages(make_sample_passages(), tokenizer="stem")
        self.db = Database(Path(self._tmp.name) / "app.db")
        self.fail_llm = False

        def fake_generate(messages):
            if self.fail_llm:
                raise GenerationError("Лимит бесплатных запросов временно исчерпан.")
            user_prompt = messages[1]["content"]
            if "квантов" in user_prompt.casefold():
                return INSUFFICIENT, "deepseek-test"
            if "нет результатов" in user_prompt:
                return INSUFFICIENT, "deepseek-test"
            return "Банк обязан ответить в течение 15 рабочих дней [1].", "deepseek-test"

        self.rag = RAGService(
            self.engine,
            api_key="fake-key",
            model="deepseek-test",
            generate=fake_generate,
            db=self.db,
        )
        self.ocr = OCRService()
        self.ctx = AppContext(engine=self.engine, db=self.db, rag=self.rag, ocr=self.ocr)
        self.server = create_server(self.ctx, host="127.0.0.1", port=0)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _req(self, method: str, path: str, *, json_body: dict | None = None,
             raw_body: bytes | None = None, headers: dict | None = None, cookie: str = ""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        req_headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        if cookie:
            req_headers["Cookie"] = cookie
        if headers:
            req_headers.update(headers)
        body = raw_body
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        parsed = json.loads(raw) if "application/json" in resp_headers.get("Content-Type", "") else raw
        return resp.status, parsed, resp_headers

    def test_catalog_statuses_filters_and_citation_graph(self):
        status, data, _ = self._req("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 8)
        self.assertEqual(data["statusCounts"]["active"], 3)
        self.assertEqual(data["statusCounts"]["reference"], 1)
        self.assertEqual(data["statusCounts"]["expired"], 1)
        self.assertEqual(data["statusCounts"]["future"], 1)

        # Filter expired acts
        status, exp, _ = self._req("GET", "/api/catalog?status=expired")
        self.assertEqual(status, 200)
        self.assertEqual([d["id"] for d in exp["items"]], ["cbr-archive-old-u"])
        self.assertEqual(exp["items"][0]["repealedBy"]["id"], "cbr-archive-repeal-u")

        # Search by act number with spaces ("115 фз" -> matches "115-ФЗ")
        status, found, _ = self._req("GET", "/api/catalog?q=115%20%D1%84%D0%B7")
        self.assertEqual(status, 200)
        self.assertEqual(found["items"][0]["id"], "ebpi-115fz")

        # Document drawer returns passages + disambiguated legal relations (no unrelated 2013 442-ФЗ!)
        status, detail, _ = self._req("GET", "/api/documents/appeals-faq")
        self.assertEqual(status, 200)
        explicit_rel_ids = [r["id"] for r in detail["relatedDocuments"] if r.get("relation") != "Похожая тема"]
        self.assertIn("ebpi-442fz", explicit_rel_ids)
        self.assertNotIn("ebpi-442fz-social", [r["id"] for r in detail["relatedDocuments"]])

        status, law_detail, _ = self._req("GET", "/api/documents/ebpi-442fz")
        self.assertEqual(status, 200)
        self.assertIn("appeals-faq", [r["id"] for r in law_detail["relatedDocuments"]])

        # Compact drawer payload omits unselected passage texts; only_passage returns selected text; gzip works
        status, compact_doc, _ = self._req("GET", "/api/documents/ebpi-115fz?compact=1")
        self.assertEqual(status, 200)
        self.assertIn("text", compact_doc["selectedPassage"])
        self.assertTrue(all("text" not in p for p in compact_doc["passages"]))

        status, only_p, _ = self._req("GET", "/api/documents/ebpi-115fz?passage_id=ebpi-115fz%2302&only_passage=1")
        self.assertEqual(status, 200)
        self.assertEqual(only_p["selectedPassage"]["passageId"], "ebpi-115fz#02")
        self.assertIn("реабилитац", only_p["selectedPassage"]["section"].casefold())

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/catalog", headers={"Accept-Encoding": "gzip"})
        gz_resp = conn.getresponse()
        gz_body = gz_resp.read()
        gz_headers = dict(gz_resp.getheaders())
        conn.close()
        self.assertEqual(gz_resp.status, 200)
        self.assertEqual(gz_headers.get("Content-Encoding"), "gzip")
        self.assertEqual(json.loads(gzip.decompress(gz_body).decode("utf-8"))["total"], 8)

    def test_auth_search_history_and_graceful_llm_fallback(self):
        # Guest cannot access history
        status, _, _ = self._req("GET", "/api/history")
        self.assertEqual(status, 401)

        # Register user
        status, reg, headers = self._req(
            "POST",
            "/api/auth/register",
            json_body={"name": "Кирилл", "email": "kirill@test.ru", "password": "password1", "repeat": "password1"},
        )
        self.assertEqual(status, 201)
        self.assertTrue(reg["authenticated"])
        cookie = headers["Set-Cookie"].split(";", 1)[0]

        # Authenticated RAG search saves history and numbers document cards sequentially
        status, res, _ = self._req(
            "POST",
            "/api/search",
            json_body={"question": "В какие сроки рассматривается обращение клиента?"},
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["status"], "answered")
        self.assertTrue(res["citations"])
        self.assertEqual([d["rank"] for d in res["documents"]], list(range(1, len(res["documents"]) + 1)))
        self.assertIn("historyEntry", res)

        # History persists & returns saved payload
        status, hist, _ = self._req("GET", "/api/history", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(hist["items"]), 1)
        entry_id = hist["items"][0]["id"]

        status, entry, _ = self._req("GET", f"/api/history/{entry_id}", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(entry["result"]["status"], "answered")

        # Out-of-scope query returns no_matches or insufficient with empty documents cleanly
        status, empty, _ = self._req(
            "POST",
            "/api/search",
            json_body={"question": "Квантовые технологии и обращение клиента"},
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(empty["status"], "insufficient")
        self.assertEqual(empty["documents"], [])

        status, nomatch, _ = self._req(
            "POST",
            "/api/search",
            json_body={"question": "Квантовая телепортация"},
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(nomatch["status"], "no_matches")
        self.assertEqual(nomatch["documents"], [])

        # Graceful degradation when LLM fails -> BM25 documents are still returned!
        self.fail_llm = True
        status, degraded, _ = self._req(
            "POST",
            "/api/search",
            json_body={"question": "идентификация клиента 115-ФЗ"},
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(degraded["status"], "generation_error")
        self.assertTrue(degraded["documents"])
        self.assertIn("ebpi-115fz", [d["id"] for d in degraded["documents"]])

        # Logout invalidates cookie
        status, _, _ = self._req("POST", "/api/auth/logout", cookie=cookie)
        self.assertEqual(status, 200)
        status, me, _ = self._req("GET", "/api/auth/me", cookie=cookie)
        self.assertFalse(me["authenticated"])

    def test_multipart_parser_and_ocr_validation(self):
        ctype, payload = build_multipart("file", "scan.png", b"\x89PNG\r\n\x1a\nfake-bytes")
        name, data = parse_multipart_file(ctype, payload)
        self.assertEqual(name, "scan.png")
        self.assertEqual(data, b"\x89PNG\r\n\x1a\nfake-bytes")

        # Reject invalid/corrupted file via HTTP API
        bad_ctype, bad_payload = build_multipart("file", "bad.png", b"not a real png file")
        status, err, _ = self._req(
            "POST",
            "/api/ocr/extract",
            raw_body=bad_payload,
            headers={"Content-Type": bad_ctype},
        )
        self.assertEqual(status, 400)
        self.assertIn("error", err)

    def test_real_macos_vision_ocr_end_to_end_on_generated_png(self):
        if sys.platform != "darwin" or shutil.which("swiftc") is None:
            self.skipTest("Apple Vision OCR requires macOS with swiftc")
        png_path = Path(self._tmp.name) / "scan_115fz.png"
        ok = render_russian_text_png(
            [
                "Федеральный закон от 07.08.2001 № 115-ФЗ",
                "Статья 7. Права и обязанности организаций",
                "Кредитная организация обязана до приема на обслуживание",
                "идентифицировать клиента и вправе отказать в проведении операции.",
            ],
            png_path,
        )
        if not ok:
            self.skipTest("Could not render test PNG with AppKit")

        ctype, body = build_multipart("file", png_path.name, png_path.read_bytes(), "image/png")
        status, extracted, _ = self._req(
            "POST",
            "/api/ocr/extract",
            raw_body=body,
            headers={"Content-Type": ctype},
        )
        self.assertEqual(status, 200, extracted)
        self.assertIn("115-ФЗ", extracted["requisites"]["acts"])
        self.assertIn("идентифицировать", extracted["extractedText"].casefold())

        status, matched, _ = self._req(
            "POST",
            "/api/ocr/match",
            json_body={
                "text": extracted["extractedText"],
                "requisites": extracted["requisites"],
                "includeSummary": False,
            },
        )
        self.assertEqual(status, 200, matched)
        self.assertIsNotNone(matched["bestMatch"])
        self.assertEqual(matched["bestMatch"]["id"], "ebpi-115fz")

    def test_public_tunnel_mode_demo_files_and_llm_fallback_cache(self):
        # Enable public mode (as in present.py / --public)
        self.ctx.public = True

        # Cross-site origin is still rejected (CSRF protection)
        status, _, _ = self._req(
            "POST",
            "/api/auth/register",
            json_body={"name": "Хакер", "email": "x@evil.test", "password": "password123", "repeat": "password123"},
            headers={"Host": "demo.trycloudflare.com", "Origin": "https://evil.example", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(status, 403)

        # Same-origin HTTPS tunnel request succeeds and marks cookie Secure
        status, reg, headers = self._req(
            "POST",
            "/api/auth/register",
            json_body={"name": "Денис", "email": "denis@demo.ru", "password": "password123", "repeat": "password123"},
            headers={
                "Host": "demo.trycloudflare.com",
                "Origin": "https://demo.trycloudflare.com",
                "X-Forwarded-Proto": "https",
            },
        )
        self.assertEqual(status, 201, reg)
        self.assertIn("Secure", headers.get("Set-Cookie", ""))
        self.assertIn("HttpOnly", headers.get("Set-Cookie", ""))

        # First search succeeds live and populates answer_cache
        q = "В какие сроки рассматривается обращение клиента?"
        status, live, _ = self._req(
            "POST",
            "/api/search",
            json_body={"question": q},
            headers={"Host": "demo.trycloudflare.com", "Origin": "https://demo.trycloudflare.com"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(live["status"], "answered")

        # If LLM later errors out for the same question, verified cached answer kicks in transparently!
        self.fail_llm = True
        status, cached, _ = self._req(
            "POST",
            "/api/search",
            json_body={"question": q},
            headers={"Host": "demo.trycloudflare.com", "Origin": "https://demo.trycloudflare.com"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(cached["status"], "answered")
        self.assertTrue(cached.get("fromCache"))

        # Demo sample files endpoint works
        status, demo_list, _ = self._req("GET", "/api/demo-files")
        self.assertEqual(status, 200)
        names = [item["filename"] for item in demo_list["items"]]
        self.assertIn("scan_442fz.jpg", names)
        self.assertIn("scan_762p.pdf", names)
        status, jpg_bytes, _ = self._req("GET", "/demo-files/scan_442fz.jpg")
        self.assertEqual(status, 200)
        self.assertTrue(jpg_bytes.startswith(b"\xff\xd8\xff"))

        # Cross-origin Vercel frontend: OPTIONS preflight + Bearer token auth works across domains!
        vercel_origin = "https://cbr-nirs.vercel.app"
        status, _, pre_headers = self._req(
            "OPTIONS",
            "/api/auth/register",
            headers={"Host": "demo.run.pinggy-free.link", "Origin": vercel_origin},
        )
        self.assertEqual(status, 204)
        self.assertEqual(pre_headers.get("Access-Control-Allow-Origin"), vercel_origin)
        self.assertIn("Authorization", pre_headers.get("Access-Control-Allow-Headers", ""))
        self.assertIn("X-Pinggy-No-Screen", pre_headers.get("Access-Control-Allow-Headers", ""))

        status, vreg, vheaders = self._req(
            "POST",
            "/api/auth/register",
            json_body={"name": "Варвара Vercel", "email": "vercel@demo.ru", "password": "password123", "repeat": "password123"},
            headers={"Host": "demo.run.pinggy-free.link", "Origin": vercel_origin},
        )
        self.assertEqual(status, 201, vreg)
        self.assertEqual(vheaders.get("Access-Control-Allow-Origin"), vercel_origin)
        token = vreg.get("token")
        self.assertTrue(token)

        # Bearer token authenticates cross-origin without any cookie!
        status, vme, _ = self._req(
            "GET",
            "/api/auth/me",
            headers={"Host": "demo.run.pinggy-free.link", "Origin": vercel_origin, "Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(vme["authenticated"])
        self.assertEqual(vme["user"]["name"], "Варвара Vercel")


if __name__ == "__main__":
    unittest.main()
