import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..');
const ZEZO_DB_PATH = path.join(REPO_ROOT, 'zezo-db.js');
const ZEZO_DB_SOURCE = fs.readFileSync(ZEZO_DB_PATH, 'utf8');

const EXPECTED_SUPABASE_URL = 'https://xgsyktjoerrymqoutqcb.supabase.co';
const EXPECTED_SUPABASE_KEY = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Inhnc3lrdGpvZXJyeW1xb3V0cWNiIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODM0NzI2OTUsImV4cCI6MjA5OTA0ODY5NX0.fVdQnU8lQnacNzDTNXtAODbV3Jbgq5ACg5KIw0HFYLM';

/** Minimal DOM element mock supporting attributes, children, classes, and events. */
function createMockElement(tagName, ownerDocument) {
    const attrs = new Map();
    const listeners = new Map();
    const element = {
        tagName: tagName.toUpperCase(),
        ownerDocument,
        parentElement: null,
        parentNode: null,
        children: [],
        childNodes: [],
        style: {},
        className: '',
        textContent: '',
        _innerHTML: '',
        dataset: {},
        classList: {
            _set: new Set(),
            add(...cls) { cls.forEach(c => this._set.add(c)); element.className = [...this._set].join(' '); },
            remove(...cls) { cls.forEach(c => this._set.delete(c)); element.className = [...this._set].join(' '); },
            toggle(c, force) {
                if (force === true) this._set.add(c);
                else if (force === false) this._set.delete(c);
                else if (this._set.has(c)) this._set.delete(c);
                else this._set.add(c);
                element.className = [...this._set].join(' ');
            },
            contains(c) { return this._set.has(c); },
        },
        get firstChild() { return this.childNodes[0] || null; },
        get innerHTML() { return this._innerHTML; },
        set innerHTML(val) {
            this._innerHTML = String(val);
            this.childNodes = [];
            this.children = [];
        },
        get href() { return attrs.get('href') || ''; },
        set href(val) { attrs.set('href', String(val)); },
        setAttribute(name, value) {
            const key = name.toLowerCase();
            attrs.set(key, String(value));
            if (key === 'id') ownerDocument._byId.set(String(value), this);
            if (key === 'class') {
                this.className = String(value);
                this.classList._set = new Set(String(value).split(/\s+/).filter(Boolean));
            }
            if (key.startsWith('data-')) {
                const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
                this.dataset[camel] = String(value);
            }
        },
        getAttribute(name) {
            const key = name.toLowerCase();
            return attrs.has(key) ? attrs.get(key) : null;
        },
        hasAttribute(name) {
            return attrs.has(name.toLowerCase());
        },
        appendChild(child) {
            child.parentElement = this;
            child.parentNode = this;
            this.childNodes.push(child);
            this.children.push(child);
            const id = child.getAttribute && child.getAttribute('id');
            if (id) ownerDocument._byId.set(id, child);
            return child;
        },
        insertBefore(newNode, refNode) {
            newNode.parentElement = this;
            newNode.parentNode = this;
            const idx = refNode ? this.childNodes.indexOf(refNode) : -1;
            if (idx === -1) {
                this.childNodes.push(newNode);
                this.children.push(newNode);
            } else {
                this.childNodes.splice(idx, 0, newNode);
                this.children.splice(idx, 0, newNode);
            }
            const id = newNode.getAttribute && newNode.getAttribute('id');
            if (id) ownerDocument._byId.set(id, newNode);
            return newNode;
        },
        querySelector(selector) {
            if (selector.startsWith('#')) {
                return ownerDocument.getElementById(selector.slice(1));
            }
            if (selector.startsWith('[')) {
                const attrName = selector.slice(1, -1).split('=')[0];
                for (const child of this.childNodes) {
                    if (child.hasAttribute && child.hasAttribute(attrName)) return child;
                    if (child.querySelector) {
                        const found = child.querySelector(selector);
                        if (found) return found;
                    }
                }
                if (this._innerHTML) {
                    const attrMatch = new RegExp(`${attrName}(?:="([^"]*)")?`).exec(this._innerHTML);
                    if (attrMatch) {
                        return createMockElement('button', ownerDocument);
                    }
                }
            }
            return null;
        },
        closest(selector) {
            let cur = this;
            while (cur) {
                if (selector === 'a[href]' && cur.tagName === 'A' && cur.hasAttribute('href')) return cur;
                if (selector === '[data-attachment-url]' && cur.hasAttribute && cur.hasAttribute('data-attachment-url')) return cur;
                if (selector.includes('a[href]') && cur.tagName === 'A' && cur.hasAttribute('href')) return cur;
                if (selector.includes('[data-attachment-url]') && cur.hasAttribute && cur.hasAttribute('data-attachment-url')) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        addEventListener(type, fn, capture = false) {
            const key = `${type}:${capture ? 'cap' : 'bub'}`;
            if (!listeners.has(key)) listeners.set(key, []);
            listeners.get(key).push(fn);
        },
        dispatchEvent(evt) {
            const keyCap = `${evt.type}:cap`;
            const keyBub = `${evt.type}:bub`;
            for (const fn of (listeners.get(keyCap) || [])) fn(evt);
            for (const fn of (listeners.get(keyBub) || [])) fn(evt);
            return !evt.defaultPrevented;
        },
    };
    return element;
}

/** Creates an isolated browser-like VM harness and executes zezo-db.js inside it. */
function loadZezoEnv({
    hostname = 'localhost',
    port = '3000',
    protocol = 'http:',
    origin,
    readyState = 'complete',
    onLine = true,
    includeSupabase = true,
    includeSwal = true,
    fetchImpl,
    localStorageData = {},
    queryResponses = {},
} = {}) {
    const resolvedOrigin = origin ?? `${protocol}//${hostname}${port ? `:${port}` : ''}`;
    const windowListeners = new Map();
    const documentListeners = new Map();
    const createClientCalls = [];
    const swalCalls = [];
    const alertCalls = [];
    const fetchCalls = [];
    const localStorageReads = [];
    const localStorageWrites = [];
    const queryCalls = [];

    const storageMap = new Map(Object.entries(localStorageData));
    const localStorage = {
        getItem(k) {
            localStorageReads.push(k);
            return storageMap.has(k) ? storageMap.get(k) : null;
        },
        setItem(k, v) {
            localStorageWrites.push([k, v]);
            storageMap.set(k, String(v));
        },
        removeItem(k) {
            localStorageWrites.push([k, null]);
            storageMap.delete(k);
        },
    };

    const document = {
        readyState,
        _byId: new Map(),
        createElement(tag) { return createMockElement(tag, document); },
        getElementById(id) { return document._byId.get(id) || null; },
        addEventListener(type, fn, capture = false) {
            const key = `${type}:${capture ? 'cap' : 'bub'}`;
            if (!documentListeners.has(key)) documentListeners.set(key, []);
            documentListeners.get(key).push(fn);
        },
        dispatchEvent(evt) {
            const cap = documentListeners.get(`${evt.type}:cap`) || [];
            const bub = documentListeners.get(`${evt.type}:bub`) || [];
            for (const fn of cap) fn(evt);
            for (const fn of bub) fn(evt);
            return !evt.defaultPrevented;
        },
    };
    document.head = createMockElement('head', document);
    document.body = createMockElement('body', document);
    document.documentElement = createMockElement('html', document);

    const makeMockClient = (url, key) => ({
        _url: url,
        _key: key,
        from(table) {
            return {
                select(cols) {
                    return {
                        async range(from, to) {
                            queryCalls.push({ op: 'select', table, cols, from, to });
                            const handler = queryResponses[table];
                            if (typeof handler === 'function') return handler({ from, to });
                            return { data: [], error: null };
                        },
                    };
                },
                async upsert(records, opts) {
                    queryCalls.push({ op: 'upsert', table, records, opts });
                    return { data: records, error: null };
                },
                delete() {
                    return {
                        async eq(k, v) {
                            queryCalls.push({ op: 'delete', table, key: k, value: v });
                            return { error: null };
                        },
                    };
                },
            };
        },
    });

    const defaultFetch = async (url, init) => {
        fetchCalls.push({ url: String(url), init: init || {} });
        if (String(url).includes('/api/health')) {
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        mode: 'LOCAL_SQLITE',
                        db_ready: true,
                        pending_sync: 0,
                        failed_sync: 0,
                        last_pull_at: new Date().toISOString(),
                        online_reachable: true,
                        roles_count: 3,
                    };
                },
            };
        }
        return {
            ok: true,
            status: 200,
            async json() { return { ok: true }; },
        };
    };

    const windowObj = {
        location: { hostname, port, protocol, origin: resolvedOrigin, host: port ? `${hostname}:${port}` : hostname },
        navigator: { onLine },
        localStorage,
        document,
        URL,
        Date,
        setTimeout,
        clearTimeout,
        Promise,
        console,
        fetch: async (url, init) => {
            if (fetchImpl) {
                fetchCalls.push({ url: String(url), init: init || {} });
                return fetchImpl(url, init);
            }
            return defaultFetch(url, init);
        },
        alert(msg) { alertCalls.push(String(msg)); },
        addEventListener(type, fn) {
            if (!windowListeners.has(type)) windowListeners.set(type, []);
            windowListeners.get(type).push(fn);
        },
        dispatchEvent(evt) {
            for (const fn of (windowListeners.get(evt.type) || [])) fn(evt);
        },
    };

    if (includeSupabase) {
        windowObj.supabase = {
            createClient(url, key) {
                createClientCalls.push({ url, key });
                return makeMockClient(url, key);
            },
        };
    }

    if (includeSwal) {
        windowObj.Swal = {
            fire(opts) {
                swalCalls.push(opts);
                return Promise.resolve({ isConfirmed: true });
            },
        };
    }

    windowObj.window = windowObj;
    windowObj.globalThis = windowObj;

    const context = vm.createContext(windowObj);
    vm.runInContext(ZEZO_DB_SOURCE, context, { filename: 'zezo-db.js' });

    return {
        window: windowObj,
        document,
        ZezoDB: windowObj.ZezoDB,
        createClientCalls,
        swalCalls,
        alertCalls,
        fetchCalls,
        localStorageReads,
        localStorageWrites,
        queryCalls,
        context,
    };
}

