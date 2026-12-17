// common.js — shared utilities for Thetenqiraaat
(function () {
  'use strict';

  const THEME_KEY = 'qiraat-theme';

function escHtml(v) {
  return String(v ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function escAttr(v) {
  return escHtml(v);
}

function applyTheme(theme) {
  const safe = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', safe);
  const btn = document.getElementById('theme-toggle') || document.getElementById('landing-theme-toggle');
  if (btn) {
    const isLight = safe === 'light';
    btn.textContent = isLight ? 'النمط الداكن' : 'النمط الكلاسيكي';
    btn.title = isLight ? 'التحويل للنمط الداكن' : 'التحويل للنمط الكلاسيكي';
    btn.setAttribute('aria-label', btn.title);
  }
}

function initTheme() {
  let saved = 'light';
  try {
    saved = localStorage.getItem(THEME_KEY) || 'light';
  } catch {}
  applyTheme(saved);
}

function toggleTheme() {
  const now = document.documentElement.getAttribute('data-theme') || 'light';
  const next = now === 'dark' ? 'light' : 'dark';
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch {}
  applyTheme(next);
}

function normalizeArabicSearch(str) {
  return String(str || '')
    .replace(/[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640\u00A0]/g, '')
    .replace(/[أإآٱ]/g, 'ا')
    .replace(/ى/g, 'ي')
    .replace(/ة/g, 'ه')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
}

function toast(msg, durationMs = 2600) {
  const t = document.getElementById('toast');
  if (!t) return;
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => t.classList.remove('show'), durationMs);
}

async function copyText(text, successMsg = 'تم النسخ') {
  const val = String(text ?? '').trim();
  if (!val) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(val);
      toast(successMsg);
      return true;
    }
  } catch {}
  try {
    const ta = document.createElement('textarea');
    ta.value = val;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.pointerEvents = 'none';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    if (ok) {
      toast(successMsg);
      return true;
    }
  } catch {}
  toast('تعذر النسخ إلى الحافظة');
  return false;
}

function toggleQiraatBar() {
  const bar = document.getElementById('qiraat-bar');
  const btn = document.getElementById('qbar-toggle');
  if (!bar || !btn) return;
  bar.classList.toggle('is-collapsed');
  const collapsed = bar.classList.contains('is-collapsed');
  btn.textContent = collapsed ? 'إظهار الأدوات' : 'إخفاء الأدوات';
  btn.setAttribute('aria-expanded', String(!collapsed));
}

function fmtTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return '0:00';
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60).toString().padStart(2, '0');
  return `${m}:${s}`;
}

function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

function createCache(prefix) {
  const MAX_MEM_ENTRIES = 30;
  const memCache = new Map();

  function _key(k) {
    return `${prefix}${k}`;
  }

  function _setMem(key, entry) {
    if (memCache.has(key)) memCache.delete(key);
    memCache.set(key, entry);
    while (memCache.size > MAX_MEM_ENTRIES) {
      const oldestKey = memCache.keys().next().value;
      memCache.delete(oldestKey);
    }
  }

  function _evictStorage() {
    const entries = [];
    const now = Date.now();
    const keys = [];
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && k.startsWith(prefix)) keys.push(k);
      }
      for (const k of keys) {
        try {
          const parsed = JSON.parse(localStorage.getItem(k));
          entries.push({ k, exp: parsed.exp });
        } catch {
          localStorage.removeItem(k);
        }
      }
      const valid = [];
      for (const e of entries) {
        if (e.exp <= now) localStorage.removeItem(e.k);
        else valid.push(e);
      }
      if (valid.length > 0) {
        valid.sort((a, b) => a.exp - b.exp);
        const toRemove = Math.max(1, Math.ceil(valid.length * 0.25));
        for (let i = 0; i < Math.min(toRemove, valid.length); i++) {
          localStorage.removeItem(valid[i].k);
        }
        return true;
      }
    } catch {}
    return false;
  }

  function read(key, { allowStale = false } = {}) {
    const now = Date.now();
    const mem = memCache.get(key);
    if (mem) {
      if (mem.exp > now) return { value: mem.value, fresh: true };
      if (allowStale) return { value: mem.value, fresh: false };
      memCache.delete(key);
    }
    try {
      const raw = localStorage.getItem(_key(key));
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (parsed.exp > now) {
        _setMem(key, parsed);
        return { value: parsed.value, fresh: true };
      }
      if (allowStale) {
        return { value: parsed.value, fresh: false };
      }
      localStorage.removeItem(_key(key));
    } catch {}
    return null;
  }

  function write(key, value, ttlMs) {
    const entry = { exp: Date.now() + ttlMs, value };
    _setMem(key, entry);
    const serialized = JSON.stringify(entry);
    if (serialized.length > 512 * 1024) return;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        localStorage.setItem(_key(key), serialized);
        return;
      } catch {
        if (!_evictStorage()) break;
      }
    }
  }

  return { read, write };
}

