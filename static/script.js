// script.js — Readings comparison page
(function () {
  'use strict';

  const {
  escHtml,
  escAttr,
  normalizeArabicSearch,
  initTheme,
  toast,
  fmtTime,
  createCache,
  fetchJsonWithRetry,
  getCachedJson,
  normalizeAudioUrl,
  buildProxyAudioUrl,
  readInitialSurahs,
  toggleSidebar,
  closeSidebarOnMobile,
  initResponsiveShell,
} = window.Common;

const SURAH_LIST_TTL = 1000 * 60 * 60 * 24;
const EDITION_TTL    = 1000 * 60 * 60 * 6;
const AUDIO_MAP_TTL  = 1000 * 60 * 60 * 6;

const cache          = createCache('qiraat-cache-v6:');
const audioMapCache  = new Map();
const recitersCache  = new Map();
const junctureDetailCache = new Map();

let QIRAAT               = [];
let IMAMS                = [];
let allSurahs            = [];
let curSurah             = null;
let activeTab            = 'mushaf';
let selected             = new Set(['hafs', 'warsh']);
let selectedReciters     = {};
let audios               = {};
let timedSurahAudios     = {};
let resolvedAudioSources = {};
let loadTicket           = 0;
let reciterTickets       = {};
const reciterAbortControllers = {};
let contentAbortController    = null;
let audioAbortController      = null;
const inspectorTriggers       = new WeakMap();
let highlightDiffs       = true;
let autoPlayEnabled      = false;
let playbackSpeed        = 1;

function bindStaticControls() {
  document.getElementById('toggle-sb')?.addEventListener('click', () => toggleSB());
  document.querySelector('.sb-close-btn')?.addEventListener('click', () => toggleSB());
  document.getElementById('sb-backdrop')?.addEventListener('click', () => toggleSB(true));
  document.getElementById('sb-q')?.addEventListener('input', (e) => filterSurahs(e.target.value));
  document.getElementById('qbar-toggle')?.addEventListener('click', () => toggleQiraatBar());
  document.querySelectorAll('.tab[data-tab]').forEach(b => {
    b.addEventListener('click', () => switchTab(b.dataset.tab));
  });
  document.querySelectorAll('.preset-btn[data-preset]').forEach(b => {
    b.addEventListener('click', () => applyPreset(b.dataset.preset));
  });
  document.getElementById('btn-go')?.addEventListener('click', () => loadContent());
  ['r-start', 'r-end'].forEach(id => {
    document.getElementById(id)?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        loadContent();
      }
    });
  });
  document.getElementById('opt-diff')?.addEventListener('change', (e) => toggleDiffHighlight(e.target.checked));
  document.getElementById('opt-autoplay')?.addEventListener('change', (e) => setAutoPlay(e.target.checked));
  document.getElementById('opt-speed')?.addEventListener('change', (e) => setPlaybackSpeed(e.target.value));
}

// ── boot ───────────────────────────────────────────────────────────────────────
(async () => {
  initTheme();
  initResponsiveShell();
  bindStaticControls();
  const params = new URLSearchParams(window.location.search);
  const qParam = params.get('q');
  if (qParam) {
    const keys = qParam.split(',').map(s => s.trim().toLowerCase()).filter(Boolean);
    if (keys.length) selected = new Set(keys);
  }
  const tabParam = params.get('tab');
  if (tabParam === 'compare' || tabParam === 'mushaf') {
    activeTab = tabParam;
    document.querySelectorAll('.tab[data-tab]').forEach(b => {
      const isAct = b.dataset.tab === activeTab;
      b.classList.toggle('active', isAct);
      b.setAttribute('aria-pressed', String(isAct));
    });
  }

  await Promise.all([loadQiraat(), loadSurahs()]);
  if (QIRAAT.length) {
    const validKeys = new Set(QIRAAT.map(q => q.key));
    const filtered = Array.from(selected).filter(k => validKeys.has(k));
    selected = new Set(filtered.length ? filtered : ['hafs', 'warsh'].filter(k => validKeys.has(k)));
  }
  buildGroups();
  syncQiraatBarToggle();

  const surahNum = Number(params.get('surah'));
  if (surahNum >= 1 && surahNum <= 114 && allSurahs.length) {
    await pickSurah(surahNum, {
      start: Number(params.get('start')) || null,
      end: Number(params.get('end')) || null,
    });
  }
})();

async function loadQiraat() {
  try {
    const [qList, iList] = await Promise.all([
      getCachedJson(cache, { key: 'qiraat-list-v3', url: '/api/qiraat', ttlMs: 1000 * 60 * 60 * 24 }),
      getCachedJson(cache, { key: 'imams-list-v1', url: '/api/imams', ttlMs: 1000 * 60 * 60 * 24 }).catch(() => []),
    ]);
    QIRAAT = Array.isArray(qList) ? qList : [];
    IMAMS = Array.isArray(iList) ? iList : [];
  } catch {
    toast('تعذّر تحميل قائمة القراءات من الخادم');
  }
}

// ── URL state sync ─────────────────────────────────────────────────────────────
function syncUrlState() {
  try {
    const url = new URL(window.location.href);
    if (curSurah) url.searchParams.set('surah', String(curSurah.number));
    else url.searchParams.delete('surah');

    const startEl = document.getElementById('r-start');
    const endEl = document.getElementById('r-end');
    if (curSurah && startEl && endEl) {
      url.searchParams.set('start', startEl.value);
      url.searchParams.set('end', endEl.value);
    }
    url.searchParams.set('tab', activeTab);
    if (selected.size) url.searchParams.set('q', Array.from(selected).join(','));
    else url.searchParams.delete('q');
    window.history.replaceState({}, '', url.toString());
  } catch {}
}

// ── grouped qiraat chips & presets ─────────────────────────────────────────────
function buildGroups() {
  const container = document.getElementById('q-groups');
  if (!container) return;

  const byImam = new Map();
  QIRAAT.forEach(q => {
    const ik = q.imamKey || 'other';
    if (!byImam.has(ik)) {
      byImam.set(ik, { key: ik, name: q.imamName || ik, items: [] });
    }
    byImam.get(ik).items.push(q);
  });

  const orderedGroups = [];
  if (IMAMS.length) {
    IMAMS.forEach(im => {
      if (byImam.has(im.key)) orderedGroups.push(byImam.get(im.key));
    });
  }
  byImam.forEach((grp, key) => {
    if (!orderedGroups.some(g => g.key === key)) orderedGroups.push(grp);
  });

  container.innerHTML = orderedGroups.map(grp => `
    <div class="q-group">
      <span class="q-group-title">${escHtml(grp.name)}</span>
      <div class="q-group-chips">
        ${grp.items.map(q => {
          const isOn = selected.has(q.key);
          const isFull = q.textTier === 'kfgqpc_full' || q.textTier === 'full';
          return `<button type="button" class="q-chip${isOn ? ' on' : ''}" data-key="${escAttr(q.key)}" aria-pressed="${isOn ? 'true' : 'false'}" title="${escAttr(q.displayName || q.rawiName || q.key)}">
            <span class="dot" style="background:${escAttr(q.color || '#888')}"></span>
            <span>${escHtml(q.rawiName || q.key)}</span>
            ${isFull ? '' : '<span class="chip-mini-tag" title="نص حفص مع بيان الأوجه">أوجه</span>'}
          </button>`;
        }).join('')}
      </div>
    </div>
  `).join('');

  container.querySelectorAll('.q-chip').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.key;
      if (selected.has(k)) selected.delete(k);
      else selected.add(k);
      const nowOn = selected.has(k);
      btn.classList.toggle('on', nowOn);
      btn.setAttribute('aria-pressed', String(nowOn));
      if (curSurah) document.getElementById('btn-go')?.classList.add('is-dirty');
      syncUrlState();
    });
  });
}

function renderEmptySelection() {
  const content = document.getElementById('content');
  if (!content) return;
  abortPendingFetches();
  stopAll();
  content.innerHTML = `${workspaceHeaderMarkup()}<div class="empty-state v-window">
    <div class="v-titlebar"><span>تنبيه</span><span class="mono">READY</span></div>
    <div class="v-window-body">
      <div class="empty-title">لم يتم اختيار أي قراءة</div>
      <div class="empty-sub">اختر قراءة واحدة على الأقل من الأعلى لعرض الآيات.</div>
    </div>
  </div>`;
}

function applyPreset(mode) {
  if (mode === 'clear') {
    selected.clear();
  } else if (mode === 'kfgqpc') {
    selected = new Set(QIRAAT.filter(q => q.textTier === 'kfgqpc_full' || q.textTier === 'full').map(q => q.key));
  } else if (mode === 'ten') {
    const picks = [];
    const preferred = ['qaloon', 'bazzi', 'douri', 'hisham', 'hafs', 'khalaf_hamzah', 'harith', 'wardan', 'ruways', 'ishaq'];
    preferred.forEach(k => {
      const q = QIRAAT.find(x => x.key === k);
      if (q) picks.push(q.key);
    });
    selected = new Set(picks);
  }
  buildGroups();
  syncUrlState();
  if (curSurah) {
    if (selected.size) loadContent();
    else renderEmptySelection();
  }
}