function flushAsync(ms = 20) {
    return new Promise(resolve => setTimeout(resolve, ms));
}

test('static hygiene: zero indexedDB and zero legacy mode keys in zezo-db.js', () => {
    assert.doesNotMatch(ZEZO_DB_SOURCE, /indexedDB/i, 'must not contain indexedDB references');
    assert.doesNotMatch(ZEZO_DB_SOURCE, /zezo_operating_mode/, 'must not reference zezo_operating_mode');
    assert.doesNotMatch(ZEZO_DB_SOURCE, /ZEZO_APP_MODE/, 'must not reference ZEZO_APP_MODE');
    assert.doesNotMatch(ZEZO_DB_SOURCE, /\bAPP_MODE\b/, 'must not reference APP_MODE');
    assert.doesNotMatch(ZEZO_DB_SOURCE, /MR_ZEZO_OFFLINE_STORAGE_V3/, 'must not reference legacy DB name');
    // Must not collide with top-level const declarations in unmigrated HTML pages
    assert.doesNotMatch(ZEZO_DB_SOURCE, /^const\s+(SUPABASE_URL|SUPABASE_KEY|supabaseClient)\b/m,
        'must not declare top-level SUPABASE_URL/SUPABASE_KEY/supabaseClient');
});

test('mode detection is strictly host-based (ADR-0004) and never touches legacy localStorage keys', () => {
    const localHost = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        localStorageData: { zezo_operating_mode: 'online', ZEZO_APP_MODE: 'cloud', APP_MODE: 'online' },
    });
    assert.equal(localHost.ZezoDB.getMode(), 'LOCAL_SQLITE');
    assert.equal(localHost.ZezoDB.isLocal(), true);
    assert.equal(localHost.ZezoDB.isLocalMode(), true);
    assert.equal(localHost.ZezoDB.getTargetUrl(), 'http://localhost:3000');
    assert.equal(localHost.localStorageReads.length, 0);
    assert.equal(localHost.localStorageWrites.length, 0);

    const loopback = loadZezoEnv({ hostname: '127.0.0.1', port: '4567' });
    assert.equal(loopback.ZezoDB.getMode(), 'LOCAL_SQLITE');
    assert.equal(loopback.ZezoDB.isLocal(), true);
    assert.equal(loopback.ZezoDB.getTargetUrl(), 'http://127.0.0.1:4567');

    const cloud = loadZezoEnv({
        hostname: 'amrloulah-dev.github.io',
        port: '',
        protocol: 'https:',
        localStorageData: { zezo_operating_mode: 'offline', ZEZO_APP_MODE: 'offline', APP_MODE: 'offline' },
    });
    assert.equal(cloud.ZezoDB.getMode(), 'CLOUD_SUPABASE');
    assert.equal(cloud.ZezoDB.isLocal(), false);
    assert.equal(cloud.ZezoDB.isLocalMode(), false);
    assert.equal(cloud.ZezoDB.getTargetUrl(), EXPECTED_SUPABASE_URL);
    assert.equal(cloud.localStorageReads.length, 0);
    assert.equal(cloud.localStorageWrites.length, 0);
});

