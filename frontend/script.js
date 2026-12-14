'use strict';

const $ = (id) => document.getElementById(id);

const esc = (value) =>
    String(value ?? '').replace(/[&<>"']/g, (ch) => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[ch]));

const safeUrl = (url) => (/^https?:\/\//i.test(String(url || '')) ? String(url) : '');

const formatNumber = (n) => Number(n || 0).toLocaleString('ru-RU');

const formatDate = (iso) => {
    if (!iso || typeof iso !== 'string') return '';
    const match = iso.match(/^(\d{4})-(\d{2})-(\d{2})/);
    return match ? `${match[3]}.${match[2]}.${match[1]}` : iso;
};

const formatFileSize = (bytes) => {
    if (bytes < 1024) return `${bytes} Б`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} МБ`;
};

const formatDocTitle = (doc) => {
    const title = doc.title || 'Документ';
    if (doc.number && !title.toLocaleLowerCase('ru').includes(doc.number.toLocaleLowerCase('ru'))) {
        return `${title} · № ${doc.number}`;
    }
    return title;
};

const formatDateLine = (doc) => {
    const parts = [];
    if (doc.effectiveFrom) {
        parts.push(`${doc.dateLabel || 'Дата'}: ${formatDate(doc.effectiveFrom)}`);
    }
    if (doc.effectiveTo) {
        parts.push(`Утратил силу: ${formatDate(doc.effectiveTo)}`);
    }
    return parts.join(' · ');
};

const trimSnippet = (text, maxLen = 340) => {
    const clean = String(text || '').replace(/\s+/g, ' ').trim();
    if (clean.length <= maxLen) return clean;
    const cut = clean.slice(0, maxLen).replace(/\s+\S*$/, '');
    return `${(cut || clean.slice(0, maxLen)).replace(/[.,;:]+$/, '')}…`;
};

const statusBadge = (doc) =>
    `<span class="status ${esc(doc.status || 'reference')}">${esc(doc.statusLabel || 'Документ')}</span>`;

const STORAGE_API_KEY = 'cbr_api_base';
const STORAGE_CONFIG_API_KEY = 'cbr_config_api_base';
const STORAGE_TOKEN_KEY = 'cbr_session_token';
const SESSION_DRAFT_KEY = 'cbr_search_draft';

function friendlyError(err, fallback = 'Не удалось связаться с сервером. Проверьте подключение и повторите попытку.') {
    const raw = String(err?.message || '').trim();
    if (!raw) return fallback;
    if (/failed to fetch|load failed|networkerror|network request failed|fetch|cors|ssl|timeout|timed out|abort/i.test(raw)) {
        return fallback;
    }
    if (/^[A-Za-z0-9\s.:/()-]+$/.test(raw) && !/HTTP \d{3}/.test(raw)) {
        return fallback;
    }
    return raw;
}

function sessionRead(key) {
    try { return sessionStorage.getItem(key) || ''; } catch { return ''; }
}

function sessionWrite(key, value) {
    try {
        if (value) sessionStorage.setItem(key, value);
        else sessionStorage.removeItem(key);
    } catch { /* ignore storage errors */ }
}

function storageRead(key) {
    try { return localStorage.getItem(key) || ''; } catch { return ''; }
}

function storageWrite(key, value) {
    try {
        if (value) localStorage.setItem(key, value);
        else localStorage.removeItem(key);
    } catch { /* ignore private-mode storage errors */ }
}

function normalizeApiBase(raw) {
    const trimmed = String(raw || '').trim().replace(/\/+$/, '');
    if (!trimmed) return '';
    try {
        const parsed = new URL(trimmed);
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
        return `${parsed.protocol}//${parsed.host}`;
    } catch {
        return '';
    }
}

function initApiBase() {
    const params = new URLSearchParams(window.location.search);
    const fromQuery = params.get('api');
    const configured = normalizeApiBase(window.APP_CONFIG?.apiBase || '');

    if (fromQuery !== null) {
        const normalized = normalizeApiBase(fromQuery);
        storageWrite(STORAGE_API_KEY, normalized);
        if (configured) storageWrite(STORAGE_CONFIG_API_KEY, configured);
        params.delete('api');
        const nextQuery = params.toString();
        const cleanUrl = `${window.location.pathname}${nextQuery ? `?${nextQuery}` : ''}${window.location.hash}`;
        try { window.history.replaceState(null, '', cleanUrl); } catch { /* ignore */ }
        return normalized;
    }

    // If config.js was updated with a fresh tunnel URL on a new Vercel deploy, adopt it automatically!
    const lastConfig = normalizeApiBase(storageRead(STORAGE_CONFIG_API_KEY));
    if (configured && configured !== lastConfig) {
        storageWrite(STORAGE_CONFIG_API_KEY, configured);
        storageWrite(STORAGE_API_KEY, '');
        return configured;
    }

    const saved = normalizeApiBase(storageRead(STORAGE_API_KEY));
    if (saved) return saved;
    return configured;
}

function apiUrl(path) {
    if (/^https?:\/\//i.test(path)) return path;
    return state.apiBase ? `${state.apiBase}${path}` : path;
}

function needsAuthHeader(path, method = 'GET') {
    if (String(method).toUpperCase() !== 'GET') return true;
    return /^\/api\/(auth|history)/.test(path);
}

function apiHeaders(extra = {}, { withAuth = true } = {}) {
    const headers = { ...extra };
    if (withAuth && state.sessionToken) {
        headers.Authorization = `Bearer ${state.sessionToken}`;
    }
    return headers;
}

function setSessionToken(token) {
    state.sessionToken = token || '';
    storageWrite(STORAGE_TOKEN_KEY, state.sessionToken);
}

let remoteConfigRefreshPromise = null;

async function refreshRemoteApiBase() {
    if (remoteConfigRefreshPromise) return remoteConfigRefreshPromise;
    remoteConfigRefreshPromise = (async () => {
        try {
            const resp = await fetch(`config.js?t=${Date.now()}`, { cache: 'no-store' });
            if (!resp.ok) return false;
            const text = await resp.text();
            const match = text.match(/apiBase\s*:\s*["']([^"']+)["']/);
            const nextBase = normalizeApiBase(match ? match[1] : '');
            if (nextBase && nextBase !== state.apiBase) {
                state.apiBase = nextBase;
                storageWrite(STORAGE_CONFIG_API_KEY, nextBase);
                storageWrite(STORAGE_API_KEY, '');
                state.docCache.clear();
                state.docInFlight.clear();
                state.passageCache.clear();
                return true;
            }
        } catch {
            // Ignore when config.js is unavailable
        }
        return false;
    })();
    try {
        return await remoteConfigRefreshPromise;
    } finally {
        remoteConfigRefreshPromise = null;
    }
}

async function apiRequest(url, options = {}) {
    const method = options.method || 'GET';
    const withAuth = needsAuthHeader(url, method);
    const doFetch = () => fetch(apiUrl(url), {
        credentials: state.apiBase ? 'omit' : 'same-origin',
        ...options,
        headers: apiHeaders(options.headers || {}, { withAuth }),
    });

    let response;
    try {
        response = await doFetch();
    } catch (networkErr) {
        if (networkErr?.name === 'AbortError') throw networkErr;
        // If remote tunnel rotated while tab was open, transparently reload config.js and retry once
        if (state.apiBase && await refreshRemoteApiBase()) {
            try {
                response = await doFetch();
            } catch (retryErr) {
                if (retryErr?.name === 'AbortError') throw retryErr;
                const wrapped = new Error(friendlyError(retryErr));
                wrapped.isNetwork = true;
                throw wrapped;
            }
        } else {
            const wrapped = new Error(friendlyError(networkErr));
            wrapped.isNetwork = true;
            throw wrapped;
        }
    }

    let data = {};
    const contentType = response.headers.get('content-type') || '';
    if (contentType.includes('application/json')) {
        data = await response.json();
    }
    if (!response.ok) {
        if (response.status === 401 && state.sessionToken) {
            setSessionToken('');
        }
        const err = new Error(data.error || `Ошибка сервера (HTTP ${response.status})`);
        err.status = response.status;
        err.data = data;
        throw err;
    }
    return data;
}

/* ==============================
   APPLICATION STATE
============================== */

const state = {
    apiBase: initApiBase(),
    sessionToken: storageRead(STORAGE_TOKEN_KEY),
    user: null,
    screen: 'search',
    registerMode: false,
    lastQuery: '',
    catalog: {
        q: '',
        status: '',
        type: '',
        page: 1,
        typesLoaded: false,
        debounceTimer: null,
        controller: null,
    },
    searchController: null,
    docCache: new Map(),
    docInFlight: new Map(),
    passageCache: new Map(),
    drawer: {
        trail: [],
        returnFocus: null,
        currentDoc: null,
        controller: null,
        passageTimer: null,
    },
    upload: {
        file: null,
        previewUrl: null,
        controller: null,
        lastExtractedText: '',
        lastSuggestedQuery: '',
        expandedText: false,
        demoFiles: null,
    },
};

/* ==============================
   SHARED CARD RENDERING
============================== */

function renderCards(docs, { showSection = true } = {}) {
    return docs.map((doc, idx) => {
        const num = doc.rank ?? idx + 1;
        const dateLine = formatDateLine(doc);
        const citedNums = Array.isArray(doc.citationNumbers) && doc.citationNumbers.length
            ? doc.citationNumbers
            : (doc.cited && doc.citationNumber ? [doc.citationNumber] : []);
        const citedTag = citedNums.length
            ? `<span class="cited-pill">В ответе [${citedNums.join(', ')}]</span>`
            : '';
        const relationTag = doc.relation
            ? `<span class="relation-tag">${esc(doc.relation)}</span>`
            : '';
        const sectionHtml = showSection && doc.section
            ? `<div class="result-section-label">${esc(doc.section)}</div>`
            : '';
        const extUrl = safeUrl(doc.url || doc.documentUrl);
        const extLink = extUrl
            ? `<a class="external-inline" href="${esc(extUrl)}" target="_blank" rel="noopener noreferrer">Оригинал ↗</a>`
            : '';
        const snippet = trimSnippet(doc.fragment || '');

        return `
            <article class="result-card">
                <div class="result-number">${esc(num)}</div>
                <div class="result-content">
                    <h3>${esc(formatDocTitle(doc))}</h3>
                    <div class="result-meta">${esc(doc.type || '')} · ${esc(doc.organisation || '')}</div>
                    <div class="badge-row">
                        ${statusBadge(doc)}
                        ${citedTag}
                        ${relationTag}
                    </div>
                    ${sectionHtml}
                    ${dateLine ? `<p>${esc(dateLine)}</p>` : ''}
                    ${snippet ? `<p>${esc(snippet)}</p>` : ''}
                    <div class="card-actions">
                        <button
                            type="button"
                            class="source-button"
                            data-doc="${esc(doc.id)}"
                            data-passage="${esc(doc.passageId || '')}"
                        >
                            Подробнее →<span class="sr-only"> ${esc(doc.title)}</span>
                        </button>
                        ${extLink}
                    </div>
                </div>
            </article>
        `;
    }).join('');
}

/* ==============================
   NAVIGATION
============================== */

function navigate(next, { reset = false } = {}) {
    window.scrollTo({ top: 0, behavior: 'instant' });
    closeDrawer(false);
    closeMenu();
    state.screen = next;

    for (const name of ['search', 'catalog', 'history', 'upload']) {
        $(`${name}Screen`).classList.toggle('hidden', name !== next);
    }

    document.querySelectorAll('nav [data-nav]').forEach((btn) => {
        if (btn.dataset.nav === next) {
            btn.setAttribute('aria-current', 'page');
        } else {
            btn.removeAttribute('aria-current');
        }
    });

    if (next === 'search' && reset) resetSearch();
    if (next === 'catalog') loadCatalog();
    if (next === 'history') loadHistory();
    if (next === 'upload') renderUpload();
}

function resetSearch() {
    state.searchController?.abort();
    document.body.classList.remove('search-active');
    ['loadingState', 'resultsState', 'noResultsState'].forEach((id) => $(id).classList.add('hidden'));
    $('historyReplayBar').classList.add('hidden');
    $('searchInput').value = '';
    state.lastQuery = '';
    sessionWrite(SESSION_DRAFT_KEY, '');
    updateInput();
}

function updateInput() {
    const val = $('searchInput').value;
    sessionWrite(SESSION_DRAFT_KEY, val);
    $('clearButton').classList.toggle('visible', Boolean(val));
    $('validationMessage').classList.remove('visible');
    $('inputWrapper').classList.remove('error');
}

/* ==============================
   RAG SEARCH
============================== */

function renderAnswerParagraph(answerText, citations) {
    const byNum = new Map((citations || []).map((c) => [String(c.citationNumber), c]));
    const parts = [];
    let cursor = 0;
    const regex = /\[(\d+)\]/g;
    let match;

    while ((match = regex.exec(answerText)) !== null) {
        if (match.index > cursor) {
            parts.push(esc(answerText.slice(cursor, match.index)));
        }
        const num = match[1];
        const source = byNum.get(num);
        if (source) {
            const tooltip = `${formatDocTitle(source)}${source.section ? ` — ${source.section}` : ''}`;
            parts.push(
                `<button type="button" class="cite-chip" data-doc="${esc(source.id)}" data-passage="${esc(source.passageId || '')}" title="${esc(tooltip)}">[${esc(num)}]</button>`
            );
        } else {
            parts.push(esc(match[0]));
        }
        cursor = match.index + match[0].length;
    }
    if (cursor < answerText.length) {
        parts.push(esc(answerText.slice(cursor)));
    }
    return parts.join('');
}

function renderSearchResult(data, { fromHistory = false, historyDate = null } = {}) {
    $('loadingState').classList.add('hidden');
    const docs = Array.isArray(data.documents) ? data.documents : [];
    const citations = Array.isArray(data.citations) ? data.citations : [];
    const status = data.status || 'no_matches';

    const replayBar = $('historyReplayBar');
    if (fromHistory) {
        const dt = historyDate ? new Date(historyDate) : null;
        const when = dt && !Number.isNaN(dt.getTime())
            ? dt.toLocaleString('ru-RU', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })
            : '';
        $('historyReplayLabel').textContent = when
            ? `Сохранённый результат из истории (${when})`
            : 'Сохранённый результат из истории';
        replayBar.classList.remove('hidden');
    } else {
        replayBar.classList.add('hidden');
    }

    if ((status === 'no_matches' || status === 'insufficient') && docs.length === 0) {
        $('resultsState').classList.add('hidden');
        $('noResultsTitle').textContent = status === 'insufficient'
            ? 'Недостаточно сведений в базе документов.'
            : 'По вашему запросу ничего не найдено.';
        $('noResultsText').textContent = status === 'insufficient'
            ? 'Попробуйте уточнить формулировку вопроса, указать конкретный финансовый продукт или номер нормативного акта.'
            : 'Попробуйте изменить формулировку или воспользоваться примерами запросов ниже.';
        $('noResultsState').classList.remove('hidden');
        return;
    }

    $('noResultsState').classList.add('hidden');
    $('resultsState').classList.remove('hidden');

    const answerEl = $('answerText');
    const sourcesEl = $('answerSources');

    if (status === 'answered') {
        answerEl.innerHTML = renderAnswerParagraph(data.answer || '', citations);

        const uniqueCited = [];
        const seen = new Set();
        for (const c of citations) {
            if (!seen.has(c.id)) {
                seen.add(c.id);
                uniqueCited.push(c);
            }
        }
        if (uniqueCited.length) {
            const links = uniqueCited.map((c) =>
                `<button type="button" class="source-inline-link" data-doc="${esc(c.id)}" data-passage="${esc(c.passageId || '')}">${esc(formatDocTitle(c))}</button>`
            );
            sourcesEl.innerHTML = `Ответ сформирован на основе: ${links.join('; ')}`;
        } else {
            sourcesEl.textContent = '';
        }
    } else if (status === 'generation_error') {
        answerEl.innerHTML = `<div class="answer-warning">${esc(data.error || 'Формирование ответа временно недоступно.')} Ниже показаны наиболее подходящие документы из базы.</div>`;
        sourcesEl.textContent = docs.length
            ? `Подобрано документов: ${docs.length}`
            : '';
    } else {
        answerEl.textContent = data.answer || data.insufficientMessage || '';
        sourcesEl.textContent = '';
    }

    $('resultsCount').textContent = `Найдено: ${docs.length}`;
    $('searchDocuments').innerHTML = renderCards(docs);

    // Pre-warm the top 2 cited documents in the background so opening a source feels instant
    docs.slice(0, 2).forEach((doc) => prefetchDocument(doc.id, doc.passageId || ''));
}

async function runSearch(query, { saveHistory = true, refresh = false } = {}) {
    const trimmed = String(query || '').trim();
    $('searchInput').value = trimmed;
    updateInput();

    if (!trimmed) {
        $('validationMessage').classList.add('visible');
        $('inputWrapper').classList.add('error');
        $('searchInput').focus();
        return;
    }

    state.lastQuery = trimmed;
    state.searchController?.abort();
    const controller = new AbortController();
    state.searchController = controller;

    document.body.classList.add('search-active');
    ['resultsState', 'noResultsState'].forEach((id) => $(id).classList.add('hidden'));
    $('loadingSubtitle').textContent = 'Подбираем фрагменты из базы документов и формируем ответ с указанием источников.';
    $('loadingState').classList.remove('hidden');
    $('searchSubmit').disabled = true;

    try {
        const data = await apiRequest('/api/search', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ question: trimmed, saveHistory, refresh }),
            signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        renderSearchResult(data);
    } catch (err) {
        if (err.name === 'AbortError') return;
        $('loadingState').classList.add('hidden');
        $('resultsState').classList.add('hidden');
        $('noResultsTitle').textContent = 'Не удалось выполнить поиск';
        $('noResultsText').textContent = friendlyError(err, 'Не удалось связаться с сервером. Проверьте подключение и повторите попытку.');
        $('noResultsState').classList.remove('hidden');
    } finally {
        if (state.searchController === controller) {
            $('searchSubmit').disabled = false;
        }
    }
}