// ── surah list (SSR hydrated or local /api/surahs) ─────────────────────────────
async function loadSurahs() {
  const el = document.getElementById('surah-list');
  const initial = readInitialSurahs();
  if (initial) {
    allSurahs = initial;
    renderList(allSurahs);
    return;
  }
  try {
    const d = await getCachedJson(cache, { key: 'surah-list-local-v1', url: '/api/surahs', ttlMs: SURAH_LIST_TTL, retries: 2 });
    allSurahs = d.data || [];
    renderList(allSurahs);
  } catch {
    if (el) {
      el.innerHTML = `<div class="loader">
        <div class="loader-txt">تعذّر تحميل فهرس السور</div>
        <button type="button" class="v-btn" style="margin-top:8px" data-action="retry-surahs">إعادة المحاولة</button>
      </div>`;
    }
    toast('تعذّر تحميل السور');
  }
}

function renderList(list) {
  const el = document.getElementById('surah-list');
  if (!el) return;
  el.innerHTML = list.length
    ? list.map(s => {
        const isAct = curSurah?.number === s.number;
        return `<button type="button" class="s-item${isAct ? ' active' : ''}" data-surah="${s.number}"${isAct ? ' aria-current="true"' : ''}>
        <span class="s-num">${s.number}</span>
        <span class="s-name">${escHtml(s.name)}</span>
        <span class="s-count">${s.numberOfAyahs}</span>
      </button>`;
      }).join('')
    : '<div class="loader"><div class="loader-txt">لا نتائج</div></div>';
}

function filterArr(q) {
  if (!q) return allSurahs;
  const nq = normalizeArabicSearch(q);
  const qq = q.toLowerCase();
  return allSurahs.filter(s =>
    normalizeArabicSearch(s.name).includes(nq) ||
    (s.englishName || '').toLowerCase().includes(qq) ||
    String(s.number).startsWith(q.trim())
  );
}

function filterSurahs(q) {
  renderList(filterArr(q));
}

async function pickSurah(num, rangeOverride = null) {
  if (!allSurahs.length) await loadSurahs();
  curSurah = allSurahs.find(s => s.number === num);
  if (!curSurah) return;
  closeSidebarOnMobile();
  stopAll();
  const max = curSurah.numberOfAyahs;
  const startEl = document.getElementById('r-start');
  const endEl = document.getElementById('r-end');
  startEl.max = max;
  endEl.max = max;
  startEl.value = rangeOverride?.start ? Math.max(1, Math.min(max, rangeOverride.start)) : 1;
  endEl.value = rangeOverride?.end ? Math.max(Number(startEl.value), Math.min(max, rangeOverride.end)) : max;

  renderList(filterArr(document.getElementById('sb-q').value));
  await loadContent();
}

function switchTab(tab) {
  activeTab = tab;
  document.querySelectorAll('.tab[data-tab]').forEach(b => {
    const isAct = b.dataset.tab === tab;
    b.classList.toggle('active', isAct);
    b.setAttribute('aria-pressed', String(isAct));
  });
  syncUrlState();
  if (curSurah) loadContent();
}

function toggleSB(forceCollapse) { toggleSidebar(forceCollapse); }

function syncQiraatBarToggle() {
  const bar = document.getElementById('qiraat-bar');
  const btn = document.getElementById('qbar-toggle');
  if (!bar || !btn) return;
  const collapsed = bar.classList.contains('is-collapsed');
  btn.textContent = collapsed ? 'إظهار الأدوات' : 'إخفاء الأدوات';
  btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
}

function toggleQiraatBar() {
  const bar = document.getElementById('qiraat-bar');
  if (!bar) return;
  bar.classList.toggle('is-collapsed');
  syncQiraatBarToggle();
}

function toggleDiffHighlight(enabled) {
  highlightDiffs = Boolean(enabled);
  if (curSurah) loadContent();
}

function setAutoPlay(enabled) {
  autoPlayEnabled = Boolean(enabled);
}

function abortPendingFetches() {
  if (contentAbortController) {
    contentAbortController.abort();
    contentAbortController = null;
  }
  if (audioAbortController) {
    audioAbortController.abort();
    audioAbortController = null;
  }
  Object.keys(reciterAbortControllers).forEach(k => {
    reciterAbortControllers[k]?.abort();
    delete reciterAbortControllers[k];
  });
}

function setPlaybackSpeed(val) {
  const num = Number(val);
  playbackSpeed = Number.isFinite(num) && num > 0 ? num : 1;
  new Set([...Object.values(audios), ...Object.values(timedSurahAudios)]).forEach(a => {
    try { a.playbackRate = playbackSpeed; } catch {}
  });
}

  // ── Arabic word diff highlighting vs Hafs ───────────────────────────────────
  function _normDiffToken(word) {
    let s = String(word || '')
      .normalize('NFC')
      .replace(/[\u06D6-\u06E0\u06E2-\u06EB\u06ED\u0640\u00A0\u200C\u200D٠-٩0-9۞۩]/g, '')
      .replace(/\u06E1/g, '\u0652')
      .replace(/\u08F0/g, '\u064B')
      .replace(/\u08F1/g, '\u064C')
      .replace(/\u08F2/g, '\u064D')
      .replace(/ا[\u064E\u064F\u0650]?\u06EC/g, 'ا')
      .replace(/[\u06EC\u065E\u0657]/g, '')
      .replace(/ٱ/g, 'ا')
      .replace(/^ا([\u064E\u064F])/g, 'أ$1')
      .replace(/^ا(\u0650)/g, 'إ$1')
      .replace(/([\u064B-\u0650\u0670])\u0651/g, '\u0651$1')
      .replace(/اً/g, 'ًا')
      .trim();
    if (s === 'لِلهِ') s = 'لِلَّهِ';
    return s;
  }

  function _computeLcsMatchedIndices(qNormTokens, hNormTokens) {
    const n = qNormTokens.length;
    const m = hNormTokens.length;
    const matched = new Set();
    if (!n || !m) return matched;
    const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        if (qNormTokens[i] && qNormTokens[i] === hNormTokens[j]) {
          dp[i][j] = dp[i + 1][j + 1] + 1;
        } else {
          dp[i][j] = dp[i + 1][j] >= dp[i][j + 1] ? dp[i + 1][j] : dp[i][j + 1];
        }
      }
    }
    let i = 0;
    let j = 0;
    while (i < n && j < m) {
      if (qNormTokens[i] && qNormTokens[i] === hNormTokens[j]) {
        matched.add(i);
        i++;
        j++;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        i++;
      } else {
        j++;
      }
    }
    return matched;
  }

  function _normVariantLookup(text) {
    return normalizeArabicSearch(
      String(text || '')
        .replace(/[\u06D6-\u06ED\u0640\u00A0\u200C\u200D٠-٩0-9۞۩]/g, '')
    );
  }

  function _buildVariantTokenMap(tokens, variantsList) {
    const matchedSpans = new Map();
    const occupied = new Set();
    if (!Array.isArray(tokens) || !tokens.length || !Array.isArray(variantsList) || !variantsList.length) {
      return matchedSpans;
    }

    const usedVariants = new Set();
    // Pass 1: Explicit 1-based word_position from QF segments
    variantsList.forEach((v, vIdx) => {
      const pos = Number(v?.word_position);
      if (Number.isInteger(pos) && pos >= 1 && pos <= tokens.length) {
        const idx = pos - 1;
        if (!occupied.has(idx)) {
          occupied.add(idx);
          usedVariants.add(vIdx);
          matchedSpans.set(idx, { endIdx: idx, vIdx, variant: v });
        }
      }
    });

    // Pass 2: Normalized Arabic phrase/word match against hafs_word
    const normTokens = tokens.map(t => _normVariantLookup(t));
    variantsList.forEach((v, vIdx) => {
      if (usedVariants.has(vIdx)) return;
      const hw = _normVariantLookup(v?.hafs_word || '');
      if (!hw) return;
      const hwParts = hw.split(/\s+/).filter(Boolean);
      if (!hwParts.length || hwParts.length > 4) return;

      for (let i = 0; i <= normTokens.length - hwParts.length; i++) {
        let overlap = false;
        for (let k = 0; k < hwParts.length; k++) {
          if (occupied.has(i + k)) { overlap = true; break; }
        }
        if (overlap) continue;

        let ok = true;
        for (let k = 0; k < hwParts.length; k++) {
          const nt = normTokens[i + k];
          const hp = hwParts[k];
          if (!nt || (nt !== hp && !(hp.length >= 3 && nt.includes(hp)))) {
            ok = false;
            break;
          }
        }
        if (ok) {
          for (let k = 0; k < hwParts.length; k++) occupied.add(i + k);
          usedVariants.add(vIdx);
          matchedSpans.set(i, { endIdx: i + hwParts.length - 1, vIdx, variant: v });
        }
      }
    });

    return matchedSpans;
  }

  function _hasConcreteVariantText(v, baseSpanText) {
    const vt = String(v?.variant_text || '').trim();
    if (!vt || vt === 'أصول القراءة' || vt === 'فرش الحروف') return false;
    return _normDiffToken(vt) !== _normDiffToken(baseSpanText);
  }

  function renderAyahTextWithDiff(text, hafsText, qKey, variantsList = [], isFallback = false, ayahNum = 0) {
    if (!highlightDiffs) {
      return escHtml(text);
    }
    const tokens = String(text || '').split(/\s+/).filter(Boolean);
    if (!tokens.length) return escHtml(text);

    const variantMap = _buildVariantTokenMap(tokens, variantsList);
    const hafsTokens = String(hafsText || '').split(/\s+/).filter(Boolean);
    const qNormTokens = tokens.map(_normDiffToken);
    const hNormTokens = hafsTokens.map(_normDiffToken);
    const lcsMatched = (!isFallback && hafsText && qKey !== 'hafs')
      ? _computeLcsMatchedIndices(qNormTokens, hNormTokens)
      : null;

    const parts = [];
    for (let i = 0; i < tokens.length; i++) {
      const span = variantMap.get(i);
      if (span) {
        const spanTokens = tokens.slice(i, span.endIdx + 1);
        const spanText = spanTokens.join(' ');
        const v = span.variant || {};
        const isQf = v.source === 'quran_foundation';
        const showInlineAlt = isFallback && _hasConcreteVariantText(v, spanText);
        const inner = showInlineAlt
          ? `<span class="dw-base">${escHtml(spanText)}</span><span class="dw-alt">${escHtml(v.variant_text)}</span>`
          : escHtml(spanText);
        parts.push(
          `<button type="button" class="diff-word diff-word-btn${isQf ? ' is-qf-diff' : ''}" data-qkey="${escAttr(qKey)}" data-ayah="${ayahNum}" data-vidx="${span.vIdx}" aria-expanded="false">${inner}</button>`
        );
        i = span.endIdx;
        continue;
      }

      const tok = tokens[i];
      if (lcsMatched && qNormTokens[i] && !lcsMatched.has(i)) {
        parts.push(`<span class="diff-word">${escHtml(tok)}</span>`);
        continue;
      }
      parts.push(escHtml(tok));
    }
    return parts.join(' ');
  }