test('Supabase client targets origin in LOCAL_SQLITE and real URL in CLOUD_SUPABASE', () => {
    const local = loadZezoEnv({ hostname: 'localhost', port: '3000' });
    assert.equal(local.createClientCalls.length, 1);
    assert.deepEqual(local.createClientCalls[0], {
        url: 'http://localhost:3000',
        key: EXPECTED_SUPABASE_KEY,
    });
    assert.equal(local.ZezoDB.getClient(), local.window.zezoSupabaseClient);
    assert.ok(local.ZezoDB.getClient());

    const cloud = loadZezoEnv({ hostname: 'school.github.io', port: '', protocol: 'https:' });
    assert.equal(cloud.createClientCalls.length, 1);
    assert.deepEqual(cloud.createClientCalls[0], {
        url: EXPECTED_SUPABASE_URL,
        key: EXPECTED_SUPABASE_KEY,
    });
    assert.equal(cloud.ZezoDB.getClient(), cloud.window.zezoSupabaseClient);
});

test('does not throw when window.supabase is absent (e.g., control-index.html) and initializes lazily later', () => {
    const env = loadZezoEnv({ hostname: 'localhost', port: '3000', includeSupabase: false });
    assert.equal(env.ZezoDB.getClient(), null);
    assert.equal(env.window.zezoSupabaseClient, null);

    env.window.supabase = {
        createClient(url, key) {
            env.createClientCalls.push({ url, key });
            return { _url: url, _key: key };
        },
    };
    const lazyClient = env.ZezoDB.getClient();
    assert.ok(lazyClient);
    assert.equal(env.window.zezoSupabaseClient, lazyClient);
    assert.equal(env.createClientCalls[0].url, 'http://localhost:3000');
});