$('searchForm').onsubmit = (e) => {
    e.preventDefault();
    runSearch($('searchInput').value);
};
$('searchInput').oninput = updateInput;
$('clearButton').onclick = () => {
    $('searchInput').value = '';
    updateInput();
    $('searchInput').focus();
};
$('logoButton').onclick = () => navigate('search', { reset: true });
$('refreshHistorySearch').onclick = () => {
    if (state.lastQuery) runSearch(state.lastQuery, { saveHistory: true, refresh: true });
};

/* ==============================
   CATALOG (4 097 REAL DOCUMENTS)
============================== */

function renderCatalogStatusFilters(statuses, allTotal) {
    const buttons = [
        `<button type="button" data-status="" aria-pressed="${String(state.catalog.status === '')}">Все (${formatNumber(allTotal)})</button>`,
        ...statuses.map((item) =>
            `<button type="button" data-status="${esc(item.key)}" aria-pressed="${String(state.catalog.status === item.key)}">${esc(item.label)} (${formatNumber(item.count)})</button>`
        ),
    ];
    $('statusFilters').innerHTML = buttons.join('');
}

function renderCatalogPagination(page, totalPages) {
    const container = $('catalogPagination');
    if (totalPages <= 1) {
        container.classList.add('hidden');
        container.innerHTML = '';
        return;
    }
    container.classList.remove('hidden');
    container.innerHTML = `
        <button type="button" class="secondary" data-catalog-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>← Предыдущая</button>
        <span>Страница ${formatNumber(page)} из ${formatNumber(totalPages)}</span>
        <button type="button" class="secondary" data-catalog-page="${page + 1}" ${page >= totalPages ? 'disabled' : ''}>Следующая →</button>
    `;
}