// ── audio source resolution (backend 4-tier) ──────────────────────────────────
async function fetchBackendReciters(qKey, surahNumber, signal = null) {
  const rKey = `${qKey}:${surahNumber}`;
  const cached = recitersCache.get(rKey);
  if (cached && cached.exp > Date.now()) return cached.items;
  try {
    const d = await fetchJsonWithRetry(
      `/api/audio/reciters?qiraa=${encodeURIComponent(qKey)}&surah=${surahNumber}`,
      { retries: 1, timeoutMs: 10000, signal },
    );
    const items = d?.reciters || [];
    recitersCache.set(rKey, { exp: Date.now() + AUDIO_MAP_TTL, items });
    return items;
  } catch {
    return [];
  }
}

async function fetchBackendAudioMap(qKey, surahNumber, reciterId = null, signal = null) {
  const cKey = `audiomap:${qKey}:${surahNumber}:${reciterId || 'auto'}`;
  const cached = audioMapCache.get(cKey);
  if (cached && cached.exp > Date.now()) return cached.data;

  try {
    let url = `/api/audio/surah-map?qiraa=${encodeURIComponent(qKey)}&surah=${surahNumber}`;
    if (reciterId) url += `&reciter=${encodeURIComponent(reciterId)}`;
    const data = await fetchJsonWithRetry(url, { retries: 1, timeoutMs: 14000, signal });
    if (data?.available) {
      audioMapCache.set(cKey, { exp: Date.now() + AUDIO_MAP_TTL, data });
      return data;
    }
    audioMapCache.set(cKey, { exp: Date.now() + 60 * 1000, data: null });
    return null;
  } catch {
    return null;
  }
}

async function resolveAudioSources(chosen, surahNumber, signal = null) {
  const pairs = await Promise.all(chosen.map(async q => {
    const prefReciter = selectedReciters[q.key] || null;
    const [res, reciters] = await Promise.all([
      fetchBackendAudioMap(q.key, surahNumber, prefReciter, signal),
      fetchBackendReciters(q.key, surahNumber, signal),
    ]);

    if (!res || !res.available) {
      return [q.key, { mode: 'none', reciter: q.displayName || q.rawiName, reciters }];
    }

    if (res.mode === 'ayah' && res.ayah_map) {
      return [q.key, {
        mode:        'ayah',
        source:      res.source,
        reciterId:   res.reciter_id || prefReciter,
        reciter:     res.reciter_name || q.rawiName,
        reciters,
        urlForAyah:  n => res.ayah_map[String(n)] || res.ayah_map[n] || null,
      }];
    }

    if (res.mode === 'timed-surah' && res.surah_url && res.timings) {
      return [q.key, {
        mode:        'timed-surah',
        source:      res.source,
        reciterId:   res.reciter_id || prefReciter,
        reciter:     res.reciter_name || q.rawiName,
        reciters,
        surahUrl:    res.surah_url,
        timings:     res.timings,
      }];
    }

    if (res.mode === 'surah' && res.surah_url) {
      return [q.key, {
        mode:        'surah',
        source:      res.source,
        reciterId:   res.reciter_id || prefReciter,
        reciter:     res.reciter_name || q.rawiName,
        reciters,
        url:         res.surah_url,
      }];
    }

    return [q.key, { mode: 'none', reciter: q.rawiName, reciters }];
  }));
  return Object.fromEntries(pairs);
}

function buildDefaultAudioSources(chosen) {
  return Object.fromEntries(chosen.map(q => [q.key, { mode: 'none', reciter: 'جارٍ تجهيز الصوت...', reciters: [] }]));
}

async function onReciterChange(qKey, newReciterId) {
  if (!curSurah) return;
  const surahAtStart = curSurah.number;
  const ticketAtStart = loadTicket;
  if (reciterAbortControllers[qKey]) {
    reciterAbortControllers[qKey].abort();
  }
  const ctrl = new AbortController();
  reciterAbortControllers[qKey] = ctrl;

  const rTicket = (reciterTickets[qKey] = (reciterTickets[qKey] || 0) + 1);
  selectedReciters[qKey] = newReciterId;
  stopAll();
  const chosen = window._lastRenderArgs?.chosen || QIRAAT.filter(q => selected.has(q.key));
  const res = await fetchBackendAudioMap(qKey, surahAtStart, newReciterId, ctrl.signal);
  if (reciterAbortControllers[qKey] === ctrl) {
    delete reciterAbortControllers[qKey];
  }
  if (
    ctrl.signal.aborted ||
    !curSurah ||
    curSurah.number !== surahAtStart ||
    ticketAtStart !== loadTicket ||
    rTicket !== reciterTickets[qKey]
  ) {
    return;
  }
  const existingReciters = resolvedAudioSources[qKey]?.reciters || [];

  if (res?.available && res.mode === 'ayah' && res.ayah_map) {
    resolvedAudioSources[qKey] = {
      mode: 'ayah', source: res.source, reciterId: res.reciter_id,
      reciter: res.reciter_name, reciters: existingReciters,
      urlForAyah: n => res.ayah_map[String(n)] || res.ayah_map[n] || null,
    };
  } else if (res?.available && res.mode === 'timed-surah' && res.surah_url) {
    resolvedAudioSources[qKey] = {
      mode: 'timed-surah', source: res.source, reciterId: res.reciter_id,
      reciter: res.reciter_name, reciters: existingReciters,
      surahUrl: res.surah_url, timings: res.timings,
    };
  } else if (res?.available && res.mode === 'surah' && res.surah_url) {
    resolvedAudioSources[qKey] = {
      mode: 'surah', source: res.source, reciterId: res.reciter_id,
      reciter: res.reciter_name, reciters: existingReciters,
      url: res.surah_url,
    };
  } else {
    toast('تعذّر تحميل صوت هذا القارئ');
    return;
  }

  if (window._lastRenderArgs) {
    const { textData, start: rStart, end: rEnd } = window._lastRenderArgs;
    hydrateAudioSlots(chosen, textData, rStart, rEnd, resolvedAudioSources);
  }
}

// ── rendering helpers ──────────────────────────────────────────────────────────
function workspaceHeaderMarkup() {
  if (!curSurah) return '';
  const rev = curSurah.revelationType === 'Meccan' ? 'مكية' : 'مدنية';
  return `<div class="workspace-hdr">
    <h1 class="tb-name">${escHtml(curSurah.name)}</h1>
    <div class="tb-meta">${escHtml(curSurah.englishName)} · ${rev} · ${curSurah.numberOfAyahs} آية · ${selected.size} روايات محددة</div>
  </div>`;
}

function textTierBadge(q, textState, hasQfVariants = false) {
  if (textState?.status === 'error') {
    const tip = textState.error ? ` title="${escAttr(textState.error)}"` : '';
    return `<span class="fallback-badge" style="background:var(--danger);color:#fff"${tip}>تعذّر جلب النص</span>`;
  }
  if (textState?.status === 'unavailable') {
    return '<span class="fallback-badge" style="background:#555555;color:#fff">النص غير متاح</span>';
  }
  if (q.textTier === 'kfgqpc_full') {
    return '<span class="tier-badge tier-full" title="نص عثماني مخصص من مصحف مجمع الملك فهد">مصحف مجمع الملك فهد</span>';
  }
  if (hasQfVariants) {
    return '<span class="tier-badge tier-qf" title="نص حفص مع فروق كلمات حية من واجهة مؤسسة القرآن">فروق QF الحية</span>';
  }
  if (q.textTier === 'annotated_hafs' || q.fallback) {
    return '<span class="fallback-badge" title="يعرض نص حفص مع بيان أوجه القراءة المتوفرة">نص حفص + الأوجه</span>';
  }
  return '';
}