test('auto-init waits for DOMContentLoaded when document.readyState is loading', async () => {
    const env = loadZezoEnv({ hostname: 'localhost', port: '3000', readyState: 'loading' });
    assert.equal(env.document.getElementById('zezo-status-banner'), null);

    env.document.readyState = 'interactive';
    env.document.dispatchEvent({ type: 'DOMContentLoaded' });
    await flushAsync();

    assert.ok(env.document.getElementById('zezo-status-banner'));
});

test('control/backup/sync API helpers call exact local endpoints and handle payloads', async () => {
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async (url, init) => {
            const u = String(url);
            if (u.endsWith('/api/health')) {
                return { ok: true, status: 200, json: async () => ({ pending_sync: 4, failed_sync: 1, last_pull_at: null, online_reachable: true, roles_count: 2 }) };
            }
            if (u.endsWith('/api/backup/pull')) {
                return { ok: true, status: 200, json: async () => ({ ok: true, tables: 11, body: JSON.parse(init.body) }) };
            }
            if (u.endsWith('/api/sync/status')) {
                return { ok: true, status: 200, json: async () => ({ pending: 4, failed: 1, by_table: {} }) };
            }
            if (u.endsWith('/api/sync/push')) {
                return { ok: true, status: 207, json: async () => ({ synced: 3, failed: 1, body: JSON.parse(init.body) }) };
            }
            if (u.endsWith('/api/backup/export-json')) {
                return { ok: true, status: 200, json: async () => ({ version: 2, tables: {} }) };
            }
            if (u.endsWith('/api/backup/import-json')) {
                return { ok: true, status: 200, json: async () => ({ imported: true, received: JSON.parse(init.body) }) };
            }
            if (u.endsWith('/api/backup/list')) {
                return { ok: true, status: 200, json: async () => ({ backups: [{ filename: 'pre_pull_1.db' }] }) };
            }
            if (u.endsWith('/api/backup/restore')) {
                return { ok: true, status: 200, json: async () => ({ restored: true, body: JSON.parse(init.body) }) };
            }
            throw new Error(`Unexpected URL: ${u}`);
        },
    });
    await flushAsync();
    env.fetchCalls.length = 0;

    const health = await env.ZezoDB.getHealth();
    assert.equal(health.pending_sync, 4);

    const pullRes = await env.ZezoDB.pullFromCloud({ force_overwrite: true, refresh_templates: true });
    assert.deepEqual(pullRes.body, { force_overwrite: true, refresh_templates: true });

    const syncStatus = await env.ZezoDB.getSyncStatus();
    assert.equal(syncStatus.failed, 1);

    const pushRes = await env.ZezoDB.pushToCloud({ retry_failed_only: true });
    assert.equal(pushRes.synced, 3);
    assert.deepEqual(pushRes.body, { retry_failed_only: true });

    const exported = await env.ZezoDB.exportJsonBackup();
    assert.equal(exported.version, 2);

    const imported = await env.ZezoDB.importJsonBackup({ students: [{ code: '1' }] });
    assert.deepEqual(imported.received, { students: [{ code: '1' }] });

    const backups = await env.ZezoDB.listBackups();
    assert.equal(backups.backups[0].filename, 'pre_pull_1.db');

    const restored = await env.ZezoDB.restoreBackup('pre_pull_1.db');
    assert.deepEqual(restored.body, { filename: 'pre_pull_1.db' });

    const methodsByPath = Object.fromEntries(env.fetchCalls.map(c => [new URL(c.url).pathname, c.init.method || 'GET']));
    assert.deepEqual(methodsByPath, {
        '/api/health': 'GET',
        '/api/backup/pull': 'POST',
        '/api/sync/status': 'GET',
        '/api/sync/push': 'POST',
        '/api/backup/export-json': 'POST',
        '/api/backup/import-json': 'POST',
        '/api/backup/list': 'GET',
        '/api/backup/restore': 'POST',
    });
});