async function loadCatalog() {
    state.catalog.controller?.abort();
    const controller = new AbortController();
    state.catalog.controller = controller;

    const params = new URLSearchParams({
        q: state.catalog.q,
        status: state.catalog.status,
        type: state.catalog.type,
        page: String(state.catalog.page),
        page_size: '20',
    });

    $('catalogCount').textContent = 'Загрузка каталога...';

    try {
        const data = await apiRequest(`/api/catalog?${params.toString()}`, { signal: controller.signal });
        if (controller.signal.aborted) return;

        if (!state.catalog.typesLoaded && Array.isArray(data.types)) {
            const select = $('typeFilter');
            const current = state.catalog.type;
            select.innerHTML = '<option value="">Все типы</option>' +
                data.types.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
            select.value = current;
            state.catalog.typesLoaded = true;
        }

        renderCatalogStatusFilters(data.statuses || [], data.allTotal ?? data.total);

        const total = data.total || 0;
        const page = data.page || 1;
        const pageSize = data.pageSize || 20;
        const from = total ? (page - 1) * pageSize + 1 : 0;
        const to = Math.min(page * pageSize, total);
        $('catalogCount').textContent = total
            ? `Найдено документов: ${formatNumber(total)} · показаны ${formatNumber(from)}–${formatNumber(to)}`
            : 'Найдено документов: 0';

        if (!data.items || data.items.length === 0) {
            $('catalogDocuments').innerHTML = `
                <div class="state-card">
                    <h2>Документы не найдены</h2>
                    <p>Попробуйте изменить поисковый запрос или сбросить фильтры.</p>
                    <button type="button" class="secondary" id="resetFilters">Сбросить фильтры</button>
                </div>
            `;
        } else {
            $('catalogDocuments').innerHTML = renderCards(data.items, { showSection: false });
        }
        renderCatalogPagination(page, data.totalPages || 1);
    } catch (err) {
        if (err.name === 'AbortError') return;
        $('catalogCount').textContent = '';
        $('catalogDocuments').innerHTML = `
            <div class="state-card">
                <h2>Не удалось загрузить каталог</h2>
                <p>${esc(friendlyError(err))}</p>
            </div>
        `;
    }
}

$('catalogQuery').oninput = () => {
    clearTimeout(state.catalog.debounceTimer);
    state.catalog.q = $('catalogQuery').value.trim();
    state.catalog.page = 1;
    state.catalog.debounceTimer = setTimeout(loadCatalog, 180);
};

$('typeFilter').onchange = () => {
    state.catalog.type = $('typeFilter').value;
    state.catalog.page = 1;
    loadCatalog();
};

/* ==============================
   AUTHENTICATION (SQLite + Cookie)
============================== */

function closeMenu() {
    $('accountMenu').classList.add('hidden');
    $('accountButton').setAttribute('aria-expanded', 'false');
}

function updateAccount() {
    $('accountButton').textContent = state.user ? `${state.user.name} ▾` : 'Войти';
    if (state.screen === 'history') loadHistory();
}

