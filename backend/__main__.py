"""Entry point for running the unified financial regulatory RAG web application."""

from __future__ import annotations

import argparse
from pathlib import Path

from backend.api.server import AppContext, FRONTEND_DIR, create_server
from backend.database.storage import Database
from backend.search.catalog import SearchEngine
from backend.services.ocr import OCRService
from backend.services.rag import API_KEY_VARIABLE, RAGService, _read_env_var, read_api_key
from cbr_bm25 import CORPUS_PATH
from demo.answer import COARENA_FREE_MODELS


ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Запуск локального веб-приложения RAG-поиска и OCR.")
    parser.add_argument("--host", default=None, help="хост сервера (по умолчанию 127.0.0.1, с --public — 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8000, help="порт сервера (по умолчанию 8000)")
    parser.add_argument(
        "--public",
        action="store_true",
        help="разрешить доступ по LAN, HTTPS-туннелю и кросс-доменному фронтенду (Vercel)",
    )
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="дополнительный разрешённый Origin для CORS (можно указывать несколько раз)",
    )
    parser.add_argument(
        "--model",
        choices=COARENA_FREE_MODELS,
        default=COARENA_FREE_MODELS[0],
        help="бесплатная модель Coarena для генерации ответов",
    )
    parser.add_argument("--corpus", type=Path, default=CORPUS_PATH, help="путь к файлу корпуса")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "app.db", help="путь к SQLite БД")
    parser.add_argument("--no-cache", action="store_true", help="не использовать дисковый кэш индекса")
    args = parser.parse_args(argv)

    bind_host = args.host or ("0.0.0.0" if args.public else "127.0.0.1")
    cache_dir = None if args.no_cache else ROOT / ".cache"
    try:
        print("Загрузка корпуса и поискового индекса...", flush=True)
        engine = SearchEngine.load(args.corpus, cache_dir=cache_dir, tokenizer="stem")
        db = Database(args.db)
        key = read_api_key(ROOT)
        rag = RAGService(engine, api_key=key, model=args.model, db=db)
        ocr = OCRService(cache_dir=ROOT / ".cache")
        ocr_ready = ocr.warmup()
        print(
            f"OCR-модуль: {'Apple Vision готов' if ocr_ready else 'резервный режим (PDF text / Tesseract)'}",
            flush=True,
        )
        env_origins = [
            item.strip()
            for item in (
                _read_env_var("VERCEL_URL", ROOT),
                *_read_env_var("ALLOWED_ORIGINS", ROOT).split(","),
                *args.allow_origin,
            )
            if item.strip()
        ]
        ctx = AppContext(
            engine=engine,
            db=db,
            rag=rag,
            ocr=ocr,
            frontend_dir=FRONTEND_DIR,
            public=args.public,
            allowed_origins=tuple(dict.fromkeys(env_origins)),
        )
        with create_server(ctx, host=bind_host, port=args.port) as server:
            display_host = "127.0.0.1" if bind_host == "0.0.0.0" else bind_host
            mode = "публичный (LAN / HTTPS-туннель)" if args.public else "локальный"
            print(f"Режим сервера: {mode}", flush=True)
            print(f"Приложение доступно: http://{display_host}:{server.server_port}", flush=True)
            if not key:
                print(
                    f"Внимание: {API_KEY_VARIABLE} не задан в .env — поиск BM25, каталог и OCR работают, "
                    "а для генерации ответов LLM добавьте ключ.",
                    flush=True,
                )
            server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.", flush=True)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Ошибка запуска: {exc}\n")


if __name__ == "__main__":
    main()