test('pullFromCloud rejects with status and data on 409 conflict', async () => {
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async (url) => {
            if (String(url).includes('/api/backup/pull')) {
                return { ok: false, status: 409, json: async () => ({ error: 'unsynced changes', pending_sync: 2 }) };
            }
            return { ok: true, status: 200, json: async () => ({ pending_sync: 2, failed_sync: 0, last_pull_at: null }) };
        },
    });
    await assert.rejects(
        () => env.ZezoDB.pullFromCloud(),
        (err) => err.status === 409 && err.data?.pending_sync === 2
    );
});

test('local API helpers reject cleanly in CLOUD_SUPABASE mode', async () => {
    const env = loadZezoEnv({ hostname: 'amrloulah-dev.github.io', port: '', protocol: 'https:' });
    await assert.rejects(() => env.ZezoDB.getHealth(), /LOCAL_SQLITE/);
    await assert.rejects(() => env.ZezoDB.pullFromCloud(), /LOCAL_SQLITE/);
    await assert.rejects(() => env.ZezoDB.pushToCloud(), /LOCAL_SQLITE/);
});

test('getAll/upsert/delete delegate through shared Supabase client (with >1000 pagination)', async () => {
    const page1 = Array.from({ length: 1000 }, (_, i) => ({ code: String(i + 1) }));
    const page2 = [{ code: '1001' }, { code: '1002' }];
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        queryResponses: {
            students({ from }) {
                return { data: from === 0 ? page1 : page2, error: null };
            },
        },
    });

    const rows = await env.ZezoDB.getAll('students');
    assert.equal(rows.length, 1002);
    assert.equal(env.queryCalls[0].from, 0);
    assert.equal(env.queryCalls[0].to, 999);
    assert.equal(env.queryCalls[1].from, 1000);
    assert.equal(env.queryCalls[1].to, 1999);

    await env.ZezoDB.upsert('students', { code: '1003', name: 'Ali' }, 'code');
    assert.deepEqual(JSON.parse(JSON.stringify(env.queryCalls[2])), {
        op: 'upsert',
        table: 'students',
        records: [{ code: '1003', name: 'Ali' }],
        opts: { onConflict: 'code' },
    });

    await env.ZezoDB.delete('students', 'code', '1003');
    assert.deepEqual(JSON.parse(JSON.stringify(env.queryCalls[3])), {
        op: 'delete',
        table: 'students',
        key: 'code',
        value: '1003',
    });
});