function renderAuthForm() {
    const reg = state.registerMode;
    $('authTitle').textContent = reg ? 'Регистрация' : 'Вход';
    $('authSubtitle').textContent = reg
        ? 'Создайте аккаунт, чтобы сохранять историю ваших поисковых запросов.'
        : 'Войдите, чтобы получить доступ к сохранённой истории поиска.';
    $('authSwitch').textContent = reg
        ? 'Уже есть аккаунт? Войти'
        : 'Нет аккаунта? Зарегистрироваться';
    $('authForm').innerHTML = `
        ${reg ? '<label>Имя<input class="field" name="name" required maxlength="60" autocomplete="given-name"></label>' : ''}
        <label>Email<input class="field" name="email" type="email" required autocomplete="email"></label>
        <label>Пароль<input class="field" name="password" type="password" required minlength="6" autocomplete="${reg ? 'new-password' : 'current-password'}"></label>
        ${reg ? '<label>Повтор пароля<input class="field" name="repeat" type="password" required minlength="6" autocomplete="new-password"></label>' : ''}
        <p id="authError" role="alert"></p>
        <button type="submit" class="search-button" id="authSubmit">${reg ? 'Создать аккаунт' : 'Войти'}</button>
    `;
}

function openAuth() {
    state.registerMode = false;
    renderAuthForm();
    $('authDialog').showModal();
    $('authForm').querySelector('input')?.focus();
}

$('accountButton').onclick = () => {
    if (!state.user) return openAuth();
    const hidden = $('accountMenu').classList.toggle('hidden');
    $('accountButton').setAttribute('aria-expanded', String(!hidden));
};

$('authSwitch').onclick = () => {
    state.registerMode = !state.registerMode;
    renderAuthForm();
    $('authForm').querySelector('input')?.focus();
};