function buildAudioMarkup(audio, pid, qKey, audioAyah, extraAyah = null, slotAyah = audioAyah) {
  if (audioAyah === null) {
    return '<div class="audio-player disabled">لا يوجد مقطع صوتي مستقل (تبدأ التلاوة من الآية التالية)</div>';
  }
  if (!audio) return '<div class="audio-player disabled">لا يتوفر صوت</div>';
  if (audio.mode === 'ayah') {
    const url = typeof audio.urlForAyah === 'function' ? audio.urlForAyah(audioAyah) : null;
    const extraUrl = extraAyah && typeof audio.urlForAyah === 'function' ? audio.urlForAyah(extraAyah) : null;
    return playerHTML(pid, url, qKey, slotAyah, extraUrl);
  }
  if (audio.mode === 'timed-surah') {
    const t = audio.timings?.[String(audioAyah)] || audio.timings?.[audioAyah];
    if (!t) {
      return '<div class="audio-player disabled">لا يتوفر توقيت لهذه الآية (استمع للسورة كاملة)</div>';
    }
    let endMs = t.end_ms;
    if (extraAyah) {
      const tExtra = audio.timings?.[String(extraAyah)] || audio.timings?.[extraAyah];
      if (tExtra && Number.isFinite(tExtra.end_ms)) {
        endMs = tExtra.end_ms;
      }
    }
    return playerHTMLTimed(pid, qKey, slotAyah, audio.surahUrl, t.start_ms, endMs);
  }
  if (audio.mode === 'surah') {
    return '<div class="audio-player disabled">الصوت متاح كاملًا أعلى الصفحة</div>';
  }
  return '<div class="audio-player disabled">لا يتوفر صوت لهذه القراءة حالياً</div>';
}

  function _variantSourceLabel(source) {
    if (source === 'quran_foundation') return 'QF';
    if (source === 'shatibiyyah_durrah') return 'الشاطبية والدرة';
    return 'مُحقق';
  }

  function buildVariantsMarkup(variantsList, qKey = '', ayahNum = 0) {
    if (!Array.isArray(variantsList) || !variantsList.length) return '';
    const hasQf = variantsList.some(v => v.source === 'quran_foundation');
    return `<div class="q-variants">
      <div class="qv-title">أوجه القراءة في هذه الآية:</div>
      ${variantsList.map((v, idx) => {
        const hw = (v.hafs_word || '').trim();
        const vt = (v.variant_text || '').trim();
        const wordHtml = (hw && vt && hw !== vt)
          ? `<span class="qv-hafs">${escHtml(hw)}</span> - <span class="qv-var">${escHtml(vt)}</span>`
          : `<span class="qv-var">${escHtml(vt || hw)}</span>`;
        const srcTag = _variantSourceLabel(v.source);
        return `<button type="button" class="qv-item qv-item-btn" data-qkey="${escAttr(qKey)}" data-ayah="${ayahNum}" data-vidx="${idx}" aria-expanded="false">
          <div class="qv-item-head">
            <span>${wordHtml}</span>
            <span class="qv-badges">
              <span class="qv-rule">${v.rule_type === 'usul' ? 'أصول' : 'فرش'}</span>
              <span class="qv-source-tag${v.source === 'quran_foundation' ? ' is-qf' : ''}">${escHtml(srcTag)}</span>
            </span>
          </div>
          ${v.note ? `<div class="qv-note">${escHtml(v.note)}</div>` : ''}
        </button>`;
      }).join('')}
      ${hasQf ? '<div class="qv-attribution">المصدر: واجهة القراءات - مؤسسة القرآن (Quran Foundation)</div>' : ''}
    </div>`;
  }

function buildCountNotesMarkup(notesList) {
  if (!Array.isArray(notesList) || !notesList.length) return '';
  return `<div class="count-notes-wrap">
    ${notesList.map(n => `<span class="count-note-badge" title="${escAttr(n.note || '')}">عدّ الآي: ${escHtml(n.note || n.anchor_word || 'اختلاف عدّ الآي')}</span>`).join('')}
  </div>`;
}

function buildReciterSelectMarkup(q, audio) {
  const list = audio?.reciters || [];
  if (list.length <= 1) return '';
  return `<select class="reciter-select" data-qkey="${escAttr(q.key)}" aria-label="اختيار القارئ">
    ${list.map(r => `<option value="${escAttr(r.id)}"${r.id === audio.reciterId ? ' selected' : ''}>${escHtml(r.name)}</option>`).join('')}
  </select>`;
}

function buildQiraatLabel(q, audio, textState, hasQfVariants = false) {
  const timedBadge = audio?.mode === 'timed-surah'
    ? '<span class="tier-badge tier-timed" title="مقطع آية بآية من ملف السورة عبر توقيت الآيات">موقّت</span>'
    : '';
  return `<div class="qc-label">
    <span class="qc-dot" style="background:${escAttr(q.color || '#888')}"></span>
    <span class="qc-name">${escHtml(q.displayName || q.rawiName || q.key)}</span>
    <span class="qc-reciter" data-qkey="${escAttr(q.key)}">${escHtml(audio?.reciter || '')}</span>
    ${textTierBadge(q, textState, hasQfVariants)}
    <span class="timed-badge-slot" data-qkey="${escAttr(q.key)}">${timedBadge}</span>
  </div>`;
}

// ── load content ───────────────────────────────────────────────────────────────
async function loadContent() {
  if (!curSurah) { toast('اختر سورة أولاً'); return; }
  if (!selected.size) { toast('اختر قراءة واحدة على الأقل'); return; }

  const startEl = document.getElementById('r-start');
  const endEl   = document.getElementById('r-end');
  const max   = curSurah.numberOfAyahs;
  const startRaw = startEl.value.trim();
  const endRaw   = endEl.value.trim();
  const start = startRaw === '' ? 1 : Math.trunc(Number(startRaw));
  const end   = endRaw   === '' ? max : Math.trunc(Number(endRaw));
  if (!Number.isFinite(start) || !Number.isFinite(end) || start < 1 || end > max || start > end) {
    toast(`المدى يجب بين 1 و${max}`);
    return;
  }
  startEl.value = String(start);
  endEl.value = String(end);

  syncUrlState();
  document.getElementById('btn-go')?.classList.remove('is-dirty');
  abortPendingFetches();
  stopAll();
  const contentCtrl = new AbortController();
  contentAbortController = contentCtrl;
  document.getElementById('content').innerHTML = `${workspaceHeaderMarkup()}
    <div class="v-window" style="max-width:520px;margin:0 auto">
      <div class="v-titlebar"><span>تحميل البيانات</span><span class="mono">WAIT</span></div>
      <div class="loader"><div class="loader-ring"></div><div class="loader-txt">جاري تحميل القراءات...</div></div>
    </div>`;

  const ticket   = ++loadTicket;
  const chosen   = QIRAAT.filter(q => selected.has(q.key));
  const reqKeys  = Array.from(new Set(['hafs', ...chosen.map(q => q.key)]));
  const textData = {}, fallbackFlags = {}, fetchMeta = {}, variantsMap = {}, countNotesMap = {}, hasQfMap = {};
  resolvedAudioSources = {};

  try {
    const d = await getCachedJson(cache, {
      key: `backend:surah:v2:${curSurah.number}:${reqKeys.sort().join(',')}`,
      url: `/api/surah/${curSurah.number}?qiraat=${encodeURIComponent(reqKeys.join(','))}&compact=1`,
      ttlMs: EDITION_TTL,
      retries: 2,
      signal: contentCtrl.signal,
      shouldCache: (resp) => {
        if (!resp?.data) return false;
        if (resp?.meta?.qf_qiraat?.status === 'error') return false;
        return !Object.values(resp.data).some(entry => entry?.fetch_status === 'error');
      },
    });
    const sharedVariants = d?.meta?.shared_variants || {};
    if (d?.data) {
      const hafsAyahs = d.data.hafs?.ayahs || null;
      for (const key of reqKeys) {
        const entry = d.data[key];
        if (entry) {
          textData[key]      = entry.ayahs || (entry.uses_hafs_ayahs ? hafsAyahs : null);
          fallbackFlags[key] = Boolean(entry.fallback);
          fetchMeta[key]     = { status: entry.fetch_status || 'cached', error: entry.error || null };
          const mergedVars   = {};
          const ownVars      = entry.variants || {};
          const allAyahKeys  = new Set([...Object.keys(ownVars), ...Object.keys(sharedVariants)]);
          allAyahKeys.forEach(ak => {
            const list = [...(ownVars[ak] || []), ...(sharedVariants[ak] || [])];
            if (list.length) mergedVars[ak] = list;
          });
          variantsMap[key]   = mergedVars;
          countNotesMap[key] = entry.count_notes || {};
          hasQfMap[key]      = Boolean(entry.has_qf_variants);
        }
      }
    }
  } catch (err) {
    if (contentCtrl.signal.aborted || ticket !== loadTicket) return;
    console.error(err);
    document.getElementById('content').innerHTML = `${workspaceHeaderMarkup()}
      <div class="empty-state v-window">
        <div class="v-titlebar"><span>خطأ في الاتصال</span><span class="mono">ERR</span></div>
        <div class="v-window-body">
          <div class="empty-title">تعذّر تحميل النص من الخادم</div>
          <button type="button" class="v-btn v-btn-primary" data-action="retry-content">إعادة المحاولة</button>
        </div>
      </div>`;
    toast('تعذّر تحميل النص من الخادم');
    return;
  }

  if (contentCtrl.signal.aborted || ticket !== loadTicket) return;
  window._lastRenderArgs = { chosen, textData, fallbackFlags, fetchMeta, variantsMap, countNotesMap, hasQfMap, start, end };
  renderCurrentView(chosen, textData, start, end, buildDefaultAudioSources(chosen), fallbackFlags, fetchMeta, variantsMap, countNotesMap, hasQfMap);

  const audioCtrl = new AbortController();
  audioAbortController = audioCtrl;
  resolveAudioSources(chosen, curSurah.number, audioCtrl.signal)
    .then(sources => {
      if (audioCtrl.signal.aborted || ticket !== loadTicket) return;
      resolvedAudioSources = sources;
      hydrateAudioSlots(chosen, textData, start, end, sources);
    })
    .catch(err => {
      if (audioCtrl.signal.aborted || ticket !== loadTicket) return;
      console.warn('Audio hydration failed:', err);
      toast('تعذّر تجهيز بعض مصادر الصوت');
    });
}