test('status banner renders idempotently with print hide CSS, counts, never-pulled label, and sync link', async () => {
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async () => ({
            ok: true,
            status: 200,
            json: async () => ({
                pending_sync: 7,
                failed_sync: 2,
                last_pull_at: null,
                online_reachable: false,
            }),
        }),
    });
    await flushAsync();

    // Calling renderStatusBanner twice must not duplicate
    env.ZezoDB.renderStatusBanner();
    env.ZezoDB.renderStatusBanner();
    const banners = env.document.body.children.filter(el => el.getAttribute('id') === 'zezo-status-banner');
    assert.equal(banners.length, 1);

    const banner = banners[0];
    assert.equal(banner.getAttribute('dir'), 'rtl');
    assert.match(banner.innerHTML, /الوضع المحلي الطارئ/);
    assert.match(banner.innerHTML, /7/);
    assert.match(banner.innerHTML, /2/);
    assert.match(banner.innerHTML, /لم يُجرَ سحب بعد/);
    assert.match(banner.innerHTML, /href="admin-roles\.html#sync-panel"/);
    assert.match(banner.innerHTML, /إدارة المزامنة/);
    assert.match(banner.innerHTML, /data-zezo-refresh/);
    assert.equal(banner.classList.contains('zezo-banner-stale'), false);

    const styleEl = env.document.getElementById('zezo-status-banner-style');
    assert.ok(styleEl);
    assert.match(styleEl.textContent, /@media print\s*\{\s*#zezo-status-banner\s*\{\s*display:\s*none\s*!important;/);
    assert.match(styleEl.textContent, /flex-shrink:\s*0;/);
});

test('status banner turns red (#dc2626) only when last_pull_at > 24h AND online', async () => {
    const olderThan24h = new Date(Date.now() - 25 * 60 * 60 * 1000).toISOString();
    const recentPull = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();

    // Stale + server says online -> RED
    const staleOnline = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        onLine: false,
        fetchImpl: async () => ({
            ok: true,
            status: 200,
            json: async () => ({ pending_sync: 0, failed_sync: 0, last_pull_at: olderThan24h, online_reachable: true }),
        }),
    });
    await flushAsync();
    const b1 = staleOnline.document.getElementById('zezo-status-banner');
    assert.equal(b1.classList.contains('zezo-banner-stale'), true);
    assert.match(
        staleOnline.document.getElementById('zezo-status-banner-style').textContent,
        /\.zezo-banner-stale\s*\{[^}]*background-color:\s*#dc2626/
    );
    assert.doesNotMatch(b1.innerHTML, /data-zezo-failed/, 'must hide failed badge when failed_sync is 0');

    // Stale + server omits online_reachable + navigator.onLine true -> RED
    const staleNavOnline = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        onLine: true,
        fetchImpl: async () => ({
            ok: true,
            status: 200,
            json: async () => ({ pending_sync: 0, failed_sync: 0, last_pull_at: olderThan24h }),
        }),
    });
    await flushAsync();
    assert.equal(staleNavOnline.document.getElementById('zezo-status-banner').classList.contains('zezo-banner-stale'), true);

    // Stale + server says offline -> NOT red
    const staleOffline = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        onLine: true,
        fetchImpl: async () => ({
            ok: true,
            status: 200,
            json: async () => ({ pending_sync: 0, failed_sync: 0, last_pull_at: olderThan24h, online_reachable: false }),
        }),
    });
    await flushAsync();
    assert.equal(staleOffline.document.getElementById('zezo-status-banner').classList.contains('zezo-banner-stale'), false);

    // Fresh + online -> NOT red
    const freshOnline = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async () => ({
            ok: true,
            status: 200,
            json: async () => ({ pending_sync: 0, failed_sync: 0, last_pull_at: recentPull, online_reachable: true }),
        }),
    });
    await flushAsync();
    assert.equal(freshOnline.document.getElementById('zezo-status-banner').classList.contains('zezo-banner-stale'), false);
});

test('status banner is NOT rendered in CLOUD_SUPABASE mode', async () => {
    const env = loadZezoEnv({ hostname: 'amrloulah-dev.github.io', port: '', protocol: 'https:' });
    await flushAsync();
    assert.equal(env.ZezoDB.renderStatusBanner(), null);
    assert.equal(await env.ZezoDB.refreshBanner(), null);
    assert.equal(env.document.getElementById('zezo-status-banner'), null);
});