$('authForm').onsubmit = async (e) => {
    e.preventDefault();
    const formData = new FormData(e.target);
    const errorEl = $('authError');
    const submitBtn = $('authSubmit');
    errorEl.textContent = '';

    const email = String(formData.get('email') || '').trim();
    const password = String(formData.get('password') || '');

    if (state.registerMode) {
        const name = String(formData.get('name') || '').trim();
        const repeat = String(formData.get('repeat') || '');
        if (!name) {
            errorEl.textContent = 'Укажите ваше имя.';
            return;
        }
        if (password.length < 6) {
            errorEl.textContent = 'Пароль должен содержать не менее 6 символов.';
            return;
        }
        if (password !== repeat) {
            errorEl.textContent = 'Пароли не совпадают.';
            return;
        }
    }

    submitBtn.disabled = true;
    try {
        const endpoint = state.registerMode ? '/api/auth/register' : '/api/auth/login';
        const body = state.registerMode
            ? {
                name: String(formData.get('name') || '').trim(),
                email,
                password,
                repeat: String(formData.get('repeat') || ''),
            }
            : { email, password };
        const data = await apiRequest(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        state.user = data.user;
        if (data.token) setSessionToken(data.token);
        $('authDialog').close();
        $('authForm').reset();
        updateAccount();
    } catch (err) {
        errorEl.textContent = friendlyError(err, 'Не удалось выполнить вход. Проверьте подключение и повторите попытку.');
    } finally {
        submitBtn.disabled = false;
    }
};

$('authDialog').addEventListener('close', () => $('authForm').reset());

$('logoutButton').onclick = async () => {
    try {
        await apiRequest('/api/auth/logout', { method: 'POST' });
    } catch {
        // Ignore network errors on logout and still reset client state
    }
    state.user = null;
    setSessionToken('');
    closeMenu();
    updateAccount();
};

/* ==============================
   SEARCH HISTORY (PERSISTENT)
============================== */

function formatHistoryGroup(iso) {
    const dt = new Date(iso);
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const yesterday = new Date(today);
    yesterday.setDate(yesterday.getDate() - 1);
    if (dt >= today) return 'Сегодня';
    if (dt >= yesterday) return 'Вчера';
    return dt.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long', year: 'numeric' });
}

async function loadHistory() {
    const container = $('historyScreen');
    if (!state.user) {
        container.innerHTML = `
            <div class="state-card">
                <img class="empty-illustration" src="assets/empty-search.png" alt="">
                <h2>История поиска доступна после входа</h2>
                <p>Войдите или зарегистрируйтесь, чтобы сохранять запросы и возвращаться к результатам.</p>
                <button type="button" class="search-button" data-auth>Войти</button>
            </div>
        `;
        return;
    }

    container.innerHTML = `
        <div class="history-header">
            <div>
                <h1 class="screen-title">История поиска</h1>
                <p class="subtitle">Сохранённые запросы аккаунта ${esc(state.user.name)}</p>
            </div>
        </div>
        <p class="demo-note">Загрузка истории...</p>
    `;

    try {
        const data = await apiRequest('/api/history');
        const items = data.items || [];

        const headerHtml = `
            <div class="history-header">
                <div>
                    <h1 class="screen-title">История поиска</h1>
                    <p class="subtitle">Сохранённые запросы аккаунта ${esc(state.user.name)}</p>
                </div>
                ${items.length ? '<button type="button" class="secondary" id="clearHistoryButton">Очистить историю</button>' : ''}
            </div>
        `;

        if (!items.length) {
            container.innerHTML = `${headerHtml}
                <div class="state-card">
                    <h2>Пока нет запросов</h2>
                    <p>Выполните первый поиск — он автоматически сохранится здесь.</p>
                    <button type="button" class="secondary" data-nav="search">Перейти к поиску</button>
                </div>
            `;
            return;
        }

        const groups = new Map();
        for (const entry of items) {
            const group = formatHistoryGroup(entry.created_at);
            if (!groups.has(group)) groups.set(group, []);
            groups.get(group).push(entry);
        }

        let html = headerHtml;
        for (const [group, entries] of groups.entries()) {
            html += `<h2 class="group-title">${esc(group)}</h2>`;
            html += entries.map((h) => {
                const timeStr = new Date(h.created_at).toLocaleTimeString('ru-RU', {
                    hour: '2-digit',
                    minute: '2-digit',
                });
                return `
                    <div class="history-item-wrap">
                        <button type="button" class="history-row" data-history-id="${esc(h.id)}">
                            <span>${esc(h.query)}</span>
                            <small>${esc(timeStr)} · документов: ${esc(h.count)}</small>
                        </button>
                        <button
                            type="button"
                            class="history-delete"
                            data-delete-history="${esc(h.id)}"
                            aria-label="Удалить запрос из истории"
                            title="Удалить"
                        >×</button>
                    </div>
                `;
            }).join('');
        }
        container.innerHTML = html;
    } catch (err) {
        if (err.status === 401) {
            state.user = null;
            updateAccount();
            return;
        }
        container.innerHTML = `
            <div class="state-card">
                <h2>Не удалось загрузить историю</h2>
                <p>${esc(friendlyError(err))}</p>
            </div>
        `;
    }
}

async function openHistoryEntry(entryId) {
    navigate('search');
    document.body.classList.add('search-active');
    ['resultsState', 'noResultsState'].forEach((id) => $(id).classList.add('hidden'));
    $('loadingSubtitle').textContent = 'Загружаем сохранённый результат...';
    $('loadingState').classList.remove('hidden');

    try {
        const entry = await apiRequest(`/api/history/${encodeURIComponent(entryId)}`);
        $('searchInput').value = entry.query;
        state.lastQuery = entry.query;
        updateInput();
        renderSearchResult(entry.result, { fromHistory: true, historyDate: entry.created_at });
    } catch (err) {
        $('loadingState').classList.add('hidden');
        $('noResultsTitle').textContent = 'Не удалось открыть запись';
        $('noResultsText').textContent = friendlyError(err);
        $('noResultsState').classList.remove('hidden');
    }
}

/* ==============================
   SHARED DOCUMENT DRAWER
============================== */

function renderDrawerContent(doc) {
    state.drawer.currentDoc = doc;
    const selected = doc.selectedPassage || (doc.passages && doc.passages[0]) || null;
    const rows = [
        ...(doc.number ? [['Номер', doc.number]] : []),
        ['Тип', doc.type || doc.kindLabel || 'Документ'],
        ['Орган', doc.organisation || 'Официальный источник'],
        ['Статус', doc.statusLabel || 'Документ'],
        ...(doc.effectiveFrom ? [[doc.dateLabel || 'Дата', formatDate(doc.effectiveFrom)]] : []),
        ...(doc.adoptedDate && doc.adoptedDate !== doc.effectiveFrom ? [['Дата акта', formatDate(doc.adoptedDate)]] : []),
        ...(doc.effectiveTo ? [['Утратил силу', formatDate(doc.effectiveTo)]] : []),
        ['Фрагментов', formatNumber(doc.passageCount || 1)],
    ];

    const repealHtml = doc.repealedBy
        ? `<div class="drawer-repeal-note">
               Признан утратившим силу актом:
               <button type="button" class="source-button" data-related="${esc(doc.repealedBy.id)}">${esc(doc.repealedBy.title)} →</button>
           </div>`
        : '';

    const extUrl = safeUrl((selected && selected.url) || doc.url || doc.documentUrl);
    const extButton = extUrl
        ? `<a class="external-button" href="${esc(extUrl)}" target="_blank" rel="noopener noreferrer">Открыть оригинал документа ↗</a>`
        : '';

    const passages = doc.passages || [];
    const passagesBrowser = (doc.passageCount || 0) > 1
        ? `<div class="passages-browser">
               <h4>Разделы и фрагменты (${formatNumber(doc.passagesTotal ?? doc.passageCount)})</h4>
               <input
                   type="search"
                   class="field passage-search-field"
                   id="drawerPassageQuery"
                   placeholder="Найти статью или фразу внутри документа..."
                   aria-label="Поиск внутри документа"
               >
               <div class="passages-list" id="drawerPassagesList">
                   ${renderDrawerPassageItems(passages, selected ? selected.passageId : '')}
               </div>
           </div>`
        : '';

    const related = doc.relatedDocuments || [];
    const relatedHtml = related.length
        ? `<h3>Связанные документы</h3>
           <div class="related-list">
               ${related.map((rel) => `
                   <button type="button" data-related="${esc(rel.id)}">
                       ${rel.relation ? `<span class="relation-tag">${esc(rel.relation)}</span>` : ''}
                       <span>${esc(formatDocTitle(rel))} →</span>
                   </button>
               `).join('')}
           </div>`
        : '';

    $('drawerBody').innerHTML = `
        ${state.drawer.trail.length > 1 ? '<button type="button" class="source-button" id="drawerBack">← Назад</button>' : ''}
        <h3>${esc(doc.title)}</h3>
        ${statusBadge(doc)}
        ${repealHtml}
        <div class="source-info">
            ${rows.map(([k, v]) => `<div><span>${esc(k)}</span><strong>${esc(v)}</strong></div>`).join('')}
        </div>
        ${selected ? `
            <div class="fragment-block">
                <h4>Выбранный фрагмент</h4>
                ${selected.section ? `<div class="fragment-section-tag">${esc(selected.section)}${selected.updated ? ` · ${esc(formatDate(selected.updated))}` : ''}</div>` : ''}
                <p id="drawerFragmentText">${esc(selected.text)}</p>
            </div>
        ` : ''}
        ${extButton}
        ${passagesBrowser}
        ${relatedHtml}
    `;

    const passageInput = $('drawerPassageQuery');
    if (passageInput) {
        passageInput.oninput = () => {
            clearTimeout(state.drawer.passageTimer);
            const q = passageInput.value.trim();
            state.drawer.passageTimer = setTimeout(async () => {
                if (!state.drawer.currentDoc) return;
                try {
                    const updated = await apiRequest(
                        `/api/documents/${encodeURIComponent(state.drawer.currentDoc.id)}?q=${encodeURIComponent(q)}&limit=30&compact=1`
                    );
                    state.drawer.currentDoc.passages = updated.passages || [];
                    const list = $('drawerPassagesList');
                    if (list) {
                        list.innerHTML = updated.passages && updated.passages.length
                            ? renderDrawerPassageItems(updated.passages, state.drawer.currentDoc.selectedPassage?.passageId || '')
                            : '<p class="demo-note">В документе нет совпадений.</p>';
                    }
                } catch {
                    // Ignore transient search errors inside drawer
                }
            }, 220);
        };
    }
}

function renderDrawerPassageItems(passages, activePassageId) {
    return passages.map((p) => `
        <button
            type="button"
            class="passage-item ${p.passageId === activePassageId ? 'active' : ''}"
            data-select-passage="${esc(p.passageId)}"
        >
            ${esc(p.section || p.passageId)}
        </button>
    `).join('');
}

function docCacheKey(docId, passageId = '') {
    return `${docId}::${passageId || ''}`;
}

function fetchDocumentCompact(docId, passageId = '') {
    const key = docCacheKey(docId, passageId);
    if (state.docCache.has(key)) {
        return Promise.resolve(state.docCache.get(key));
    }
    if (state.docInFlight.has(key)) {
        return state.docInFlight.get(key);
    }
    const params = new URLSearchParams({ compact: '1' });
    if (passageId) params.set('passage_id', passageId);
    const promise = apiRequest(`/api/documents/${encodeURIComponent(docId)}?${params.toString()}`)
        .then((doc) => {
            if (state.docCache.size > 80) {
                const oldest = state.docCache.keys().next().value;
                state.docCache.delete(oldest);
            }
            state.docCache.set(key, doc);
            if (doc.selectedPassage?.passageId) {
                state.passageCache.set(`${doc.id}::${doc.selectedPassage.passageId}`, doc.selectedPassage);
            }
            return doc;
        })
        .finally(() => {
            state.docInFlight.delete(key);
        });
    state.docInFlight.set(key, promise);
    return promise;
}

function prefetchDocument(docId, passageId = '') {
    if (!docId) return;
    const key = docCacheKey(docId, passageId);
    if (state.docCache.has(key) || state.docInFlight.has(key)) return;
    fetchDocumentCompact(docId, passageId).catch(() => { /* best-effort prefetch */ });
}

async function openDrawer(docId, { passageId = '', back = false } = {}) {
    if (!docId) return;
    if (!$('drawer').classList.contains('open')) {
        state.drawer.returnFocus = document.activeElement;
    }
    if (!back) {
        state.drawer.trail.push({ id: docId, passageId });
    }

    $('drawer').inert = false;
    $('drawer').classList.add('open');
    $('drawerOverlay').classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    document.querySelector('main').inert = true;
    document.querySelector('header').inert = true;
    $('drawer').scrollTop = 0;

    const reqToken = Symbol('drawer');
    state.drawer.controller = reqToken;

    const cached = state.docCache.get(docCacheKey(docId, passageId));
    if (cached) {
        renderDrawerContent(cached);
        $('closeDrawer').focus();
        return;
    }

    $('drawerBody').innerHTML = '<div class="drawer-loading">Загрузка информации о документе...</div>';
    $('closeDrawer').focus();

    try {
        const doc = await fetchDocumentCompact(docId, passageId);
        if (state.drawer.controller !== reqToken) return;
        renderDrawerContent(doc);
    } catch (err) {
        if (state.drawer.controller !== reqToken) return;
        $('drawerBody').innerHTML = `
            ${state.drawer.trail.length > 1 ? '<button type="button" class="source-button" id="drawerBack">← Назад</button>' : ''}
            <div class="drawer-loading">${esc(friendlyError(err, 'Не удалось загрузить документ.'))}</div>
        `;
    }
}

function closeDrawer(restoreFocus = true) {
    const opened = $('drawer').classList.contains('open');
    state.drawer.controller = null;
    $('drawer').classList.remove('open');
    $('drawer').inert = true;
    $('drawerOverlay').classList.add('hidden');
    document.body.style.overflow = '';
    document.querySelector('main').inert = false;
    document.querySelector('header').inert = false;
    state.drawer.trail = [];
    state.drawer.currentDoc = null;
    if (opened && restoreFocus) state.drawer.returnFocus?.focus();
}

$('closeDrawer').onclick = () => closeDrawer();
$('drawerOverlay').onclick = () => closeDrawer();

/* ==============================
   REAL LOCAL OCR & DOCUMENT MATCHING
============================== */

function clearSelectedFile() {
    if (state.upload.previewUrl) {
        URL.revokeObjectURL(state.upload.previewUrl);
        state.upload.previewUrl = null;
    }
    state.upload.file = null;
}

function renderDemoFiles() {
    const host = $('demoFilesSection');
    if (!host) return;
    const files = state.upload.demoFiles;
    if (!Array.isArray(files) || !files.length) {
        host.innerHTML = '';
        return;
    }
    host.innerHTML = `
        <div class="examples">
            <p>Или проверьте распознавание на готовом образце документа:</p>
            <div class="example-list">
                ${files.map((item) => `
                    <button
                        type="button"
                        data-demo-file="${esc(item.url)}"
                        data-demo-name="${esc(item.filename)}"
                    >
                        ${esc(item.label)} (${esc(item.ext)})
                    </button>
                `).join('')}
            </div>
        </div>
    `;
}

async function ensureDemoFiles() {
    if (Array.isArray(state.upload.demoFiles)) {
        renderDemoFiles();
        return;
    }
    try {
        const data = await apiRequest('/api/demo-files');
        state.upload.demoFiles = data.items || [];
        renderDemoFiles();
    } catch {
        // Optional helper section
    }
}

function renderUpload() {
    state.upload.controller?.abort();
    $('uploadContent').innerHTML = `
        <div class="drop-zone" id="dropZone">
            <img class="loading-illustration" src="assets/document-stack.png" alt="">
            <h2>Перетащите файл сюда</h2>
            <p>или выберите с устройства · PNG, JPG, JPEG, WEBP, TIFF или PDF (до 20 МБ)</p>
            <button type="button" class="secondary" data-pick>Выбрать файл</button>
        </div>
        <div id="selectedFile"></div>
        <p id="fileError" role="alert"></p>
        <div id="demoFilesSection"></div>
    `;

    const zone = $('dropZone');
    zone.ondragover = (e) => {
        e.preventDefault();
        zone.classList.add('drag-over');
    };
    zone.ondragleave = () => zone.classList.remove('drag-over');
    zone.ondrop = (e) => {
        e.preventDefault();
        zone.classList.remove('drag-over');
        selectFile(e.dataTransfer.files[0]);
    };

    if (state.upload.file) renderSelectedFile();
    ensureDemoFiles();
}

function renderSelectedFile() {
    const file = state.upload.file;
    if (!file) {
        $('selectedFile').innerHTML = '';
        return;
    }
    const isPdf = /\.pdf$/i.test(file.name) || file.type === 'application/pdf';
    const previewHtml = !isPdf && state.upload.previewUrl
        ? `<img class="file-preview" src="${esc(state.upload.previewUrl)}" alt="Предпросмотр файла">`
        : `<div class="file-badge">${isPdf ? 'PDF' : 'IMG'}</div>`;

    $('selectedFile').innerHTML = `
        <div class="file-card">
            <div class="file-card-header">
                ${previewHtml}
                <div class="file-meta">
                    <p>${esc(file.name)}</p>
                    <small>${esc(formatFileSize(file.size))} · готово к локальному распознаванию</small>
                </div>
            </div>
            <div class="file-actions">
                <button type="button" class="search-button" id="analyzeFile">Анализировать</button>
                <button type="button" class="secondary" id="removeFile">Удалить</button>
            </div>
        </div>
    `;
}

function selectFile(file) {
    if (!file) return;
    if (!/\.(png|jpe?g|webp|tiff?|heic|pdf)$/i.test(file.name)) {
        $('fileError').textContent = 'Выберите файл в формате PNG, JPG, JPEG, WEBP, TIFF или PDF.';
        return;
    }
    if (file.size > 20 * 1024 * 1024) {
        $('fileError').textContent = 'Файл слишком большой. Максимальный размер — 20 МБ.';
        return;
    }
    clearSelectedFile();
    state.upload.file = file;
    if (/^image\/(png|jpeg|webp)$/i.test(file.type) || /\.(png|jpe?g|webp)$/i.test(file.name)) {
        state.upload.previewUrl = URL.createObjectURL(file);
    }
    $('fileError').textContent = '';
    renderSelectedFile();
}

$('fileInput').onchange = (e) => {
    selectFile(e.target.files[0]);
    e.target.value = '';
};

$('uploadButton').onclick = () => navigate('upload');

async function analyzeFile() {
    const file = state.upload.file;
    if (!file) return;

    window.scrollTo({ top: 0, behavior: 'instant' });
    state.upload.controller?.abort();
    const controller = new AbortController();
    state.upload.controller = controller;

    $('uploadContent').innerHTML = `
        <div class="state-card" role="status" aria-live="polite">
            <img class="loading-illustration" src="assets/loading-search.png" alt="">
            <h2 id="ocrStage">Распознаём документ...</h2>
            <p id="ocrStageSub">Извлекаем текст из файла «${esc(file.name)}»</p>
            <div class="loading-dots"><span></span><span></span><span></span></div>
        </div>
    `;

    try {
        // Stage 1: Real text extraction (PDF text layer + Apple Vision OCR)
        const formData = new FormData();
        formData.append('file', file, file.name);
        const extracted = await apiRequest('/api/ocr/extract', {
            method: 'POST',
            body: formData,
            signal: controller.signal,
        });
        if (controller.signal.aborted) return;

        // Stage 2: Match extracted text against corpus documents + optional summary
        const stageTitle = $('ocrStage');
        const stageSub = $('ocrStageSub');
        if (stageTitle) stageTitle.textContent = 'Ищем похожие документы...';
        if (stageSub) {
            stageSub.textContent = `Распознано ${formatNumber(extracted.charCount)} симв. · сопоставляем с базой документов`;
        }

        const matched = await apiRequest('/api/ocr/match', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                text: extracted.extractedText,
                requisites: extracted.requisites,
                includeSummary: true,
            }),
            signal: controller.signal,
        });
        if (controller.signal.aborted) return;

        renderOcrResults(extracted, matched);
    } catch (err) {
        if (err.name === 'AbortError') return;
        $('uploadContent').innerHTML = `
            <div class="state-card">
                <img class="empty-illustration" src="assets/empty-search.png" alt="">
                <h2>Не удалось распознать документ</h2>
                <p>${esc(friendlyError(err, 'Попробуйте загрузить изображение более высокого качества или PDF.'))}</p>
                <button type="button" class="secondary" id="retryUpload">Загрузить другой файл</button>
            </div>
        `;
    }
}

