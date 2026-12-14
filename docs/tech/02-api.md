# 02. Контракт HTTP API

Сервер по умолчанию слушает `http://127.0.0.1:8000` (`python -m backend`) или `http://127.0.0.1:8765` (`python -m demo`). Все ответы API возвращаются в `application/json; charset=utf-8` (с поддержкой `Content-Encoding: gzip`).

## Проверка состояния и образцы

| Метод и путь | Назначение | Параметры / тело | Ответ |
| --- | --- | --- | --- |
| `GET /api/health` | Проверка готовности сервера и корпуса | — | `{ ok, documents, passages, ocrReady, llmConfigured, model, provider }` |
| `GET /api/demo-files` | Список готовых образцов для проверки распознавания | — | `{ items: [{ filename, label, size, ext, url }] }` |
| `GET /demo-files/{name}` | Скачивание файла-образца из `frontend/demo-files/` | — | Бинарный файл с корректным `Content-Type` |

## Поиск и ответы по источникам

| Метод и путь | Назначение | Тело запроса | Ответ |
| --- | --- | --- | --- |
| `POST /api/search` | Поиск с ответом и обогащёнными карточками документов (сохраняет историю для вошедшего пользователя) | `{ question, saveHistory?: bool, refresh?: bool }` | `{ status, question, answer, model, provider, error, citations, sources, documents, fromCache? }` |
| `POST /api/answer` | Совместимый эндпоинт КТ2 (не сохраняет историю по умолчанию) | `{ question }` | Тот же формат ответа |

Значения `status`:

- `answered` — сформирован ответ с валидными ссылками `[1]`, `[2]` и списком процитированных и дополнительных документов (до 5 карточек).
- `insufficient` — в найденных материалах недостаточно сведений для подтверждённого ответа.
- `no_matches` — по запросу нет совпадений в корпусе.
- `generation_error` — модель недоступна; возвращается сообщение в `error` и до 5 наиболее подходящих документов из BM25.

## Каталог и карточка документа

| Метод и путь | Назначение | Query-параметры | Ответ |
| --- | --- | --- | --- |
| `GET /api/catalog` | Фильтрация и пагинация по 4 097 документам | `q`, `status`, `type`, `page` (по умолч. 1), `page_size` (1..50) | `{ items, total, allTotal, page, pageSize, totalPages, statusCounts, statuses, types }` |
| `GET /api/documents/{id}` | Детали документа, выбранный фрагмент, разделы и связанные акты | `passage_id`, `q` (поиск внутри документа), `offset`, `limit`, `compact=1`, `only_passage=1` | Карточка документа, `selectedPassage`, `passages`, `passagesTotal`, `relatedDocuments` |

Режим `compact=1` не дублирует полный текст всех разделов в массиве `passages` (передаются `passageId`, `section`, `url`, `updated`), а `only_passage=1` возвращает только `{ id, selectedPassage }` при переключении раздела.

## Авторизация и история поиска

Сессия передаётся через `HttpOnly` cookie `cbr_session` (при локальном запуске) или заголовок `Authorization: Bearer <token>` (при кросс-доменной работе).

| Метод и путь | Назначение | Тело запроса | Ответ |
| --- | --- | --- | --- |
| `GET /api/auth/me` | Текущий пользователь | — | `{ authenticated, user }` |
| `POST /api/auth/register` | Регистрация | `{ name, email, password, repeat }` | `201`: `{ authenticated: true, user, token }` + `Set-Cookie` |
| `POST /api/auth/login` | Вход | `{ email, password }` | `200`: `{ authenticated: true, user, token }` + `Set-Cookie` |
| `POST /api/auth/logout` | Выход и удаление сессии | — | `200`: `{ authenticated: false, user: null }` |
| `GET /api/history` | Список сохранённых запросов пользователя | — | `{ items: [{ id, query, status, count, created_at }] }` |
| `GET /api/history/{id}` | Полный сохранённый результат запроса | — | `{ id, query, status, count, created_at, result }` |
| `DELETE /api/history/{id}` | Удаление одной записи | — | `{ deleted: true }` |
| `DELETE /api/history` | Очистка всей истории пользователя | — | `{ deletedCount }` |

## Распознавание документов

| Метод и путь | Назначение | Тело запроса | Ответ |
| --- | --- | --- | --- |
| `POST /api/ocr/extract` | Извлечение текста и реквизитов из загруженного файла | `multipart/form-data` (`file`) или raw bytes + `X-Filename` (до 20 МБ) | `{ filename, method, engine, totalPages, processedPages, confidence, charCount, wordCount, extractedText, requisites, suggestedQuery }` |
| `POST /api/ocr/match` | Поиск похожих и связанных документов по распознанному тексту + краткий анализ | `{ text, requisites?, includeSummary?: bool }` | `{ bestMatch, similarDocuments, allMatches, relatedDocuments, highlightedExcerpt, requisites, suggestedQuery, aiSummary }` |
| `POST /api/ocr/analyze` | Объединённый вызов `extract` + `match` за один запрос | `multipart/form-data` (`file`) | Объединённый объект обоих этапов |

## Коды ошибок и защита

- `400 Bad Request` — пустой или некорректный ввод, неподдерживаемый формат или повреждённый файл.
- `401 Unauthorized` — обращение к `/api/history` без действующей сессии или неверный пароль при входе.
- `403 Forbidden` — запрос с неразрешённого `Origin` / `Host` (в локальном режиме разрешён только `localhost` / `127.0.0.1`; в `--public` режиме — свой хост, `https://*.vercel.app`, `localhost` и адреса из `VERCEL_URL` / `ALLOWED_ORIGINS`).
- `404 Not Found` — документ, запись истории или маршрут не найдены.
- `413 Payload Too Large` — превышен лимит загрузки 20 МБ.
- `415 Unsupported Media Type` — передан не `application/json` на JSON-эндпоинт.