test('fetch interceptor auto-refreshes banner after local /rest/v1/ mutations without altering response', async () => {
    let pendingCount = 0;
    const fakeMutationResponse = { ok: true, status: 201, marker: 'exact-ref' };
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async (url, init) => {
            const u = String(url);
            if (u.includes('/api/health')) {
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        pending_sync: pendingCount,
                        failed_sync: 0,
                        last_pull_at: new Date().toISOString(),
                        online_reachable: true,
                    }),
                };
            }
            if (u.includes('/rest/v1/students') && (init?.method === 'POST' || init?.method === 'DELETE')) {
                pendingCount += 1;
                return fakeMutationResponse;
            }
            return { ok: true, status: 200, json: async () => [] };
        },
    });
    await flushAsync(40);
    const healthCallsBefore = env.fetchCalls.filter(c => c.url.includes('/api/health')).length;

    // GET /rest/v1/students should NOT trigger a health refresh
    await env.window.fetch('http://localhost:3000/rest/v1/students?select=*', { method: 'GET' });
    await flushAsync(200);
    assert.equal(
        env.fetchCalls.filter(c => c.url.includes('/api/health')).length,
        healthCallsBefore,
        'GET requests must not refresh banner'
    );

    // POST /rest/v1/students MUST return the exact response object AND trigger refresh
    const res = await env.window.fetch('http://localhost:3000/rest/v1/students', {
        method: 'POST',
        body: JSON.stringify({ code: '1' }),
    });
    assert.equal(res, fakeMutationResponse, 'must return original response reference untouched');
    await flushAsync(220);

    const healthCallsAfter = env.fetchCalls.filter(c => c.url.includes('/api/health')).length;
    assert.equal(healthCallsAfter, healthCallsBefore + 1);
    assert.match(env.document.getElementById('zezo-status-banner').innerHTML, /1/);

    // External origin POST must NOT trigger refresh
    await env.window.fetch('https://example.com/rest/v1/students', { method: 'POST' });
    await flushAsync(200);
    assert.equal(
        env.fetchCalls.filter(c => c.url.includes('/api/health')).length,
        healthCallsAfter,
        'non-local origin mutations must not refresh banner'
    );
});

test('offline User Attachment click guard intercepts uploads links in LOCAL_SQLITE and preserves URLs', () => {
    const expectedMsg = 'هذا المرفق محفوظ على السحابة ويتطلب اتصالاً بالإنترنت لعرضه؛ بيانات السجل الأساسية تعمل بشكل طبيعي.';
    const env = loadZezoEnv({ hostname: 'localhost', port: '3000' });

    const publicUrl = `${EXPECTED_SUPABASE_URL}/storage/v1/object/public/uploads/student_1.pdf`;
    const anchor = env.document.createElement('a');
    anchor.setAttribute('href', publicUrl);
    const span = env.document.createElement('span');
    anchor.appendChild(span);

    const evt1 = {
        type: 'click',
        target: span,
        defaultPrevented: false,
        stopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.stopped = true; },
    };
    env.document.dispatchEvent(evt1);

    assert.equal(evt1.defaultPrevented, true);
    assert.equal(anchor.getAttribute('href'), publicUrl, 'must keep stored URL untouched');
    assert.equal(env.swalCalls.length, 1);
    assert.equal(env.swalCalls[0].text, expectedMsg);

    // data-attachment-url with non-public /uploads/ path
    const privateUrl = `${EXPECTED_SUPABASE_URL}/storage/v1/object/uploads/doc_2.jpg`;
    const btn = env.document.createElement('button');
    btn.setAttribute('data-attachment-url', privateUrl);
    const evt2 = {
        type: 'click',
        target: btn,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
    };
    env.document.dispatchEvent(evt2);

    assert.equal(evt2.defaultPrevented, true);
    assert.equal(btn.getAttribute('data-attachment-url'), privateUrl);
    assert.equal(env.swalCalls.length, 2);

    // <a href="#" data-attachment-url=".../uploads/..."> must be intercepted (href must not shadow data-attachment-url)
    const shadowedAnchor = env.document.createElement('a');
    shadowedAnchor.setAttribute('href', '#');
    shadowedAnchor.setAttribute('data-attachment-url', privateUrl);
    const innerIcon = env.document.createElement('i');
    shadowedAnchor.appendChild(innerIcon);
    const evtShadow = {
        type: 'click',
        target: innerIcon,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
    };
    env.document.dispatchEvent(evtShadow);
    assert.equal(evtShadow.defaultPrevented, true);
    assert.equal(shadowedAnchor.getAttribute('href'), '#');
    assert.equal(shadowedAnchor.getAttribute('data-attachment-url'), privateUrl);
    assert.equal(env.swalCalls.length, 3);

    // Non-attachment link (e.g. normal page nav or templates) must NOT be intercepted
    const normalAnchor = env.document.createElement('a');
    normalAnchor.setAttribute('href', 'admin-roles.html#sync-panel');
    const evt3 = {
        type: 'click',
        target: normalAnchor,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
    };
    env.document.dispatchEvent(evt3);
    assert.equal(evt3.defaultPrevented, false);
    assert.equal(env.swalCalls.length, 3);

    // Fallback to window.alert when Swal is missing
    const noSwalEnv = loadZezoEnv({ hostname: 'localhost', port: '3000', includeSwal: false });
    const a2 = noSwalEnv.document.createElement('a');
    a2.setAttribute('href', publicUrl);
    const evt4 = {
        type: 'click',
        target: a2,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
    };
    noSwalEnv.document.dispatchEvent(evt4);
    assert.equal(evt4.defaultPrevented, true);
    assert.equal(noSwalEnv.alertCalls.length, 1);
    assert.equal(noSwalEnv.alertCalls[0], expectedMsg);
});