function renderOcrResults(extracted, matched) {
    state.upload.lastExtractedText = extracted.extractedText || '';
    state.upload.lastSuggestedQuery = matched.suggestedQuery || extracted.suggestedQuery || '';
    state.upload.expandedText = false;

    const confPct = Math.round((extracted.confidence || 0) * 100);
    const pagesLabel = extracted.totalPages > 1
        ? `Страниц: ${extracted.processedPages} из ${extracted.totalPages}`
        : '1 страница';
    const acts = (matched.requisites?.acts || extracted.requisites?.acts || []);

    const chipsHtml = [
        `<span class="ocr-chip">${esc(pagesLabel)}</span>`,
        confPct ? `<span class="ocr-chip">Точность: ${confPct}%</span>` : '',
        `<span class="ocr-chip">${formatNumber(extracted.charCount)} симв.</span>`,
        ...acts.slice(0, 5).map((act) =>
            `<button type="button" class="ocr-chip act-chip" data-catalog-jump="${esc(act)}" title="Найти в каталоге">№ ${esc(act)}</button>`
        ),
    ].filter(Boolean).join('');

    const aiSummaryHtml = matched.aiSummary?.text
        ? `<article class="answer-card">
               <div class="answer-content">
                   <div class="answer-header">
                       <h2>Краткий анализ загруженного документа</h2>
                   </div>
                   <p>${esc(matched.aiSummary.text)}</p>
               </div>
               <img class="answer-decoration" src="assets/document-stack.png" alt="" loading="lazy" decoding="async">
           </article>`
        : '';

    const bestMatchHtml = matched.bestMatch
        ? `<h3 class="ocr-section-title">Наиболее похожий документ</h3>${renderCards([matched.bestMatch])}`
        : `<div class="state-card">
               <h2>Точных совпадений в базе не найдено</h2>
               <p>Текст успешно распознан — вы можете скопировать его или уточнить запрос в поиске.</p>
           </div>`;

    const excerpt = matched.highlightedExcerpt || trimSnippet(extracted.extractedText, 500);
    const hasMoreText = (extracted.extractedText || '').length > excerpt.length + 40;

    const similarHtml = matched.similarDocuments?.length
        ? `<h3 class="ocr-section-title">Другие похожие документы</h3>${renderCards(matched.similarDocuments)}`
        : '';

    const relatedHtml = matched.relatedDocuments?.length
        ? `<h3 class="ocr-section-title">Связанные документы</h3>${renderCards(matched.relatedDocuments, { showSection: false })}`
        : '';

    $('uploadContent').innerHTML = `
        <h2 class="screen-title">Результат анализа</h2>
        <p class="subtitle">Файл: ${esc(extracted.filename)}</p>
        <div class="ocr-meta">${chipsHtml}</div>
        ${aiSummaryHtml}
        ${bestMatchHtml}
        <div class="fragment-block">
            <h4>Распознанный фрагмент</h4>
            <pre class="ocr-text-box" id="ocrTextBox">${esc(excerpt)}</pre>
            <div class="ocr-actions">
                ${hasMoreText ? '<button type="button" class="secondary" id="toggleOcrText">Показать весь распознанный текст</button>' : ''}
                <button type="button" class="secondary" id="copyOcrText">Копировать текст</button>
                ${state.upload.lastSuggestedQuery ? '<button type="button" class="search-button" id="searchFromOcr">Найти в поиске →</button>' : ''}
            </div>
        </div>
        ${similarHtml}
        ${relatedHtml}
        <div class="ocr-footer-actions">
            <button type="button" class="secondary" id="retryUpload">Загрузить другой файл</button>
        </div>
    `;
}