async function fetchJsonWithRetry(url, { retries = 2, timeoutMs = 15000, backoffMs = 400, signal = null } = {}) {
  if (signal?.aborted) {
    throw signal.reason instanceof Error ? signal.reason : new DOMException('Aborted', 'AbortError');
  }
  let lastErr;
  for (let attempt = 0; attempt <= retries; attempt++) {
    const ctrl = new AbortController();
    const onCallerAbort = () => ctrl.abort(signal.reason);
    if (signal) signal.addEventListener('abort', onCallerAbort, { once: true });
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const resp = await fetch(url, { signal: ctrl.signal });
      if (!resp.ok) {
        const err = new Error(`HTTP ${resp.status}`);
        if (resp.status >= 400 && resp.status < 500 && resp.status !== 408) {
          err.nonRetryable = true;
        }
        throw err;
      }
      return await resp.json();
    } catch (err) {
      lastErr = err;
      if (signal?.aborted) {
        err.nonRetryable = true;
        throw err;
      }
      if (err?.nonRetryable) throw err;
      if (attempt < retries) {
        await sleep(backoffMs * (attempt + 1));
        if (signal?.aborted) {
          throw signal.reason instanceof Error ? signal.reason : new DOMException('Aborted', 'AbortError');
        }
      }
    } finally {
      clearTimeout(timer);
      if (signal) signal.removeEventListener('abort', onCallerAbort);
    }
  }
  throw lastErr;
}

async function getCachedJson(cache, { key, url, ttlMs, retries = 2, shouldCache = null, signal = null }) {
  const cached = cache.read(key, { allowStale: true });
  if (cached?.fresh) return cached.value;
  try {
    const data = await fetchJsonWithRetry(url, { retries, signal });
    if (typeof shouldCache !== 'function' || shouldCache(data)) {
      cache.write(key, data, ttlMs);
    }
    return data;
  } catch (err) {
    if (signal?.aborted) throw err;
    if (cached?.value) {
      toast('تم العرض من النسخة المحفوظة بسبب مشكلة اتصال');
      return cached.value;
    }
    throw err;
  }
}

function normalizeAudioUrl(url) {
  if (typeof url !== 'string') return null;
  const trimmed = url.trim();
  if (!trimmed || trimmed === 'null' || trimmed === 'undefined') return null;
  try {
    const parsed = new URL(trimmed, window.location.href);
    const isSameHttpOrigin =
      parsed.protocol === 'http:' &&
      window.location.protocol === 'http:' &&
      parsed.origin === window.location.origin;
    if (!['https:', 'blob:', 'data:'].includes(parsed.protocol) && !isSameHttpOrigin) {
      return null;
    }
    return parsed.href;
  } catch {
    return null;
  }
}

function buildProxyAudioUrl(url) {
  if (!url || !url.startsWith('https://')) return null;
  if (url.includes('/api/audio-proxy')) return null;
  return `/api/audio-proxy?url=${encodeURIComponent(url)}`;
}

const MOBILE_DRAWER_BP = 900;
const MOBILE_BAR_BP = 768;
let _responsiveShellBound = false;

function isMobileDrawer() {
  return window.innerWidth <= MOBILE_DRAWER_BP;
}

function syncSidebarUi() {
  const sb = document.getElementById('sidebar');
  if (!sb) return;
  const collapsed = sb.classList.contains('collapsed');
  const isOpen = !collapsed;
  const drawerActive = isOpen && isMobileDrawer();
  sb.inert = collapsed;
  sb.setAttribute('aria-hidden', collapsed ? 'true' : 'false');
  const backdrop = document.getElementById('sb-backdrop');
  if (backdrop) {
    backdrop.classList.toggle('open', drawerActive);
    backdrop.setAttribute('aria-hidden', drawerActive ? 'false' : 'true');
  }
  document.body.classList.toggle('sb-drawer-open', drawerActive);
  const btn = document.getElementById('toggle-sb');
  if (btn) btn.setAttribute('aria-expanded', String(isOpen));
}