test('CLOUD_SUPABASE offline event and initial offline load prompt operator to launch تشغيل_المنظومة.bat', () => {
    const env = loadZezoEnv({ hostname: 'amrloulah-dev.github.io', port: '', protocol: 'https:' });
    env.window.dispatchEvent({ type: 'offline' });

    assert.equal(env.swalCalls.length, 1);
    assert.match(env.swalCalls[0].text, /تشغيل_المنظومة\.bat/);

    // Initial load while navigator.onLine === false prompts immediately
    const initialOffline = loadZezoEnv({ hostname: 'amrloulah-dev.github.io', port: '', protocol: 'https:', onLine: false });
    assert.equal(initialOffline.swalCalls.length, 1);
    assert.match(initialOffline.swalCalls[0].text, /تشغيل_المنظومة\.bat/);

    // Explicit call with alert fallback when Swal absent
    const noSwal = loadZezoEnv({ hostname: 'amrloulah-dev.github.io', port: '', protocol: 'https:', includeSwal: false });
    noSwal.ZezoDB.showOfflineOutagePrompt();
    assert.equal(noSwal.alertCalls.length, 1);
    assert.match(noSwal.alertCalls[0], /تشغيل_المنظومة\.bat/);
});

test('status banner refresh button triggers /api/health and server-down fallback does not throw', async () => {
    let failHealth = false;
    let pending = 3;
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async () => {
            if (failHealth) throw new Error('ECONNREFUSED');
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    pending_sync: pending,
                    failed_sync: 0,
                    last_pull_at: new Date().toISOString(),
                    online_reachable: true,
                }),
            };
        },
    });
    await flushAsync();
    const banner = env.document.getElementById('zezo-status-banner');
    assert.match(banner.innerHTML, /3/);

    pending = 5;
    const fakeBtn = env.document.createElement('button');
    fakeBtn.setAttribute('data-zezo-refresh', '');
    fakeBtn.parentElement = banner;
    banner.dispatchEvent({ type: 'click', target: fakeBtn });
    await flushAsync();
    assert.match(banner.innerHTML, /5/);

    failHealth = true;
    const result = await env.ZezoDB.refreshBanner();
    assert.equal(result, null);
    assert.match(banner.innerHTML, /تعذر الاتصال بالخادم المحلي/);
});

test('fetch interceptor preserves rejected mutation promises', async () => {
    const boom = new Error('network down');
    const env = loadZezoEnv({
        hostname: 'localhost',
        port: '3000',
        fetchImpl: async (url) => {
            if (String(url).includes('/rest/v1/')) throw boom;
            return {
                ok: true,
                status: 200,
                json: async () => ({ pending_sync: 0, failed_sync: 0, last_pull_at: new Date().toISOString(), online_reachable: false }),
            };
        },
    });
    await flushAsync(20);
    await assert.rejects(
        () => env.window.fetch('http://localhost:3000/rest/v1/students', { method: 'PATCH', body: '{}' }),
        (err) => err === boom
    );
});

test('getCloudClient always targets Supabase Cloud URL even in LOCAL_SQLITE mode', () => {
    const env = loadZezoEnv({ hostname: 'localhost', port: '3000' });
    assert.equal(env.ZezoDB.isLocal(), true);

    const localClient = env.ZezoDB.getClient();
    const cloudClient = env.ZezoDB.getCloudClient();
    const cloudClientAgain = env.ZezoDB.getCloudClient();

    assert.equal(localClient._url, 'http://localhost:3000');
    assert.equal(cloudClient._url, env.ZezoDB.SUPABASE_URL);
    assert.equal(cloudClient._key, env.ZezoDB.SUPABASE_KEY);
    assert.notEqual(cloudClient, localClient);
    assert.equal(cloudClientAgain, cloudClient);
});