/* ==============================
   GLOBAL EVENT DELEGATION
============================== */

document.addEventListener('click', async (e) => {
    const btn = e.target.closest('button');
    if (!e.target.closest('.account')) closeMenu();
    if (!btn) return;

    if (btn.hasAttribute('data-nav')) {
        navigate(btn.dataset.nav);
        return;
    }
    if (btn.hasAttribute('data-query')) {
        $('searchInput').value = btn.dataset.query;
        updateInput();
        runSearch(btn.dataset.query);
        return;
    }
    if (btn.hasAttribute('data-status')) {
        state.catalog.status = btn.dataset.status;
        state.catalog.page = 1;
        loadCatalog();
        return;
    }
    if (btn.hasAttribute('data-catalog-page')) {
        const nextPage = Number(btn.dataset.catalogPage);
        if (nextPage >= 1) {
            state.catalog.page = nextPage;
            window.scrollTo({ top: 0, behavior: 'smooth' });
            loadCatalog();
        }
        return;
    }
    if (btn.hasAttribute('data-catalog-jump')) {
        const q = btn.dataset.catalogJump;
        state.catalog.q = q;
        state.catalog.status = '';
        state.catalog.type = '';
        state.catalog.page = 1;
        $('catalogQuery').value = q;
        $('typeFilter').value = '';
        navigate('catalog');
        return;
    }
    if (btn.hasAttribute('data-doc')) {
        state.drawer.trail = [];
        openDrawer(btn.dataset.doc, { passageId: btn.dataset.passage || '' });
        return;
    }
    if (btn.hasAttribute('data-related')) {
        openDrawer(btn.dataset.related);
        return;
    }
    if (btn.hasAttribute('data-select-passage')) {
        const pid = btn.dataset.selectPassage;
        const doc = state.drawer.currentDoc;
        if (!doc) return;
        const found = (doc.passages || []).find((p) => p.passageId === pid);
        if (!found) return;

        $('drawerBody').querySelectorAll('.passage-item').forEach((el) => {
            el.classList.toggle('active', el.dataset.selectPassage === pid);
        });
        const secTag = $('drawerBody').querySelector('.fragment-section-tag');
        if (secTag) {
            secTag.textContent = `${found.section}${found.updated ? ` · ${formatDate(found.updated)}` : ''}`;
        }
        const extBtn = $('drawerBody').querySelector('.external-button');
        if (extBtn && safeUrl(found.url)) extBtn.href = safeUrl(found.url);

        const fragText = $('drawerFragmentText');
        const cacheKey = `${doc.id}::${pid}`;
        const cachedPassage = found.text ? found : state.passageCache.get(cacheKey);
        if (cachedPassage?.text) {
            doc.selectedPassage = cachedPassage;
            if (fragText) fragText.textContent = cachedPassage.text;
            return;
        }
        if (fragText) fragText.textContent = 'Загрузка фрагмента...';
        try {
            const resp = await apiRequest(
                `/api/documents/${encodeURIComponent(doc.id)}?passage_id=${encodeURIComponent(pid)}&only_passage=1`
            );
            const loaded = resp.selectedPassage;
            if (loaded && state.drawer.currentDoc?.id === doc.id) {
                found.text = loaded.text;
                state.passageCache.set(cacheKey, loaded);
                doc.selectedPassage = loaded;
                if (fragText) fragText.textContent = loaded.text;
            }
        } catch (err) {
            if (fragText) fragText.textContent = friendlyError(err, 'Не удалось загрузить фрагмент.');
        }
        return;
    }
    if (btn.id === 'drawerBack') {
        state.drawer.trail.pop();
        const prev = state.drawer.trail.at(-1);
        if (prev) openDrawer(prev.id, { passageId: prev.passageId, back: true });
        return;
    }
    if (btn.hasAttribute('data-auth')) {
        openAuth();
        return;
    }
    if (btn.hasAttribute('data-close-auth')) {
        $('authDialog').close();
        return;
    }
    if (btn.hasAttribute('data-history-id')) {
        openHistoryEntry(btn.dataset.historyId);
        return;
    }
    if (btn.hasAttribute('data-delete-history')) {
        try {
            await apiRequest(`/api/history/${encodeURIComponent(btn.dataset.deleteHistory)}`, { method: 'DELETE' });
            loadHistory();
        } catch {
            // Keep screen stable
        }
        return;
    }
    if (btn.id === 'clearHistoryButton') {
        try {
            await apiRequest('/api/history', { method: 'DELETE' });
            loadHistory();
        } catch {
            // Keep screen stable
        }
        return;
    }
    if (btn.hasAttribute('data-pick')) {
        $('fileInput').click();
        return;
    }
    if (btn.hasAttribute('data-demo-file')) {
        const fileUrl = btn.dataset.demoFile;
        const filename = btn.dataset.demoName || 'sample.jpg';
        btn.disabled = true;
        try {
            // Prefer static CDN copy next to index.html (instant on Vercel), fallback to API server
            let resp = await fetch(`demo-files/${encodeURIComponent(filename)}`, { credentials: 'same-origin' }).catch(() => null);
            if (!resp || !resp.ok) {
                resp = await fetch(apiUrl(fileUrl), {
                    credentials: state.apiBase ? 'omit' : 'same-origin',
                    headers: apiHeaders(),
                });
            }
            if (!resp.ok) throw new Error('Не удалось загрузить образец документа.');
            const blob = await resp.blob();
            const file = new File([blob], filename, { type: blob.type || 'application/octet-stream' });
            selectFile(file);
            $('selectedFile')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        } catch (err) {
            const errEl = $('fileError');
            if (errEl) errEl.textContent = friendlyError(err, 'Не удалось загрузить образец документа.');
        } finally {
            btn.disabled = false;
        }
        return;
    }
    if (btn.id === 'analyzeFile') {
        analyzeFile();
        return;
    }
    if (btn.id === 'removeFile') {
        clearSelectedFile();
        renderUpload();
        return;
    }
    if (btn.id === 'retryUpload') {
        clearSelectedFile();
        renderUpload();
        return;
    }
    if (btn.id === 'toggleOcrText') {
        state.upload.expandedText = !state.upload.expandedText;
        const box = $('ocrTextBox');
        if (box) {
            box.textContent = state.upload.expandedText
                ? state.upload.lastExtractedText
                : trimSnippet(state.upload.lastExtractedText, 500);
        }
        btn.textContent = state.upload.expandedText
            ? 'Свернуть текст'
            : 'Показать весь распознанный текст';
        return;
    }
    if (btn.id === 'copyOcrText') {
        try {
            await navigator.clipboard.writeText(state.upload.lastExtractedText);
            const orig = btn.textContent;
            btn.textContent = 'Скопировано ✓';
            setTimeout(() => { btn.textContent = orig; }, 1600);
        } catch {
            // Clipboard may be unavailable in non-secure contexts
        }
        return;
    }
    if (btn.id === 'searchFromOcr') {
        const q = state.upload.lastSuggestedQuery;
        if (q) {
            navigate('search');
            runSearch(q);
        }
        return;
    }
    if (btn.hasAttribute('data-open-api')) {
        $('apiUrlInput').value = state.apiBase;
        $('apiError').textContent = '';
        $('apiDialog').showModal();
        $('apiUrlInput').focus();
        return;
    }
    if (btn.hasAttribute('data-close-api')) {
        $('apiDialog').close();
        return;
    }
    if (btn.id === 'resetFilters') {
        state.catalog.q = '';
        state.catalog.status = '';
        state.catalog.type = '';
        state.catalog.page = 1;
        $('catalogQuery').value = '';
        $('typeFilter').value = '';
        loadCatalog();
    }
});