function buildMushafRecitersBar(chosen, audioSources) {
  const rows = chosen
    .map(q => {
      const audio = audioSources[q.key];
      const sel = buildReciterSelectMarkup(q, audio);
      if (!sel) return '';
      return `<div class="mushaf-reciter-item">
        <span class="mushaf-reciter-lbl">${escHtml(q.rawiName || q.displayName || q.key)}:</span>
        ${sel}
      </div>`;
    })
    .filter(Boolean);
  return rows.length ? `<div class="mushaf-reciters-bar" aria-label="اختيار القراء">${rows.join('')}</div>` : '';
}

function hydrateAudioSlots(chosen, textData, start, end, audioSources) {
  const activeEl = document.activeElement;
  const focusedReciterQKey = activeEl?.classList?.contains('reciter-select') ? activeEl.dataset.qkey : null;
  const focusedInMushaf = Boolean(focusedReciterQKey && activeEl.closest('#mushaf-reciters-slot'));

  const mushafRecitersSlot = document.getElementById('mushaf-reciters-slot');
  if (mushafRecitersSlot) {
    mushafRecitersSlot.innerHTML = buildMushafRecitersBar(chosen, audioSources);
  }

  const suraSlot = document.getElementById('sura-audio-slot');
  if (suraSlot) {
    const surahModeQiraat = chosen.filter(q => audioSources[q.key]?.mode === 'surah');
    if (surahModeQiraat.length) {
      suraSlot.innerHTML = `<div class="sura-audio-list">${surahModeQiraat.map(q => {
        const audio = audioSources[q.key];
        return `<div class="sura-audio-item">
          <span class="sa-label">${escHtml(q.displayName || q.rawiName)} (${escHtml(audio.reciter)}):</span>
          ${playerHTML(`sura_${q.key}_${curSurah.number}`, audio.url, q.key, 0)}
        </div>`;
      }).join('')}</div>`;
    } else {
      suraSlot.innerHTML = '';
    }
  }

  chosen.forEach(q => {
    const audio = audioSources[q.key] || { mode: 'none', reciter: q.rawiName };
    document.querySelectorAll(`.qc-reciter[data-qkey="${q.key}"]`).forEach(el => {
      el.textContent = audio.reciter || '';
    });
    document.querySelectorAll(`.cmp-head-sub[data-qkey="${q.key}"]`).forEach(el => {
      el.textContent = audio.reciter || '';
    });
    document.querySelectorAll(`.timed-badge-slot[data-qkey="${q.key}"]`).forEach(el => {
      el.innerHTML = audio.mode === 'timed-surah'
        ? '<span class="tier-badge tier-timed" title="مقطع آية بآية من ملف السورة عبر توقيت الآيات">موقّت</span>'
        : '';
    });
    document.querySelectorAll(`.cmp-head .reciter-slot[data-qkey="${q.key}"]`).forEach(el => {
      el.innerHTML = buildReciterSelectMarkup(q, audio);
    });
    document.querySelectorAll(`.cmp-head-audio[data-qkey="${q.key}"]`).forEach(el => {
      el.innerHTML = audio.mode === 'surah'
        ? `<div style="margin-top:8px">${playerHTML(`cmp_sura_${q.key}_${curSurah.number}`, audio.url, q.key, 0)}</div>`
        : '';
    });

    for (let i = start; i <= end; i++) {
      const idx = i - 1;
      const ayahObj = textData[q.key]?.[idx] || {};
      const audioAyah = ayahObj.audio_ayah === undefined ? i : ayahObj.audio_ayah;
      const extraAyah = ayahObj.audio_ayah_extra || null;
      const prefix = activeTab === 'mushaf' ? 'm' : 'c';
      const pid = `${prefix}_${q.key}_${curSurah.number}_${i}`;
      const slot = document.querySelector(`.qa-audio-slot[data-pid="${pid}"]`);
      if (slot) {
        slot.innerHTML = buildAudioMarkup(audio, pid, q.key, audioAyah, extraAyah, i);
      }
    }
  });

  if (focusedReciterQKey) {
    const escKey = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
      ? CSS.escape(focusedReciterQKey)
      : focusedReciterQKey;
    const scope = focusedInMushaf
      ? document.getElementById('mushaf-reciters-slot')
      : document.querySelector(`.cmp-head .reciter-slot[data-qkey="${escKey}"]`);
    const nextSel = scope?.querySelector(`.reciter-select[data-qkey="${escKey}"]`);
    if (nextSel) nextSel.focus();
  }
}

function renderCurrentView(chosen, textData, start, end, audioSources, fallbackFlags, fetchMeta, variantsMap, countNotesMap, hasQfMap = {}) {
  if (activeTab === 'mushaf') {
    renderMushaf(chosen, textData, start, end, audioSources, fallbackFlags, fetchMeta, variantsMap, countNotesMap, hasQfMap);
  } else {
    renderCompare(chosen, textData, start, end, audioSources, fallbackFlags, fetchMeta, variantsMap, countNotesMap, hasQfMap);
  }
}

// ── mushaf view ────────────────────────────────────────────────────────────────
function renderMushaf(chosen, textData, start, end, audioSources, fallbackFlags, fetchMeta = {}, variantsMap = {}, countNotesMap = {}, hasQfMap = {}) {
  const showB = curSurah.number !== 9;
  const isF   = curSurah.number === 1;

  let h = `${workspaceHeaderMarkup()}<div class="mushaf-page">
    <div class="mushaf-hdr">
      ${showB && !isF ? '<span class="basmala" style="font-family:\'hafs18\',\'Amiri Quran\',\'Amiri\',serif">بِسۡمِ ٱللَّهِ ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ</span>' : ''}
      <div class="mushaf-sname">${escHtml(curSurah.name)}</div>
      <div class="mushaf-smeta">${escHtml(curSurah.englishName)} · ${curSurah.revelationType === 'Meccan' ? 'مكية' : 'مدنية'} · ${curSurah.numberOfAyahs} آية</div>
    </div>`;

  const surahModeQiraat = chosen.filter(q => audioSources[q.key]?.mode === 'surah');
  h += `<div id="mushaf-reciters-slot">${buildMushafRecitersBar(chosen, audioSources)}</div>`;
  h += `<div id="sura-audio-slot">`;
  if (surahModeQiraat.length) {
    h += `<div class="sura-audio-list">`;
    surahModeQiraat.forEach(q => {
      const audio = audioSources[q.key];
      h += `<div class="sura-audio-item">
        <span class="sa-label">${escHtml(q.displayName || q.rawiName)} (${escHtml(audio.reciter)}):</span>
        ${playerHTML(`sura_${q.key}_${curSurah.number}`, audio.url, q.key, 0)}
      </div>`;
    });
    h += `</div>`;
  }
  h += `</div>`;
  h += `<div class="mushaf-body">`;

  for (let i = start; i <= end; i++) {
    const idx     = i - 1;
    const hafsTxt = textData.hafs?.[idx]?.text || '';

    h += `<div class="ayah-block">
      <div class="ayah-master"><span>الآية</span><span class="ayah-badge">${i}</span></div>
      <div class="cards-row">`;

    chosen.forEach(q => {
      const ayahObj    = textData[q.key]?.[idx] || {};
      const txt        = ayahObj.text || '(النص غير متاح لهذه القراءة)';
      const skipDiff   = Boolean(ayahObj.skip_diff);
      const audioAyah  = ayahObj.audio_ayah === undefined ? i : ayahObj.audio_ayah;
      const extraAyah  = ayahObj.audio_ayah_extra || null;
      const audio      = audioSources[q.key] || { mode: 'none', reciter: q.rawiName };
      const pid        = `m_${q.key}_${curSurah.number}_${i}`;
      const isFallback = Boolean(fallbackFlags[q.key] || q.fallback);
      const textState  = fetchMeta[q.key] || { status: 'cached', error: null };
      const qFont      = q.fontFamily || "'Amiri Quran','Amiri',serif";
      const vList      = variantsMap[q.key]?.[String(i)] || [];
      const cNotes     = countNotesMap[q.key]?.[String(i)] || [];

      h += `<div class="q-card${isFallback ? ' is-fallback' : ''}">
        ${buildQiraatLabel(q, audio, textState, Boolean(hasQfMap[q.key]))}
        ${buildCountNotesMarkup(cNotes)}
        <div class="qc-text" style="font-family:${escAttr(qFont)}">${skipDiff ? escHtml(txt) : renderAyahTextWithDiff(txt, hafsTxt, q.key, vList, isFallback, i)}</div>
        ${buildVariantsMarkup(vList, q.key, i)}
        <div class="qa-audio-slot" data-pid="${escAttr(pid)}">${buildAudioMarkup(audio, pid, q.key, audioAyah, extraAyah, i)}</div>
      </div>`;
    });

    h += '</div></div>';
  }
  h += '</div></div>';
  document.getElementById('content').innerHTML = h;
}