function toggleSidebar(forceCollapse) {
  const sb = document.getElementById('sidebar');
  if (!sb) return;
  const wasCollapsed = sb.classList.contains('collapsed');
  if (forceCollapse === true) sb.classList.add('collapsed');
  else if (forceCollapse === false) sb.classList.remove('collapsed');
  else sb.classList.toggle('collapsed');
  const nowCollapsed = sb.classList.contains('collapsed');
  syncSidebarUi();

  if (wasCollapsed && !nowCollapsed && isMobileDrawer()) {
    const focusTarget = sb.querySelector('#sb-q') || sb.querySelector('.sb-close-btn');
    focusTarget?.focus();
  } else if (!wasCollapsed && nowCollapsed) {
    if (sb.contains(document.activeElement) || isMobileDrawer()) {
      document.getElementById('toggle-sb')?.focus();
    }
  }
}

function closeSidebarOnMobile() {
  if (isMobileDrawer()) toggleSidebar(true);
}

function initResponsiveShell() {
  const sb = document.getElementById('sidebar');
  if (sb && isMobileDrawer()) {
    sb.classList.add('collapsed');
  }
  const bar = document.getElementById('qiraat-bar');
  const barBtn = document.getElementById('qbar-toggle');
  if (bar && window.innerWidth <= MOBILE_BAR_BP) {
    bar.classList.add('is-collapsed');
    if (barBtn) {
      barBtn.textContent = 'إظهار الأدوات';
      barBtn.setAttribute('aria-expanded', 'false');
    }
  }
  syncSidebarUi();

  if (_responsiveShellBound) return;
  _responsiveShellBound = true;

  document.addEventListener('keydown', (e) => {
    const tag = (e.target?.tagName || '').toLowerCase();
    const isTyping = tag === 'input' || tag === 'textarea' || tag === 'select' || e.target?.isContentEditable;
    if (e.key === 'Escape' && isMobileDrawer()) {
      const sb = document.getElementById('sidebar');
      if (sb && !sb.classList.contains('collapsed')) {
        toggleSidebar(true);
        document.getElementById('toggle-sb')?.focus();
      }
      return;
    }
    if (isTyping || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === '/') {
      const searchInput = document.getElementById('sb-q');
      if (searchInput) {
        e.preventDefault();
        const sb = document.getElementById('sidebar');
        if (sb && sb.classList.contains('collapsed')) toggleSidebar(false);
        searchInput.focus();
        searchInput.select();
      }
    } else if (e.key === 't' || e.key === 'T') {
      if (document.getElementById('theme-toggle') || document.getElementById('landing-theme-toggle')) {
        toggleTheme();
      }
    }
  });

  let wasMobile = isMobileDrawer();
  window.addEventListener('resize', () => {
    const nowMobile = isMobileDrawer();
    if (!wasMobile && nowMobile) {
      const sbEl = document.getElementById('sidebar');
      if (sbEl) {
        const hadFocus = sbEl.contains(document.activeElement);
        sbEl.classList.add('collapsed');
        syncSidebarUi();
        if (hadFocus) document.getElementById('toggle-sb')?.focus();
      }
    } else {
      syncSidebarUi();
    }
    wasMobile = nowMobile;
  });
}

function readInitialSurahs() {
  if (Array.isArray(window.__INITIAL_SURAHS__) && window.__INITIAL_SURAHS__.length) {
    return window.__INITIAL_SURAHS__;
  }
  const el = document.getElementById('initial-surahs');
  if (!el) return null;
  try {
    const parsed = JSON.parse(el.textContent || 'null');
    return Array.isArray(parsed) && parsed.length ? parsed : null;
  } catch {
    return null;
  }
}

document.addEventListener('click', (e) => {
  if (e.target.closest('#theme-toggle, #landing-theme-toggle')) {
    toggleTheme();
  }
});

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initTheme);
} else {
  initTheme();
}

  window.Common = {
    escHtml,
    escAttr,
    normalizeArabicSearch,
    initTheme,
    applyTheme,
    toggleTheme,
    toast,
    copyText,
    toggleQiraatBar,
    fmtTime,
    createCache,
    fetchJsonWithRetry,
    getCachedJson,
    normalizeAudioUrl,
    buildProxyAudioUrl,
    readInitialSurahs,
    isMobileDrawer,
    syncSidebarUi,
    toggleSidebar,
    closeSidebarOnMobile,
    initResponsiveShell,
  };
  window.toggleTheme = toggleTheme;
})();