document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        closeDrawer();
        closeMenu();
    }
    if (e.key === 'Tab' && $('drawer').classList.contains('open')) {
        const focusable = [...$('drawer').querySelectorAll('button:not([disabled]), a[href], input:not([disabled])')];
        if (!focusable.length) return;
        const first = focusable[0];
        const last = focusable.at(-1);
        if (e.shiftKey && document.activeElement === first) {
            e.preventDefault();
            last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault();
            first.focus();
        }
    }
});

/* ==============================
   SERVER CONNECTION DIALOG (VERCEL <-> MAC)
============================== */

async function checkBackendAndRefresh() {
    const banner = $('serverOfflineBar');
    const serverBtn = $('serverConfigBtn');
    try {
        const [health, me] = await Promise.all([
            apiRequest('/api/health'),
            apiRequest('/api/auth/me').catch(() => ({ authenticated: false, user: null })),
        ]);
        banner.classList.add('hidden');
        state.user = me.authenticated ? me.user : null;
        updateAccount();
        if (health && health.documents) {
            $('catalogSubtitle').textContent =
                `${formatNumber(health.documents)} законов, актов и разъяснений финансовой сферы`;
            $('corpusFooter').textContent =
                `База Банка России и ЭБПИ: ${formatNumber(health.documents)} документов · ${formatNumber(health.passages)} фрагментов`;
        }
        if (serverBtn) {
            serverBtn.textContent = state.apiBase ? `Сервер: ${new URL(state.apiBase).host}` : 'Подключение к серверу';
        }
        return true;
    } catch {
        updateAccount();
        banner.classList.remove('hidden');
        $('serverOfflineText').textContent = state.apiBase
            ? 'Сервер временно недоступен. Проверьте подключение или обновите адрес сервера.'
            : 'Нет подключения к серверу. Проверьте, что сервер запущен, или укажите его адрес.';
        return false;
    }
}

$('apiForm').onsubmit = async (e) => {
    e.preventDefault();
    const raw = $('apiUrlInput').value.trim();
    const errorEl = $('apiError');
    const submitBtn = $('apiSubmit');
    errorEl.textContent = '';

    const normalized = raw ? normalizeApiBase(raw) : '';
    if (raw && !normalized) {
        errorEl.textContent = 'Введите корректный URL, начинающийся с https:// или http://';
        return;
    }

    const prevBase = state.apiBase;
    state.apiBase = normalized;
    submitBtn.disabled = true;
    try {
        await apiRequest('/api/health');
        storageWrite(STORAGE_API_KEY, normalized);
        if (prevBase !== normalized) {
            setSessionToken('');
            state.upload.demoFiles = null;
            state.catalog.typesLoaded = false;
            state.docCache.clear();
            state.docInFlight.clear();
            state.passageCache.clear();
        }
        $('apiDialog').close();
        await checkBackendAndRefresh();
        if (state.screen === 'catalog') loadCatalog();
        if (state.screen === 'upload') renderUpload();
    } catch (err) {
        state.apiBase = prevBase;
        errorEl.textContent = friendlyError(err, 'Не удалось подключиться к указанному серверу.');
    } finally {
        submitBtn.disabled = false;
    }
};

$('apiResetBtn').onclick = async () => {
    $('apiUrlInput').value = '';
    state.apiBase = '';
    storageWrite(STORAGE_API_KEY, '');
    setSessionToken('');
    state.upload.demoFiles = null;
    state.catalog.typesLoaded = false;
    state.docCache.clear();
    state.docInFlight.clear();
    state.passageCache.clear();
    $('apiDialog').close();
    await checkBackendAndRefresh();
};

// Hover / focus prefetch for source cards, citation chips, and related documents
const triggerDocPrefetch = (target) => {
    const btn = target?.closest?.('button[data-doc], button[data-related]');
    if (!btn) return;
    if (btn.hasAttribute('data-doc')) {
        prefetchDocument(btn.dataset.doc, btn.dataset.passage || '');
    } else if (btn.hasAttribute('data-related')) {
        prefetchDocument(btn.dataset.related, '');
    }
};
document.addEventListener('pointerenter', (e) => triggerDocPrefetch(e.target), true);
document.addEventListener('focusin', (e) => triggerDocPrefetch(e.target), true);

/* ==============================
   BOOTSTRAP
============================== */

async function init() {
    const savedDraft = sessionRead(SESSION_DRAFT_KEY);
    if (savedDraft) {
        $('searchInput').value = savedDraft;
        updateInput();
    }
    navigate('search');
    await checkBackendAndRefresh();
}

init();