// ── compare view ───────────────────────────────────────────────────────────────
function renderCompare(chosen, textData, start, end, audioSources, fallbackFlags, fetchMeta = {}, variantsMap = {}, countNotesMap = {}, hasQfMap = {}) {
  const cols = Math.min(chosen.length || 1, 3);
  let h = `${workspaceHeaderMarkup()}<div class="compare-grid" data-cols="${cols}" style="--cmp-cols:${cols}">`;

  chosen.forEach(q => {
    const audio      = audioSources[q.key] || { mode: 'none', reciter: q.rawiName };
    const isFallback = Boolean(fallbackFlags[q.key] || q.fallback);
    const textState  = fetchMeta[q.key] || { status: 'cached', error: null };
    const headAudio  = audio.mode === 'surah' ? playerHTML(`cmp_sura_${q.key}_${curSurah.number}`, audio.url, q.key, 0) : '';
    const qFont      = q.fontFamily || "'Amiri Quran','Amiri',serif";

    h += `<div class="cmp-col${isFallback ? ' is-fallback' : ''}">
      <div class="cmp-head">
        <div class="cmp-head-name">
          <span class="qc-dot" style="background:${escAttr(q.color)}"></span>
          ${escHtml(q.displayName || q.rawiName)}
          ${textTierBadge(q, textState, Boolean(hasQfMap[q.key]))}
        </div>
        <div class="cmp-head-sub" data-qkey="${escAttr(q.key)}">${escHtml(audio.reciter || '')}</div>
        <div class="reciter-slot" data-qkey="${escAttr(q.key)}">${buildReciterSelectMarkup(q, audio)}</div>
        <div class="cmp-head-audio" data-qkey="${escAttr(q.key)}">${headAudio ? `<div style="margin-top:8px">${headAudio}</div>` : ''}</div>
      </div>
      <div class="cmp-body">`;

    for (let i = start; i <= end; i++) {
      const idx       = i - 1;
      const ayahObj   = textData[q.key]?.[idx] || {};
      const txt       = ayahObj.text || '(النص غير متاح لهذه القراءة)';
      const skipDiff  = Boolean(ayahObj.skip_diff);
      const audioAyah = ayahObj.audio_ayah === undefined ? i : ayahObj.audio_ayah;
      const extraAyah = ayahObj.audio_ayah_extra || null;
      const hafsTxt   = textData.hafs?.[idx]?.text || '';
      const pid       = `c_${q.key}_${curSurah.number}_${i}`;
      const vList     = variantsMap[q.key]?.[String(i)] || [];
      const cNotes    = countNotesMap[q.key]?.[String(i)] || [];

      h += `<div class="cmp-ayah">
        <div class="cmp-num">${i}</div>
        <div style="flex:1;min-width:0">
          ${buildCountNotesMarkup(cNotes)}
          <div class="cmp-text" style="font-family:${escAttr(qFont)}">${skipDiff ? escHtml(txt) : renderAyahTextWithDiff(txt, hafsTxt, q.key, vList, isFallback, i)}</div>
          ${buildVariantsMarkup(vList, q.key, i)}
          <div class="qa-audio-slot" data-pid="${escAttr(pid)}">${buildAudioMarkup(audio, pid, q.key, audioAyah, extraAyah, i)}</div>
        </div>
      </div>`;
    }
    h += '</div></div>';
  });

  h += '</div>';
  document.getElementById('content').innerHTML = h;
}

// ── player HTML ────────────────────────────────────────────────────────────────
function playerHTML(pid, url, qKey = '', ayahNum = 0, extraUrl = null) {
  if (!url) return '<div class="audio-player disabled">لا يتوفر صوت مطابق لهذه القراءة عبر المصدر الحالي</div>';
  const extraAttr = extraUrl ? ` data-extra-url="${escAttr(extraUrl)}"` : '';
  return `<div class="audio-player" data-pid="${escAttr(pid)}" data-url="${escAttr(url)}"${extraAttr} data-qkey="${escAttr(qKey)}" data-ayah="${ayahNum}">
    <button type="button" class="play-btn" id="pbtn-${escAttr(pid)}">تشغيل</button>
    <div class="prog-track" id="ptrk-${escAttr(pid)}" role="slider" tabindex="0" aria-label="تقديم أو تأخير الصوت" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
      <div class="prog-rail"><div class="prog-bar" id="pbar-${escAttr(pid)}"></div></div>
    </div>
    <span class="time-lbl" id="ptim-${escAttr(pid)}">0:00</span>
  </div>`;
}

function playerHTMLTimed(pid, qKey, ayahNum, surahUrl, startMs, endMs) {
  return `<div class="audio-player" data-pid="${escAttr(pid)}" data-url="${escAttr(surahUrl)}" data-qkey="${escAttr(qKey)}" data-ayah="${ayahNum}" data-start-ms="${startMs}" data-end-ms="${endMs}">
    <button type="button" class="play-btn" id="pbtn-${escAttr(pid)}">تشغيل</button>
    <div class="prog-track" id="ptrk-${escAttr(pid)}" role="slider" tabindex="0" aria-label="تقديم أو تأخير الصوت" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
      <div class="prog-rail"><div class="prog-bar" id="pbar-${escAttr(pid)}"></div></div>
    </div>
    <span class="time-lbl" id="ptim-${escAttr(pid)}">0:00</span>
  </div>`;
}

// ── global event delegation + playback ─────────────────────────────────────────
document.addEventListener('change', (e) => {
  const sel = e.target.closest('.reciter-select');
  if (sel && sel.dataset.qkey) {
    onReciterChange(sel.dataset.qkey, sel.value);
  }
});

document.addEventListener('keydown', (e) => {
  const trk = e.target.closest('.prog-track');
  if (!trk) return;
  const player = trk.closest('.audio-player');
  const pid = player ? player.dataset.pid : '';
  const a = pid ? audios[pid] : null;
  if (!a || (a._isSharedTimed && a._activePid !== pid)) return;
  let handled = true;
  if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
    const delta = e.key === 'ArrowRight' ? 5 : -5;
    if (Number.isFinite(a._windowStartSec) && Number.isFinite(a._windowEndSec)) {
      a.currentTime = Math.max(a._windowStartSec, Math.min(a._windowEndSec, a.currentTime + delta));
    } else if (Number.isFinite(a.duration) && a.duration > 0) {
      a.currentTime = Math.max(0, Math.min(a.duration, a.currentTime + delta));
    }
  } else if (e.key === 'Home') {
    a.currentTime = Number.isFinite(a._windowStartSec) ? a._windowStartSec : 0;
  } else if (e.key === 'End') {
    if (Number.isFinite(a._windowEndSec)) a.currentTime = a._windowEndSec;
    else if (Number.isFinite(a.duration) && a.duration > 0) a.currentTime = a.duration;
  } else {
    handled = false;
  }
  if (handled) e.preventDefault();
});
document.addEventListener('click', (e) => {
  const surahBtn = e.target.closest('[data-surah]');
  if (surahBtn) {
    const n = Number(surahBtn.dataset.surah);
    if (n >= 1 && n <= 114) pickSurah(n);
    return;
  }

  const actionEl = e.target.closest('[data-action]');
  if (actionEl) {
    const act = actionEl.dataset.action;
    if (act === 'retry-surahs') { loadSurahs(); return; }
    if (act === 'retry-content') { loadContent(); return; }
  }

  const btn = e.target.closest('.play-btn');
  if (btn) {
    e.stopPropagation();
    const player = btn.closest('.audio-player');
    if (!player) return;
    const pid = player.dataset.pid;
    const url = player.dataset.url;
    const startMs = player.dataset.startMs !== undefined ? Number(player.dataset.startMs) : null;
    const endMs   = player.dataset.endMs   !== undefined ? Number(player.dataset.endMs)   : null;
    const qKey     = player.dataset.qkey || '';
    const ayah     = Number(player.dataset.ayah || 0);
    const extraUrl = player.dataset.extraUrl || null;
    togglePlay(pid, url, { startMs, endMs, qKey, ayah, extraUrl });
    return;
  }

  const trk = e.target.closest('.prog-track');
  if (trk) {
    const player = trk.closest('.audio-player');
    if (player) seek(player.dataset.pid, e, trk);
    return;
  }

  const closeBtn = e.target.closest('.qv-close-btn');
  if (closeBtn) {
    const insp = closeBtn.closest('.qv-inspector');
    if (insp) closeVariantInspector(insp, { restoreFocus: true });
    return;
  }

  const trigger = e.target.closest('.diff-word-btn, .qv-item-btn');
  if (trigger) {
    openVariantInspector(trigger);
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    const openInspectors = document.querySelectorAll('.qv-inspector');
    if (!openInspectors.length) return;
    const activeInsp = document.activeElement?.closest?.('.qv-inspector');
    const focusTarget = activeInsp || openInspectors[openInspectors.length - 1];
    openInspectors.forEach(insp => closeVariantInspector(insp, { restoreFocus: insp === focusTarget }));
  }
});

