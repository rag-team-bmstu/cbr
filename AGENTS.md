# Правила работы с репозиторием

## Архитектурные границы

- `cbr_bm25/` — поисковый движок BM25, стемминг Snowball, загрузка корпуса и бенчмарк. Не нарушать совместимость CLI (`python -m cbr_bm25 search`, `python -m cbr_bm25 benchmark`) и детерминизм ранжирования.
- `demo/` — базовый модуль промптов и генерации ответов (`demo/answer.py`) и совместимая точка запуска (`python -m demo`, порт `8765`, контракт `POST /api/answer`).
- `backend/` — основной веб-сервер (`python -m backend`, порт `8000`), SQLite-хранилище (`data/app.db`), каталог 4 097 документов, граф правовых связей, сервис генерации ответов и локальный OCR.
- `frontend/` — статический веб-интерфейс без сторонних фреймворков и сборщиков (HTML, CSS, JS, ассеты и образцы документов).
- `docs/` — продуктовые спецификации (`docs/product/`), техническая документация (`docs/tech/`, `docs/technical.md`) и лист проверки разметки (`docs/relevance-review.md`).

## Порядок внесения изменений

1. Перед правкой поведения сверить соответствующую спецификацию в `docs/product/` и `docs/tech/` (или `docs/technical.md`).
2. При изменении API, формата данных, интерфейса или правил ранжирования обновить документацию и зафиксировать изменения в `CHANGE_HISTORY.md`.
3. Не коммитить локальные секреты и временные файлы: `.env`, `data/app.db`, `.cache/`, `.venv/`, `.vercel/`. В `frontend/config.js` должна храниться пустая строка `apiBase: ''`.
4. Не менять корпус `data/corpus.jsonl.gz` и разметку `data/questions.jsonl` без пересчёта `reports/bm25-at-3.json` и обновления `reports/README.md`.

## Обязательные проверки перед коммитом

```bash
node --check frontend/config.js frontend/script.js
.venv/bin/python -m unittest discover -s tests -v
```

При изменении алгоритма поиска или токенизации дополнительно прогнать бенчмарк и убедиться, что метрики не деградировали:

```bash
.venv/bin/python -m cbr_bm25 benchmark --split all --tokenizer both --top-k 3 --output /tmp/cbr-benchmark.json
```
