// =================================================================
// محرك بيانات مستر زيزو الموحد (Zezo Unified Runtime Adapter)
// =================================================================
// يحدد وضع التشغيل تلقائياً حسب اسم المضيف (ADR-0004):
//   localhost / 127.0.0.1 -> LOCAL_SQLITE
//   أي مضيف آخر           -> CLOUD_SUPABASE
// =================================================================

(function (root) {
    'use strict';

    const SUPABASE_URL = 'https://xgsyktjoerrymqoutqcb.supabase.co';
    const SUPABASE_KEY = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Inhnc3lrdGpvZXJyeW1xb3V0cWNiIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODM0NzI2OTUsImV4cCI6MjA5OTA0ODY5NX0.fVdQnU8lQnacNzDTNXtAODbV3Jbgq5ACg5KIw0HFYLM';

    const MODE_LOCAL = 'LOCAL_SQLITE';
    const MODE_CLOUD = 'CLOUD_SUPABASE';
    const LOCAL_HOSTNAMES = new Set(['localhost', '127.0.0.1']);
    const STALE_PULL_THRESHOLD_MS = 24 * 60 * 60 * 1000;
    const REFRESH_DEBOUNCE_MS = 120;
    const BANNER_ID = 'zezo-status-banner';
    const BANNER_STYLE_ID = 'zezo-status-banner-style';

    const ATTACHMENT_PATH_RE = /\/storage\/v1\/object\/(?:public\/)?uploads\//i;
    const OFFLINE_ATTACHMENT_MESSAGE = 'هذا المرفق محفوظ على السحابة ويتطلب اتصالاً بالإنترنت لعرضه؛ بيانات السجل الأساسية تعمل بشكل طبيعي.';
    const CLOUD_OUTAGE_MESSAGE = 'انقطع الاتصال بالإنترنت. يرجى تشغيل الوضع المحلي الطارئ عبر اختصار سطح المكتب (تشغيل_المنظومة.bat) لمتابعة العمل بأمان على القاعدة المحلية.';

    let _client = null;
    let _cloudClient = null;
    let _lastHealth = null;
    let _refreshTimer = null;
    let _fetchInterceptorInstalled = false;
    let _attachmentGuardInstalled = false;
    let _offlineListenerInstalled = false;
    let _initialized = false;

    function resolveHostname() {
        const loc = root && root.location;
        return String((loc && loc.hostname) || '').trim().toLowerCase();
    }

    function resolveMode(hostnameOverride) {
        const host = hostnameOverride !== undefined
            ? String(hostnameOverride || '').trim().toLowerCase()
            : resolveHostname();
        return LOCAL_HOSTNAMES.has(host) ? MODE_LOCAL : MODE_CLOUD;
    }

    function resolveLocalOrigin() {
        const loc = root && root.location;
        if (!loc) return 'http://127.0.0.1:3000';
        if (loc.origin && loc.origin !== 'null') {
            return String(loc.origin).replace(/\/+$/, '');
        }
        const protocol = loc.protocol || 'http:';
        const host = loc.host || `${loc.hostname || '127.0.0.1'}${loc.port ? `:${loc.port}` : ''}`;
        return `${protocol}//${host}`.replace(/\/+$/, '');
    }

    function escapeHtml(value) {
        return String(value ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function formatTimestamp(isoString) {
        if (!isoString) return 'لم يُجرَ سحب بعد';
        const parsed = new Date(isoString);
        if (Number.isNaN(parsed.getTime())) {
            return String(isoString);
        }
        try {
            return parsed.toLocaleString('ar-EG', {
                year: 'numeric',
                month: '2-digit',
                day: '2-digit',
                hour: '2-digit',
                minute: '2-digit',
            });
        } catch (_) {
            return parsed.toISOString().replace('T', ' ').slice(0, 16);
        }
    }

    function isOnlineForBanner(health) {
        if (health && typeof health.online_reachable === 'boolean') {
            return health.online_reachable;
        }
        return Boolean(root && root.navigator && root.navigator.onLine);
    }

    function isPullStale(health, nowMs = Date.now()) {
        if (!health || !health.last_pull_at) return false;
        const pulledMs = Date.parse(health.last_pull_at);
        if (Number.isNaN(pulledMs)) return false;
        return (nowMs - pulledMs) > STALE_PULL_THRESHOLD_MS && isOnlineForBanner(health);
    }

    function showNotice(title, text, icon) {
        if (root && root.Swal && typeof root.Swal.fire === 'function') {
            return root.Swal.fire({
                icon: icon || 'info',
                title,
                text,
                confirmButtonText: 'حسناً',
            });
        }
        if (root && typeof root.alert === 'function') {
            root.alert(text);
        }
        return null;
    }

    function ensureBannerStyles(doc) {
        if (!doc || doc.getElementById(BANNER_STYLE_ID)) return;
        const style = doc.createElement('style');
        style.setAttribute('id', BANNER_STYLE_ID);
        style.textContent = [
            `@media print { #${BANNER_ID} { display: none !important; } }`,
            `#${BANNER_ID} {`,
            '  position: relative; z-index: 100001; width: 100%; box-sizing: border-box; flex-shrink: 0;',
            '  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;',
            '  gap: 8px 14px; padding: 7px 14px; direction: rtl;',
            '  font-family: Cairo, system-ui, -apple-system, sans-serif; font-size: 13px; line-height: 1.4;',
            '  background-color: #1e293b; color: #f8fafc; border-bottom: 2px solid #f59e0b;',
            '}',
            `#${BANNER_ID}.zezo-banner-stale {`,
            '  background-color: #dc2626 !important; color: #ffffff !important; border-bottom-color: #991b1b !important;',
            '}',
            `#${BANNER_ID} .zezo-banner-group { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }`,
            `#${BANNER_ID} .zezo-banner-badge {`,
            '  display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px;',
            '  background: rgba(255,255,255,0.14); font-weight: 700; white-space: nowrap;',
            '}',
            `#${BANNER_ID} .zezo-banner-failed { background: #b91c1c; color: #fff; }`,
            `#${BANNER_ID} a.zezo-banner-link {`,
            '  color: #fde68a; font-weight: 700; text-decoration: underline; white-space: nowrap;',
            '}',
            `#${BANNER_ID}.zezo-banner-stale a.zezo-banner-link { color: #ffffff; }`,
            `#${BANNER_ID} button.zezo-banner-refresh {`,
            '  background: rgba(255,255,255,0.16); color: inherit; border: 1px solid rgba(255,255,255,0.3);',
            '  border-radius: 6px; padding: 2px 8px; cursor: pointer; font-size: 13px; line-height: 1.3;',
            '}',
            `#${BANNER_ID} button.zezo-banner-refresh:hover { background: rgba(255,255,255,0.28); }`,
        ].join('\n');
        const target = doc.head || doc.body || doc.documentElement;
        if (target && typeof target.appendChild === 'function') {
            target.appendChild(style);
        }
    }

    function buildBannerMarkup(health, stale) {
        const pendingCount = health && Number.isFinite(Number(health.pending_sync))
            ? Number(health.pending_sync)
            : 0;
        const failedCount = health && Number.isFinite(Number(health.failed_sync))
            ? Number(health.failed_sync)
            : 0;
        const lastPullLabel = health && health._offlineError
            ? 'تعذر الاتصال بالخادم المحلي'
            : formatTimestamp(health && health.last_pull_at);
        const failedBadge = failedCount > 0
            ? `<span class="zezo-banner-badge zezo-banner-failed" data-zezo-failed>فشل المزامنة: ${failedCount}</span>`
            : '';
        const staleNote = stale
            ? '<span class="zezo-banner-badge">تجاوز آخر سحب 24 ساعة</span>'
            : '';

        return [
            '<div class="zezo-banner-group">',
            '<span class="zezo-banner-badge">الوضع المحلي الطارئ</span>',
            `<span class="zezo-banner-badge" data-zezo-pending>تعديلات معلّقة: ${pendingCount}</span>`,
            failedBadge,
            `<span data-zezo-last-pull>آخر سحب: ${escapeHtml(lastPullLabel)}</span>`,
            staleNote,
            '</div>',
            '<div class="zezo-banner-group">',
            '<a class="zezo-banner-link" href="admin-roles.html#sync-panel">إدارة المزامنة</a>',
            '<button type="button" class="zezo-banner-refresh" data-zezo-refresh title="تحديث حالة المزامنة" aria-label="تحديث حالة المزامنة">↻</button>',
            '</div>',
        ].join('');
    }

    function findAttachmentTarget(startNode) {
        let node = startNode;
        while (node) {
            if (typeof node.hasAttribute === 'function' && node.hasAttribute('data-attachment-url')) {
                const dataUrl = String(node.getAttribute('data-attachment-url') || '');
                if (dataUrl && ATTACHMENT_PATH_RE.test(dataUrl)) {
                    return { element: node, url: dataUrl };
                }
            }
            if (node.tagName && String(node.tagName).toUpperCase() === 'A') {
                const href = String(
                    (typeof node.getAttribute === 'function' && node.getAttribute('href')) || node.href || ''
                );
                if (href && ATTACHMENT_PATH_RE.test(href)) {
                    return { element: node, url: href };
                }
            }
            node = node.parentElement || null;
        }
        return null;
    }

    function installAttachmentGuard(doc) {
        if (!doc || _attachmentGuardInstalled || typeof doc.addEventListener !== 'function') return;
        _attachmentGuardInstalled = true;
        doc.addEventListener('click', function (e) {
            if (!ZezoDB.isLocal()) return;
            const match = findAttachmentTarget(e && e.target);
            if (!match || !ATTACHMENT_PATH_RE.test(match.url)) return;
            if (typeof e.preventDefault === 'function') e.preventDefault();
            if (typeof e.stopPropagation === 'function') e.stopPropagation();
            showNotice('مرفق محفوظ على السحابة', OFFLINE_ATTACHMENT_MESSAGE, 'info');
        }, true);
    }

    function scheduleBannerRefresh() {
        if (!ZezoDB.isLocal()) return;
        if (_refreshTimer) {
            root.clearTimeout(_refreshTimer);
        }
        _refreshTimer = root.setTimeout(function () {
            _refreshTimer = null;
            ZezoDB.refreshBanner();
        }, REFRESH_DEBOUNCE_MS);
    }

    function installFetchInterceptor() {
        if (_fetchInterceptorInstalled || !root || typeof root.fetch !== 'function') return;
        _fetchInterceptorInstalled = true;
        const originalFetch = root.fetch;
        const localOrigin = resolveLocalOrigin();

        root.fetch = function (input, init) {
            const promise = originalFetch.apply(this, arguments);
            try {
                const rawUrl = typeof input === 'string'
                    ? input
                    : (input && typeof input.url === 'string' ? input.url : String(input));
                const method = String(
                    (init && init.method) ||
                    (input && typeof input === 'object' && input.method) ||
                    'GET'
                ).toUpperCase();

                if (method !== 'GET' && method !== 'HEAD') {
                    const parsed = new root.URL(rawUrl, localOrigin);
                    if (parsed.origin === localOrigin && parsed.pathname.startsWith('/rest/v1/')) {
                        if (promise && typeof promise.then === 'function') {
                            promise.then(scheduleBannerRefresh, scheduleBannerRefresh);
                        }
                    }
                }
            } catch (_) {
                // Never interfere with the underlying fetch call.
            }
            return promise;
        };
    }

    function installCloudOfflineListener() {
        if (_offlineListenerInstalled || !root || typeof root.addEventListener !== 'function') return;
        _offlineListenerInstalled = true;
        root.addEventListener('offline', function () {
            ZezoDB.showOfflineOutagePrompt();
        });
    }

    async function apiRequest(apiPath, options) {
        if (!ZezoDB.isLocal()) {
            const err = new Error('Local API endpoints are only available in LOCAL_SQLITE mode.');
            err.code = 'LOCAL_ONLY';
            throw err;
        }
        const opts = Object.assign({ method: 'GET' }, options || {});
        const headers = Object.assign({}, opts.headers || {});
        if (opts.body !== undefined && typeof opts.body !== 'string') {
            opts.body = JSON.stringify(opts.body);
            if (!headers['Content-Type']) {
                headers['Content-Type'] = 'application/json';
            }
        }
        opts.headers = headers;

        const url = `${resolveLocalOrigin()}${apiPath}`;
        const response = await root.fetch(url, opts);
        let data = null;
        if (response && typeof response.json === 'function') {
            try {
                data = await response.json();
            } catch (_) {
                data = null;
            }
        }

        if (!response || !response.ok) {
            const status = response ? response.status : 0;
            const detail = (data && (data.error || data.message)) || `HTTP ${status}`;
            const err = new Error(String(detail));
            err.status = status;
            err.data = data;
            throw err;
        }
        return data;
    }

    function requireClient() {
        const client = ZezoDB.getClient();
        if (!client) {
            throw new Error('Supabase client is not initialized (window.supabase is unavailable).');
        }
        return client;
    }

    const ZezoDB = {
        SUPABASE_URL,
        SUPABASE_KEY,
        MODE_LOCAL,
        MODE_CLOUD,

        getMode: function () {
            return resolveMode();
        },

        isLocal: function () {
            return resolveMode() === MODE_LOCAL;
        },

        isLocalMode: function () {
            return this.isLocal();
        },

        getTargetUrl: function () {
            return this.isLocal() ? resolveLocalOrigin() : SUPABASE_URL;
        },

        getClient: function () {
            if (_client) return _client;
            if (root && root.supabase && typeof root.supabase.createClient === 'function') {
                _client = root.supabase.createClient(this.getTargetUrl(), SUPABASE_KEY);
                root.zezoSupabaseClient = _client;
                return _client;
            }
            if (root && root.zezoSupabaseClient === undefined) {
                root.zezoSupabaseClient = null;
            }
            return null;
        },

        getCloudClient: function () {
            if (_cloudClient) return _cloudClient;
            if (root && root.supabase && typeof root.supabase.createClient === 'function') {
                _cloudClient = root.supabase.createClient(SUPABASE_URL, SUPABASE_KEY);
                return _cloudClient;
            }
            return null;
        },

        // ================= Local Server Control & Sync API =================
        getHealth: function () {
            return apiRequest('/api/health', { method: 'GET' });
        },

        pullFromCloud: function (opts) {
            const options = opts && typeof opts === 'object' ? opts : {};
            const payload = Object.assign({}, options, {
                force_overwrite: Boolean(options.force_overwrite),
                refresh_templates: Boolean(options.refresh_templates),
            });
            return apiRequest('/api/backup/pull', { method: 'POST', body: payload });
        },

        getSyncStatus: function () {
            return apiRequest('/api/sync/status', { method: 'GET' });
        },

        pushToCloud: function (opts) {
            const options = opts && typeof opts === 'object' ? opts : {};
            const payload = Object.assign({}, options, {
                retry_failed_only: Boolean(options.retry_failed_only),
            });
            return apiRequest('/api/sync/push', { method: 'POST', body: payload });
        },

        exportJsonBackup: function () {
            return apiRequest('/api/backup/export-json', { method: 'POST' });
        },

        importJsonBackup: function (payload) {
            return apiRequest('/api/backup/import-json', { method: 'POST', body: payload });
        },

        listBackups: function () {
            return apiRequest('/api/backup/list', { method: 'GET' });
        },

        restoreBackup: function (filename) {
            return apiRequest('/api/backup/restore', {
                method: 'POST',
                body: { filename: String(filename || '') },
            });
        },

        // ================= Unified Top Status Banner =================
        renderStatusBanner: function (healthData) {
            if (!this.isLocal()) return null;
            const doc = root && root.document;
            if (!doc || !doc.body) return null;

            if (healthData !== undefined) {
                _lastHealth = healthData;
            }
            ensureBannerStyles(doc);

            let banner = doc.getElementById(BANNER_ID);
            if (!banner) {
                banner = doc.createElement('div');
                banner.setAttribute('id', BANNER_ID);
                banner.setAttribute('dir', 'rtl');
                banner.setAttribute('role', 'status');
                banner.setAttribute('aria-live', 'polite');
                if (typeof banner.addEventListener === 'function') {
                    banner.addEventListener('click', function (e) {
                        let node = e && e.target;
                        while (node && node !== banner) {
                            if (typeof node.hasAttribute === 'function' && node.hasAttribute('data-zezo-refresh')) {
                                ZezoDB.refreshBanner();
                                return;
                            }
                            node = node.parentElement || null;
                        }
                    });
                }
                if (typeof doc.body.insertBefore === 'function') {
                    doc.body.insertBefore(banner, doc.body.firstChild);
                } else {
                    doc.body.appendChild(banner);
                }
            }

            const stale = isPullStale(_lastHealth);
            if (banner.classList && typeof banner.classList.toggle === 'function') {
                banner.classList.toggle('zezo-banner-stale', stale);
            }
            banner.innerHTML = buildBannerMarkup(_lastHealth, stale);
            return banner;
        },

        refreshBanner: async function () {
            if (!this.isLocal()) return null;
            try {
                const health = await this.getHealth();
                this.renderStatusBanner(health);
                return health;
            } catch (_) {
                this.renderStatusBanner(Object.assign({}, _lastHealth || {}, { _offlineError: true }));
                return null;
            }
        },

        showOfflineOutagePrompt: function () {
            return showNotice('انقطع الاتصال بالإنترنت', CLOUD_OUTAGE_MESSAGE, 'warning');
        },

        // ================= Lightweight Supabase CRUD Helpers =================
        getAll: async function (tableName) {
            const client = requireClient();
            let all = [];
            let start = 0;
            const step = 1000;
            while (true) {
                const { data, error } = await client
                    .from(tableName)
                    .select('*')
                    .range(start, start + step - 1);
                if (error) throw error;
                if (!data || data.length === 0) break;
                all = all.concat(data);
                start += step;
                if (data.length < step) break;
            }
            return all;
        },

        upsert: async function (tableName, recordsArray, conflictKey = 'id') {
            const client = requireClient();
            const rows = Array.isArray(recordsArray) ? recordsArray : [recordsArray];
            const { data, error } = await client
                .from(tableName)
                .upsert(rows, { onConflict: conflictKey });
            if (error) throw error;
            return { success: true, data };
        },

        delete: async function (tableName, keyName, keyValue) {
            const client = requireClient();
            const { error } = await client
                .from(tableName)
                .delete()
                .eq(keyName, keyValue);
            if (error) throw error;
            return { success: true };
        },

        init: function () {
            this.getClient();
            if (_initialized) return;
            _initialized = true;

            if (this.isLocal()) {
                installFetchInterceptor();
                installAttachmentGuard(root && root.document);
                this.renderStatusBanner();
                this.refreshBanner();
            } else {
                installCloudOfflineListener();
                if (root && root.navigator && root.navigator.onLine === false) {
                    this.showOfflineOutagePrompt();
                }
            }
        },
    };

    root.ZezoDB = ZezoDB;
    if (root.zezoSupabaseClient === undefined) {
        root.zezoSupabaseClient = null;
    }

    // Attempt eager client creation (safe no-op if window.supabase is not loaded yet)
    ZezoDB.getClient();

    // Safe auto-initialization
    const doc = root && root.document;
    if (doc) {
        if (doc.readyState === 'loading' && typeof doc.addEventListener === 'function') {
            doc.addEventListener('DOMContentLoaded', function () {
                ZezoDB.init();
            });
        } else {
            ZezoDB.init();
        }
    } else {
        ZezoDB.init();
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = ZezoDB;
    }
})(typeof window !== 'undefined' ? window : globalThis);