function _riwayaDisplayName(qKey) {
  const found = QIRAAT.find(q => q.key === qKey);
  return found ? (found.displayName || found.rawiName || qKey) : qKey;
}

function closeVariantInspector(inspEl, { restoreFocus = false } = {}) {
  if (!inspEl) return;
  const trigger = inspectorTriggers.get(inspEl);
  const host = inspEl.closest('.q-card, .cmp-ayah');
  if (host) {
    host.querySelectorAll('[aria-expanded="true"]').forEach(el => el.setAttribute('aria-expanded', 'false'));
  }
  inspEl.remove();
  if (restoreFocus && trigger && trigger.isConnected) {
    trigger.focus();
  }
}

async function fetchJunctureDetail(junctureId) {
  const key = String(junctureId);
  if (junctureDetailCache.has(key)) return junctureDetailCache.get(key);
  try {
    const data = await fetchJsonWithRetry(`/api/qiraat/juncture/${encodeURIComponent(key)}`, { retries: 1, timeoutMs: 10000 });
    if (data?.available) {
      junctureDetailCache.set(key, data);
    }
    return data;
  } catch {
    return null;
  }
}

function _renderInspectorBody(v, qKey, detail = null, isLoading = false) {
  const hw = (v.hafs_word || '').trim();
  const vt = (v.variant_text || '').trim();
  const ruleLabel = v.rule_type === 'usul' ? 'أصول القراءة' : 'فرش الحروف';
  const srcLabel = _variantSourceLabel(v.source);
  const shared = Array.isArray(v.shared_riwayat) && v.shared_riwayat.length
    ? v.shared_riwayat.map(k => _riwayaDisplayName(k)).join('، ')
    : '';
  const gram = (detail?.grammatical_form || v.grammatical_form || '').trim();
  const root = (detail?.root_letters || v.root_letters || '').trim();
  const explanation = (detail?.explanation || '').trim();
  const readings = Array.isArray(detail?.readings) && detail.readings.length
    ? detail.readings
    : (Array.isArray(v.other_readings) ? v.other_readings : []);

  return `<div class="qv-insp-reading">
      <div class="qv-insp-col">
        <span class="qv-insp-lbl">حفص</span>
        <span class="qv-insp-word">${escHtml(hw || '—')}</span>
      </div>
      <div class="qv-insp-col">
        <span class="qv-insp-lbl">${escHtml(_riwayaDisplayName(qKey))}</span>
        <span class="qv-insp-word is-alt">${escHtml(vt || hw || '—')}</span>
      </div>
    </div>
    <div class="qv-insp-chips">
      <span class="qv-rule">${escHtml(ruleLabel)}</span>
      <span class="qv-source-tag${v.source === 'quran_foundation' ? ' is-qf' : ''}">${escHtml(srcLabel)}</span>
      ${v.transliteration ? `<span class="qv-insp-chip">النطق: ${escHtml(v.transliteration)}</span>` : ''}
      ${gram ? `<span class="qv-insp-chip">الصيغة: ${escHtml(gram)}</span>` : ''}
      ${root ? `<span class="qv-insp-chip">الجذر: ${escHtml(root)}</span>` : ''}
    </div>
    ${v.translation ? `<div class="qv-insp-meta"><strong>المعنى:</strong> ${escHtml(v.translation)}</div>` : ''}
    ${shared ? `<div class="qv-insp-meta"><strong>وافقها في هذا الوجه:</strong> ${escHtml(shared)}</div>` : ''}
    ${v.note ? `<div class="qv-insp-explain">${escHtml(v.note)}</div>` : ''}
    ${isLoading ? '<div class="qv-insp-loading">جارٍ جلب التوجيه العلمي...</div>' : ''}
    ${explanation && !String(v.note || '').includes(explanation) ? `<div class="qv-insp-explain">${escHtml(explanation)}</div>` : ''}
    ${readings.length ? `<div class="qv-insp-others">
      <div class="qv-insp-lbl">وجوه القراءة في هذا الموضع:</div>
      ${readings.map(r => {
        const rNames = Array.isArray(r.riwayat) ? r.riwayat.map(k => _riwayaDisplayName(k)).join('، ') : '';
        return `<div class="qv-insp-other-row">
          <span class="qv-var">${escHtml(r.text || '')}</span>
          ${rNames ? `<span class="qv-note">${escHtml(rNames)}</span>` : ''}
          ${r.explanation ? `<div class="qv-note">${escHtml(r.explanation)}</div>` : ''}
        </div>`;
      }).join('')}
    </div>` : ''}
    ${v.source === 'quran_foundation' ? '<div class="qv-attribution">المصدر: واجهة القراءات - مؤسسة القرآن (Quran Foundation)</div>' : ''}`;
}

async function openVariantInspector(trigger) {
  const qKey = trigger.dataset.qkey || '';
  const ayah = trigger.dataset.ayah || '';
  const vIdx = Number(trigger.dataset.vidx);
  const v = window._lastRenderArgs?.variantsMap?.[qKey]?.[ayah]?.[vIdx];
  const host = trigger.closest('.q-card, .cmp-ayah');
  if (!v || !host) return;

  const existing = host.querySelector('.qv-inspector');
  const sameTarget = existing && existing.dataset.qkey === qKey && existing.dataset.ayah === ayah && existing.dataset.vidx === String(vIdx);
  if (existing) closeVariantInspector(existing);
  if (sameTarget) return;

  trigger.setAttribute('aria-expanded', 'true');
  const insp = document.createElement('div');
  insp.className = 'v-window qv-inspector';
  insp.dataset.qkey = qKey;
  insp.dataset.ayah = ayah;
  insp.dataset.vidx = String(vIdx);
  inspectorTriggers.set(insp, trigger);

  const needsDetail = v.source === 'quran_foundation' && Number.isInteger(Number(v.juncture_id)) && Number(v.juncture_id) > 0;
  insp.innerHTML = `<div class="v-titlebar">
      <span>تفاصيل وجه القراءة</span>
      <button type="button" class="v-btn qv-close-btn">إغلاق</button>
    </div>
    <div class="v-window-body qv-insp-body">${_renderInspectorBody(v, qKey, null, needsDetail)}</div>`;

  const variantsWrap = host.querySelector('.q-variants');
  if (variantsWrap) variantsWrap.after(insp);
  else host.appendChild(insp);

  if (needsDetail) {
    const detail = await fetchJunctureDetail(v.juncture_id);
    if (!insp.isConnected) return;
    const bodyEl = insp.querySelector('.qv-insp-body');
    if (bodyEl) {
      const matchedRd = Array.isArray(detail?.readings)
        ? detail.readings.find(r => r.id === v.reading_id)
        : null;
      const mergedDetail = detail?.available
        ? {
            explanation:      matchedRd?.explanation || detail.explanation || '',
            grammatical_form: matchedRd?.grammatical_form || '',
            root_letters:     matchedRd?.root_letters || '',
            readings:         detail.readings || [],
          }
        : null;
      bodyEl.innerHTML = _renderInspectorBody(v, qKey, mergedDetail, false);
    }
  }
}

function _playNextInSequence(qKey, ayah) {
  if (!autoPlayEnabled || !qKey || !ayah) return;
  const prefix = activeTab === 'mushaf' ? 'm' : 'c';
  const maxAyah = curSurah?.numberOfAyahs || ayah + 1;
  for (let nextAyah = ayah + 1; nextAyah <= maxAyah; nextAyah++) {
    const nextPid = `${prefix}_${qKey}_${curSurah.number}_${nextAyah}`;
    const nextPlayer = document.querySelector(`.audio-player[data-pid="${nextPid}"]`);
    if (nextPlayer) {
      const nextBtn = nextPlayer.querySelector('.play-btn');
      if (nextBtn) {
        nextBtn.click();
        return;
      }
    }
  }
}

function _shouldDeferToProxyError(a, err) {
  return !a._proxied && buildProxyAudioUrl(a._origUrl)
    && (a.error != null || err?.name === 'NotSupportedError');
}

function _restoreMainAudioUrl(a, rawUrl) {
  a._playingExtra = false;
  a._proxied = false;
  const mainUrl = normalizeAudioUrl(rawUrl);
  if (mainUrl) {
    a._origUrl = mainUrl;
    a.src = mainUrl;
    a._srcSet = true;
  }
}

async function togglePlay(pid, rawUrl, { startMs = null, endMs = null, qKey = '', ayah = 0, extraUrl = null } = {}) {
  const hasWindow = Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs;
  const startSec = hasWindow ? startMs / 1000 : null;
  const endSec   = hasWindow ? endMs   / 1000 : null;
  const cleanUrl = normalizeAudioUrl(rawUrl);
  const sharedKey = hasWindow && cleanUrl ? `${qKey}|${cleanUrl}` : null;

  let a = sharedKey ? timedSurahAudios[sharedKey] : audios[pid];

  Object.entries(audios).forEach(([k, other]) => {
    if (k !== pid && other && other !== a && !other.paused) {
      other.pause();
      setState(k, 'idle');
    }
  });

  if (a && a._isSharedTimed && a._activePid && a._activePid !== pid) {
    if (!a.paused) a.pause();
    setState(a._activePid, 'idle');
    resetBar(a._activePid);
  }

  if (!a) {
    a = new Audio();
    a._proxied = false;
    a._stopped = false;
    a._isSharedTimed = Boolean(sharedKey);
    a._activePid = pid;
    a._activeQKey = qKey;
    a._activeAyah = ayah;
    a._windowStartSec = startSec;
    a._windowEndSec = endSec;
    a._extraUrl = extraUrl ? normalizeAudioUrl(extraUrl) : null;
    a._playingExtra = false;
    if (sharedKey) timedSurahAudios[sharedKey] = a;
    audios[pid] = a;

    a.addEventListener('timeupdate', () => {
      if (a._stopped) return;
      const curPid = a._activePid;
      if (!curPid) return;
      updateBar(curPid, a);
      if (Number.isFinite(a._windowEndSec) && a.currentTime >= a._windowEndSec) {
        a.pause();
        a.currentTime = a._windowStartSec || 0;
        setState(curPid, 'idle');
        resetBar(curPid);
        _playNextInSequence(a._activeQKey, a._activeAyah);
      }
    });

    a.addEventListener('ended', () => {
      if (a._stopped) return;
      const curPid = a._activePid;
      const curQKey = a._activeQKey;
      const curAyah = a._activeAyah;
      if (a._isSharedTimed) {
        setState(curPid, 'idle');
        resetBar(curPid);
        _playNextInSequence(curQKey, curAyah);
        return;
      }
      if (a._extraUrl && !a._playingExtra) {
        a._playingExtra = true;
        a._proxied = false;
        a._origUrl = a._extraUrl;
        a.src = a._extraUrl;
        a.playbackRate = playbackSpeed;
        a.play().catch((err) => {
          if (a._stopped) return;
          if (_shouldDeferToProxyError(a, err)) return;
          _restoreMainAudioUrl(a, rawUrl);
          setState(curPid, 'idle');
          resetBar(curPid);
          if (err?.name !== 'AbortError') toast('تعذّر تشغيل الصوت');
        });
        return;
      }
      if (a._playingExtra) {
        _restoreMainAudioUrl(a, rawUrl);
      }
      setState(curPid, 'idle');
      resetBar(curPid);
      _playNextInSequence(curQKey, curAyah);
    });

    a.addEventListener('error', () => {
      if (a._stopped) return;
      const curPid = a._activePid;
      if (!a._proxied && a._origUrl) {
        const proxyUrl = buildProxyAudioUrl(a._origUrl);
        if (proxyUrl) {
          a._proxied = true;
          a.src = proxyUrl;
          a.playbackRate = playbackSpeed;
          const startProxy = () => {
            if (a._stopped) return;
            if (Number.isFinite(a._windowStartSec)) {
              try { a.currentTime = a._windowStartSec; } catch {}
            }
            a.play().then(() => {
              if (!a._stopped) setState(a._activePid, 'playing');
            }).catch(() => {
              if (!a._stopped) {
                if (a._playingExtra) _restoreMainAudioUrl(a, rawUrl);
                toast('ملف الصوت غير متاح');
                setState(a._activePid, 'idle');
              }
            });
          };
          if (Number.isFinite(a._windowStartSec)) {
            a.addEventListener('loadedmetadata', startProxy, { once: true });
            a.load();
          } else {
            startProxy();
          }
          return;
        }
      }
      if (a._playingExtra) {
        _restoreMainAudioUrl(a, rawUrl);
      } else {
        a._srcSet = false;
        a._proxied = false;
      }
      toast('ملف الصوت غير متاح أو هناك مشكلة في الاتصال');
      setState(curPid, 'idle');
    });
  } else {
    a._activePid = pid;
    a._activeQKey = qKey;
    a._activeAyah = ayah;
    a._windowStartSec = startSec;
    a._windowEndSec = endSec;
    audios[pid] = a;
  }

  if (!a._srcSet) {
    if (!cleanUrl) {
      toast('تعذّر تحميل الصوت');
      setState(pid, 'idle');
      return;
    }
    a._origUrl = cleanUrl;
    a.src = cleanUrl;
    a._srcSet = true;
  }

  a.playbackRate = playbackSpeed;

  if (a.paused) {
    setState(pid, 'loading');
    const seekToWindow = () => {
      if (Number.isFinite(a._windowStartSec)) {
        try {
          if (a.ended || a.currentTime < a._windowStartSec || a.currentTime >= a._windowEndSec) {
            a.currentTime = a._windowStartSec;
          }
        } catch {}
      }
    };
    if (Number.isFinite(a._windowStartSec) && a.readyState < 1) {
      a.addEventListener('loadedmetadata', seekToWindow, { once: true });
    } else {
      seekToWindow();
    }
    a.play().then(() => {
      if (!a._stopped && a._activePid === pid) setState(pid, 'playing');
    }).catch(err => {
      if (a._stopped) return;
      console.error('Audio play error:', err);
      if (_shouldDeferToProxyError(a, err)) return;
      if (a._activePid === pid) setState(pid, 'idle');
      if (err?.name !== 'AbortError') toast('تعذّر تشغيل الصوت');
    });
  } else {
    a.pause();
    setState(pid, 'idle');
  }
}

function setState(pid, state) {
  const btn = document.getElementById(`pbtn-${pid}`);
  if (!btn) return;
  btn.className = `play-btn${state === 'playing' ? ' is-playing' : state === 'loading' ? ' is-loading' : ''}`;
  btn.textContent = state === 'playing' ? 'إيقاف' : state === 'loading' ? 'جارٍ...' : 'تشغيل';
}

function updateBar(pid, a) {
  const bar = document.getElementById(`pbar-${pid}`);
  const tim = document.getElementById(`ptim-${pid}`);
  const trk = document.getElementById(`ptrk-${pid}`);
  if (!bar) return;

  if (Number.isFinite(a._windowStartSec) && Number.isFinite(a._windowEndSec)) {
    const winDur = Math.max(0.1, a._windowEndSec - a._windowStartSec);
    const elapsed = Math.max(0, a.currentTime - a._windowStartSec);
    const pct = Math.min(100, (elapsed / winDur) * 100);
    bar.style.width = `${pct}%`;
    if (trk) trk.setAttribute('aria-valuenow', String(Math.round(pct)));
    if (tim) tim.textContent = fmtTime(elapsed);
    return;
  }

  const pct = a.duration ? (a.currentTime / a.duration) * 100 : 0;
  bar.style.width = `${pct}%`;
  if (trk) trk.setAttribute('aria-valuenow', String(Math.round(pct)));
  if (tim) tim.textContent = fmtTime(a.currentTime);
}

function resetBar(pid) { updateBar(pid, { currentTime: 0, duration: 0 }); }

function seek(pid, e, el) {
  const a = audios[pid];
  if (!a || (a._isSharedTimed && a._activePid !== pid)) return;
  const r = el.getBoundingClientRect();
  if (!Number.isFinite(r.width) || r.width <= 0) return;
  const x = Math.max(0, Math.min(r.width, e.clientX - r.left));
  const ratio = x / r.width;

  if (Number.isFinite(a._windowStartSec) && Number.isFinite(a._windowEndSec)) {
    const winDur = a._windowEndSec - a._windowStartSec;
    a.currentTime = a._windowStartSec + ratio * winDur;
    return;
  }
  if (a.duration) a.currentTime = ratio * a.duration;
}

function stopAll() {
  const seen = new Set();
  [...Object.values(audios), ...Object.values(timedSurahAudios)].forEach(a => {
    if (!a || seen.has(a)) return;
    seen.add(a);
    a._stopped = true;
    a._origUrl = null;
    try {
      a.pause();
      a.removeAttribute('src');
      a.load();
      a._srcSet = false;
    } catch {}
  });
  audios = {};
  timedSurahAudios = {};
}

window.toggleSB = toggleSB;
window.toggleQiraatBar = toggleQiraatBar;
window.filterSurahs = filterSurahs;
window.pickSurah = pickSurah;
window.loadSurahs = loadSurahs;
window.loadContent = loadContent;
window.switchTab = switchTab;
window.applyPreset = applyPreset;
window.toggleDiffHighlight = toggleDiffHighlight;
  window.setAutoPlay = setAutoPlay;
  window.setPlaybackSpeed = setPlaybackSpeed;
  window.onReciterChange = onReciterChange;
})();
