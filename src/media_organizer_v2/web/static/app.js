(() => {
  'use strict';

  const PRESET_DESC = {
    cautious: 'Минимальные пороги: только очевидные дубли и сильный смаз. Максимум ручного контроля.',
    balanced: 'Лучший кадр в серии выбирается автоматически, а спорные серии ждут вашего быстрого подтверждения.',
    aggressive: 'Явный смаз, закрытые глаза и копии из мессенджеров в сериях сразу уходят в «Автоудаление».',
  };

  const UI_STATE_KEY = 'mo2_ui_state';
  const REVIEW_ORDER = ['series', 'bad', 'no_date', 'auto_trash', 'concat'];
  const REVIEW_LABELS = {
    series: 'Серии и дубли',
    bad: 'Неудачные кадры',
    no_date: 'Без даты',
    auto_trash: 'Автоудаление',
    concat: 'Склейка видео',
  };
  const PREVIEW_THUMB_KEY = 'mo2_preview_thumb_px';
  const PREVIEW_LIMIT_KEY = 'mo2_preview_limit';
  const PREVIEW_THUMB_MIN = 140;
  const PREVIEW_THUMB_MAX = 680;
  const PREVIEW_THUMB_DEFAULT = 340;
  const PREVIEW_HD_THRESHOLD = 380;
  const CMP_PREFS_KEY = 'mo2_cmp_prefs';

  function loadCmpPrefs() {
    try {
      const raw = localStorage.getItem(CMP_PREFS_KEY);
      if (raw) {
        const p = JSON.parse(raw);
        const z = Number(p.zoom);
        const zoom = Number.isFinite(z) ? Math.max(1.0, Math.min(6.0, z)) : 3.0;
        const faceMode = typeof p.faceMode === 'boolean' ? p.faceMode : true;
        return { zoom, faceMode };
      }
    } catch {}
    return { zoom: 3.0, faceMode: true };
  }

  function saveCmpPrefs() {
    try {
      localStorage.setItem(CMP_PREFS_KEY, JSON.stringify({
        zoom: state.cmpZoom,
        faceMode: state.cmpFaceMode,
      }));
    } catch {}
  }

  const _initCmpPrefs = loadCmpPrefs();

  function loadSavedThumbSize() {
    try {
      const raw = Number(localStorage.getItem(PREVIEW_THUMB_KEY));
      if (Number.isFinite(raw) && raw >= PREVIEW_THUMB_MIN && raw <= PREVIEW_THUMB_MAX) {
        return Math.round(raw);
      }
    } catch {}
    return PREVIEW_THUMB_DEFAULT;
  }

  function loadSavedPreviewLimit() {
    try {
      const raw = Number(localStorage.getItem(PREVIEW_LIMIT_KEY));
      if (raw === 20 || raw === 50 || raw === 100) return raw;
    } catch {}
    return 50;
  }

  const state = {
    view: 'start',
    reviewTab: 'series',
    foldersTab: 'months',
    visitedTabs: new Set(),
    taskRunning: false,
    pendingFolderSaves: new Map(),
    foldersMonths: [],
    config: null,
    session: null,
    pollTimer: null,
    // Series
    seriesGroups: [],
    seriesTotal: 0,
    seriesIndex: 0,
    seriesOnlyUnrev: false,
    zoomFaces: false,
    // Bad
    badIssue: '',
    badItems: [],
    badTotal: 0,
    badOffset: 0,
    badLastClickedIdx: -1,
    // No date & Auto trash
    noDateItems: [],
    noDateTotal: 0,
    noDateOffset: 0,
    autoTrashItems: [],
    autoTrashTotal: 0,
    autoTrashOffset: 0,
    // Folders apply preview
    previewScope: 'keep',
    previewTouchedIds: new Set(),
    previewLimit: loadSavedPreviewLimit(),
    previewMedia: 'all',
    previewTzOnly: false,
    previewMonth: '',
    previewQuery: '',
    previewOffset: 0,
    previewItems: [],
    previewTotal: 0,
    previewSelected: new Set(),
    previewLastCheckedIdx: -1,
    previewThumbSize: loadSavedThumbSize(),
    previewSearchTimer: 0,
    // Lightbox
    hoveredFile: null,
    lbCurrentFile: null,
    lbList: null,
    lbIdx: -1,
    lbOnChange: null,
    // Video concat
    concatGroups: [],
    unassignedVideos: [],
    manualVideoPick: new Set(),
    concatPickRestored: false,
    concatShowAll: false,
    // Split 2-Photo Compare
    cmpOpen: false,
    cmpIdxA: 0,
    cmpIdxB: 1,
    cmpZoom: _initCmpPrefs.zoom,
    cmpPanX: 0,
    cmpPanY: 0,
    cmpFaceMode: _initCmpPrefs.faceMode,
    cmpRaf: 0,
  };

  const $ = (id) => document.getElementById(id);

  function esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function pluralRu(n, forms) {
    const val = Math.abs(Math.trunc(Number(n || 0)));
    const m100 = val % 100;
    const m10 = val % 10;
    if (m100 >= 11 && m100 <= 14) return forms[2];
    if (m10 === 1) return forms[0];
    if (m10 >= 2 && m10 <= 4) return forms[1];
    return forms[2];
  }

  const _RESERVED_WIN = new Set([
    'CON', 'PRN', 'AUX', 'NUL',
    'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
    'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9',
  ]);
  function sanitizeComponent(name) {
    let s = String(name || '').replace(/[<>:"/\\|?*\x00-\x1f]/g, ' ').replace(/\s+/g, ' ').replace(/^[ .]+|[ .]+$/g, '');
    if (!s) return '_';
    const stem = s.split('.')[0].toUpperCase();
    if (_RESERVED_WIN.has(stem)) s = '_' + s;
    return s;
  }

  const _NON_BROWSER_IMG_EXTS = new Set([
    '.heic', '.heif', '.tif', '.tiff',
    '.cr2', '.cr3', '.nef', '.arw', '.dng', '.raf', '.orf', '.rw2',
  ]);
  function viewImageUrl(path) {
    const s = String(path || '');
    const dot = s.lastIndexOf('.');
    const ext = dot >= 0 ? s.slice(dot).toLowerCase() : '';
    if (_NON_BROWSER_IMG_EXTS.has(ext)) {
      return `/api/preview-image?path=${encodeURIComponent(s)}&max_size=2560`;
    }
    return mediaUrl(s);
  }

  function isBrokenItem(it) {
    if (!it) return false;
    if (Number(it.size) === 0 && !it.is_companion) return true;
    const iss = Array.isArray(it.issues) ? it.issues : [];
    return iss.includes('broken');
  }

  function brokenStubHtml(label = 'Повреждён') {
    return `<div class="broken-thumb-stub"><span>⚠</span><span>${esc(label)}</span></div>`;
  }

  function handleThumbErr(imgEl) {
    const wrap = imgEl.parentElement;
    if (!wrap) return;
    imgEl.remove();
    const stub = document.createElement('div');
    stub.className = 'broken-thumb-stub';
    stub.innerHTML = '<span>⚠</span><span>Нет превью</span>';
    wrap.appendChild(stub);
  }
  window.__mo2ThumbErr = handleThumbErr;

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b < 1024) return `${b} Б`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(0)} КБ`;
    if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} МБ`;
    return `${(b / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
  }

  function fmtEta(sec) {
    if (sec == null) return '';
    if (sec < 60) return `осталось ~${sec} с`;
    return `осталось ~${Math.floor(sec / 60)} м ${sec % 60} с`;
  }

  function fmtElapsed(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const mm = String(m).padStart(2, '0');
    const rr = String(r).padStart(2, '0');
    return h > 0 ? `${h}:${mm}:${rr}` : `${mm}:${rr}`;
  }

  function applyTheme(theme) {
    const valid = theme === 'gray' || theme === 'light' ? theme : 'dark';
    document.documentElement.dataset.theme = valid;
    try { localStorage.setItem('mo2_theme', valid); } catch {}
    document.querySelectorAll('[data-theme-pick]').forEach((b) => {
      b.classList.toggle('active', b.dataset.themePick === valid);
    });
  }

  let _hideTooltipFn = () => {};
  function hideTooltip() { _hideTooltipFn(); }

  function initTooltips() {
    const tipEl = $('app-tooltip');
    let timer = 0;
    let activeTarget = null;

    function hide() {
      clearTimeout(timer);
      activeTarget = null;
      if (tipEl) tipEl.classList.add('hidden');
    }
    _hideTooltipFn = hide;

    function show(target) {
      if (!tipEl) return;
      const text = target.getAttribute('data-tip');
      if (!text) return;
      if (!$('confirm-modal').classList.contains('hidden') || state.cmpOpen || !$('lightbox').classList.contains('hidden')) {
        return;
      }
      tipEl.textContent = text;
      tipEl.classList.remove('hidden');
      const rect = target.getBoundingClientRect();
      const tw = tipEl.offsetWidth || 220;
      const th = tipEl.offsetHeight || 36;
      let top = rect.bottom + 8;
      if (top + th > window.innerHeight - 10) {
        top = Math.max(8, rect.top - th - 8);
      }
      let left = rect.left + rect.width / 2 - tw / 2;
      left = Math.max(8, Math.min(window.innerWidth - tw - 8, left));
      tipEl.style.top = `${top}px`;
      tipEl.style.left = `${left}px`;
    }

    document.addEventListener('pointerover', (ev) => {
      const target = ev.target.closest('[data-tip]');
      if (!target || target === activeTarget) return;
      hide();
      activeTarget = target;
      timer = setTimeout(() => show(target), 380);
    });
    document.addEventListener('pointerout', (ev) => {
      if (!activeTarget) return;
      const related = ev.relatedTarget;
      if (!related || !activeTarget.contains(related)) hide();
    });
    document.addEventListener('pointerdown', hide, true);
    document.addEventListener('click', hide, true);
    document.addEventListener('scroll', hide, true);
    document.addEventListener('focusin', (ev) => {
      const target = ev.target.closest('[data-tip]');
      if (target && typeof target.matches === 'function' && target.matches(':focus-visible')) {
        show(target);
      }
    });
    document.addEventListener('focusout', hide);
    window.addEventListener('blur', hide);
  }

  function baseName(p) {
    const s = String(p || '');
    const idx = Math.max(s.lastIndexOf('\\'), s.lastIndexOf('/'));
    return idx >= 0 ? s.slice(idx + 1) : s;
  }

  function thumbUrl(path, isVideo, size = 480) {
    const s = Number(size) && Number(size) !== 480 ? `&size=${Math.round(Number(size))}` : '';
    return `/api/thumb?path=${encodeURIComponent(path)}&is_video=${isVideo ? 'true' : 'false'}${s}`;
  }

  function cropUrl(path, bbox) {
    const b = Array.isArray(bbox) && bbox.length === 4 ? `&bbox=${encodeURIComponent(bbox.join(','))}` : '';
    return `/api/face-crop?path=${encodeURIComponent(path)}${b}`;
  }

  function mediaUrl(path) {
    return `/api/media?path=${encodeURIComponent(path)}`;
  }

  function toast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add('hidden'), 2600);
  }

  function fmtDurShort(sec) {
    if (sec == null || !(Number(sec) > 0)) return '';
    const s = Math.max(0, Math.round(Number(sec)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    return h > 0
      ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
      : `${m}:${String(r).padStart(2, '0')}`;
  }

  function tzBadgeHtml(it, variant = 'inline') {
    if (!it || !it.tz_differs) return '';
    const timesNote = (it.tz_local_hm && it.tz_home_hm)
      ? ` (${it.tz_local_hm} местное · дома ${it.tz_home_hm})`
      : '';
    const tip = `Снято в поясе ${it.tz_offset} (текущий: ${it.tz_home_offset})${timesNote}. Переименование сохраняет местное время съёмки, а нумерация NNN — реальную хронологию.`;
    if (variant === 'corner') {
      return `<span class="preview-tz-badge" data-tip="${esc(tip)}">🌍 ${esc(it.tz_diff_label)}</span>`;
    }
    if (variant === 'meta') {
      return `<span class="m-badge tz" data-tip="${esc(tip)}">🌍 ${esc(it.tz_diff_label)}</span>`;
    }
    return `<span class="inline-tz-pill" data-tip="${esc(tip)}">🌍 ${esc(it.tz_diff_label)}</span>`;
  }

  function videoOverlayHtml(isVideo, durationSec, concatCount = 0) {
    if (!isVideo) return '';
    const durStr = fmtDurShort(durationSec);
    const durPart = durStr ? ` · ${durStr}` : '';
    const label = concatCount
      ? `🎬 СКЛЕЙКА (${concatCount} кл.)${durPart}`
      : `🎬 ВИДЕО${durPart}`;
    return `<span class="video-play-overlay" aria-hidden="true">▶</span><span class="video-badge">${label}</span>`;
  }

  function persistUiState() {
    if (!state.session) return;
    try {
      const payload = {
        uiVer: 3,
        session_id: state.session.session_id,
        view: state.view,
        reviewTab: state.reviewTab,
        seriesIndex: state.seriesIndex,
        badIssue: state.badIssue,
        badOffset: state.badOffset,
        noDateOffset: state.noDateOffset,
        autoTrashOffset: state.autoTrashOffset,
        visitedTabs: Array.from(state.visitedTabs),
        foldersTab: state.foldersTab,
        previewScope: state.previewScope,
        previewMedia: state.previewMedia,
        previewTzOnly: state.previewTzOnly,
        previewMonth: state.previewMonth,
        previewQuery: state.previewQuery,
        previewOffset: state.previewOffset,
        previewTouchedIds: Array.from(state.previewTouchedIds),
        manualVideoPick: Array.from(state.manualVideoPick),
        concatManualTitle: ($('concat-manual-title') && $('concat-manual-title').value) || '',
      };
      localStorage.setItem(UI_STATE_KEY, JSON.stringify(payload));
    } catch {}
  }

  function flushPendingFolderSaves() {
    if (!state.session || !state.pendingFolderSaves.size) return;
    const sid = state.session.session_id;
    state.pendingFolderSaves.forEach((payload, mk) => {
      try {
        fetch(`/api/session/${sid}/folders`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-MO2-Client': '1' },
          body: JSON.stringify({ month_key: mk, ...payload }),
          keepalive: true,
        }).catch(() => {});
      } catch {}
    });
    state.pendingFolderSaves.clear();
  }

  function getTabCount(tab) {
    const c = (state.session && state.session.summary && state.session.summary.counts) || {};
    if (tab === 'series') return c.series_groups || 0;
    if (tab === 'bad') return c.bad || 0;
    if (tab === 'no_date') return c.no_date || 0;
    if (tab === 'auto_trash') return c.auto_trash || 0;
    if (tab === 'concat') return c.concat_groups || 0;
    return 0;
  }

  function getPendingReviewTabs() {
    const c = (state.session && state.session.summary && state.session.summary.counts) || {};
    const pending = [];
    for (const tab of REVIEW_ORDER) {
      const cnt = getTabCount(tab);
      if (cnt <= 0) continue;
      if (tab === 'series') {
        const rev = c.series_reviewed || 0;
        if (!state.visitedTabs.has('series') || rev < cnt) pending.push(tab);
      } else if (!state.visitedTabs.has(tab)) {
        pending.push(tab);
      }
    }
    return pending;
  }

  function updateReviewTabIndicators() {
    if (!state.session) return;
    const nonEmpty = REVIEW_ORDER.filter((t) => getTabCount(t) > 0);
    const pending = new Set(getPendingReviewTabs());
    const doneCount = nonEmpty.length - pending.size;

    document.querySelectorAll('.subtab[data-tab]').forEach((btn) => {
      const t = btn.dataset.tab;
      const cnt = getTabCount(t);
      btn.classList.toggle('tab-done', cnt > 0 && !pending.has(t));
      btn.classList.toggle('tab-pending', cnt > 0 && pending.has(t));
    });

    const progEl = $('review-steps-progress');
    if (progEl) {
      progEl.textContent = nonEmpty.length
        ? `Разделы: ${doneCount} из ${nonEmpty.length}`
        : 'Все разделы пусты';
    }

    const nextBtn = $('btn-review-next-step');
    if (nextBtn) {
      const nextPending = REVIEW_ORDER.find((t) => pending.has(t) && t !== state.reviewTab);
      if (nextPending) {
        nextBtn.textContent = `Далее: ${REVIEW_LABELS[nextPending]} →`;
        nextBtn.dataset.targetTab = nextPending;
      } else if (pending.has(state.reviewTab)) {
        nextBtn.textContent = 'Завершите этот раздел';
        nextBtn.dataset.targetTab = state.reviewTab;
      } else {
        nextBtn.textContent = 'Всё пройдено → Папки';
        nextBtn.dataset.targetTab = '__folders__';
      }
    }
  }

  let _confirmCancelFn = null;
  function confirmDialog(title, text, opts = {}) {
    hideTooltip();
    return new Promise((resolve) => {
      const okBtn = $('modal-ok');
      const cancelBtn = $('modal-cancel');
      const okDefaultText = 'Подтвердить';
      const cancelDefaultText = 'Отмена';
      const okDefaultClass = 'btn danger';
      $('modal-title').textContent = title;
      $('modal-text').textContent = text;
      okBtn.textContent = opts.okText || okDefaultText;
      cancelBtn.textContent = opts.cancelText || cancelDefaultText;
      okBtn.className = opts.okClass || okDefaultClass;
      $('confirm-modal').classList.remove('hidden');
      const cleanup = (val) => {
        $('confirm-modal').classList.add('hidden');
        okBtn.textContent = okDefaultText;
        cancelBtn.textContent = cancelDefaultText;
        okBtn.className = okDefaultClass;
        okBtn.onclick = null;
        cancelBtn.onclick = null;
        _confirmCancelFn = null;
        resolve(val);
      };
      _confirmCancelFn = () => cleanup(opts.escValue !== undefined ? opts.escValue : false);
      okBtn.onclick = () => cleanup(true);
      cancelBtn.onclick = () => cleanup(false);
    });
  }

  async function api(url, opts = {}) {
    const mergedHeaders = { ...(opts.headers || {}), 'X-MO2-Client': '1' };
    const r = await fetch(url, { ...opts, headers: mergedHeaders });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      const error = new Error(data.detail || data.error || `HTTP ${r.status}`);
      error.concatToken = data.concat_token;
      throw error;
    }
    return data;
  }

  // ==================== NAVIGATION ====================

  async function tryGoFolders(skipCheck = false) {
    if (!skipCheck && state.session && state.session.status !== 'applied') {
      const pending = getPendingReviewTabs();
      if (pending.length) {
        const names = pending.map((t) => `«${REVIEW_LABELS[t]}»`).join(', ');
        const proceed = await confirmDialog(
          'Есть непросмотренные разделы',
          `Вы ещё не прошли: ${names}. Рекомендуется заглянуть в каждый раздел, чтобы не пропустить лишние кадры или склейки видео.`,
          {
            cancelText: `Перейти: ${REVIEW_LABELS[pending[0]]}`,
            okText: 'Всё равно к папкам',
            okClass: 'btn primary',
            escValue: null,
          }
        );
        if (proceed === null) return;
        if (!proceed) {
          switchView('review');
          switchReviewTab(pending[0]);
          return;
        }
      }
    }
    switchView('folders');
  }

  function switchView(view) {
    state.view = view;
    document.querySelectorAll('.step-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.view === view);
    });
    document.querySelectorAll('.view').forEach((s) => {
      s.classList.toggle('active', s.id === `view-${view}`);
    });
    if (view === 'review' && state.session) {
      state.visitedTabs.add(state.reviewTab);
      updateReviewTabIndicators();
      loadReviewTab(state.reviewTab);
    }
    if (view === 'folders' && state.session) {
      switchFoldersTab(state.foldersTab, false);
      loadFolders();
    }
    if (view === 'history') loadRuns();
    persistUiState();
  }

  function switchReviewTab(tab) {
    if (!tab) return;
    state.reviewTab = tab;
    state.visitedTabs.add(tab);
    document.querySelectorAll('.subtab[data-tab]').forEach((b) => {
      b.classList.toggle('active', b.dataset.tab === tab);
    });
    document.querySelectorAll('#view-review .tab-pane').forEach((p) => {
      p.classList.toggle('active', p.id === `tab-${tab}`);
    });
    updateReviewTabIndicators();
    persistUiState();
    if (state.session) loadReviewTab(tab);
  }

  function loadReviewTab(tab) {
    if (tab === 'series') loadSeries();
    else if (tab === 'bad') loadBadItems(state.badOffset);
    else if (tab === 'no_date') loadNoDateItems(state.noDateOffset);
    else if (tab === 'auto_trash') loadAutoTrashItems(state.autoTrashOffset);
    else if (tab === 'concat') loadConcat();
  }

  // ==================== CONFIG & START ====================

  function renderTimezoneOptions(tzData, currentTz) {
    const sel = $('cfg-tz');
    if (!sel) return;
    const popular = (tzData && Array.isArray(tzData.popular)) ? tzData.popular : [];
    const all = (tzData && Array.isArray(tzData.all)) ? tzData.all : [];
    const known = new Set([...popular.map((z) => z.id), ...all.map((z) => z.id)]);

    const parts = [];
    if (currentTz && !known.has(currentTz)) {
      parts.push(`<option value="${esc(currentTz)}">${esc(currentTz)} (текущий)</option>`);
    }
    if (popular.length) {
      parts.push(
        `<optgroup label="Популярные (Россия и СНГ)">` +
          popular.map((z) => `<option value="${esc(z.id)}">${esc(z.label)}</option>`).join('') +
        `</optgroup>`
      );
    }
    if (all.length) {
      parts.push(
        `<optgroup label="Все часовые пояса (IANA)">` +
          all.map((z) => `<option value="${esc(z.id)}">${esc(z.label)}</option>`).join('') +
        `</optgroup>`
      );
    }
    if (!parts.length) {
      const fallback = currentTz || 'Asia/Irkutsk';
      parts.push(`<option value="${esc(fallback)}">${esc(fallback)}</option>`);
    }
    sel.innerHTML = parts.join('');
    sel.value = currentTz || 'Asia/Irkutsk';
    if (!sel.value && sel.options.length) sel.selectedIndex = 0;
  }

  async function loadConfig() {
    const data = await api('/api/config');
    state.config = data.config;
    $('cfg-sources').value = (state.config.sources || []).join('\n');
    $('cfg-archive').value = state.config.archive_root || '';
    $('cfg-trash').value = state.config.trash_root || '';
    renderTimezoneOptions(data.timezones, state.config.timezone || 'Asia/Irkutsk');
    $('cfg-skip-recent').value = state.config.skip_recent_seconds ?? 300;
    setPresetUI(state.config.auto_cull_mode || 'balanced');

    const d = data.diagnostics || {};
    const items = [
      ['HEIC', d.pillow_heif],
      ['Лица (MediaPipe)', d.mediapipe && d.face_models],
      ['FFmpeg', d.ffmpeg],
      [(!d.ffprobe && d.ffmpeg) ? 'FFprobe (через FFmpeg)' : 'FFprobe', Boolean(d.ffprobe || d.ffmpeg)],
      ['ExifTool', d.exiftool],
    ];
    const srcStatus = Array.isArray(d.sources_status) ? d.sources_status : [];
    const missingSrcs = srcStatus.filter((s) => !s.exists).map((s) => s.path);
    let pathNote = '';
    if (missingSrcs.length) {
      pathNote += `<div class="diag-path-note warn-text">⚠ Не найдены папки входящих: ${esc(missingSrcs.join(', '))}</div>`;
    }
    if (d.archive_exists === false) {
      pathNote += `<div class="diag-path-note muted">ℹ Папка архива пока не существует — будет создана при переносе.</div>`;
    }
    $('diag-badges').innerHTML =
      items.map(([lbl, ok]) => `<span class="diag-badge ${ok ? 'ok' : 'miss'}">${ok ? '✓' : '⚠'} ${lbl}</span>`).join('') +
      pathNote;
  }

  function setPresetUI(mode) {
    document.querySelectorAll('#preset-group .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.mode === mode);
    });
    $('preset-desc').textContent = PRESET_DESC[mode] || '';
  }

  function collectConfig() {
    const activePreset = document.querySelector('#preset-group .seg-btn.active');
    return {
      sources: $('cfg-sources').value.split('\n').map((s) => s.trim()).filter(Boolean),
      archive_root: $('cfg-archive').value.trim(),
      trash_root: $('cfg-trash').value.trim(),
      timezone: $('cfg-tz').value.trim() || 'Asia/Irkutsk',
      auto_cull_mode: activePreset ? activePreset.dataset.mode : 'balanced',
      skip_recent_seconds: Number($('cfg-skip-recent').value || 0),
      ...(state.config && state.config.data_dir ? { data_dir: state.config.data_dir } : {}),
    };
  }

  async function saveConfig() {
    const fb = $('cfg-feedback');
    try {
      const payload = collectConfig();
      const res = await api('/api/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      state.config = res.config;
      fb.className = 'feedback ok';
      fb.textContent = '✓ Настройки сохранены';
      return true;
    } catch (e) {
      fb.className = 'feedback err';
      fb.textContent = `Ошибка: ${e.message}`;
      return false;
    }
  }

  function updateSummaryUI(summary) {
    if (!summary || !summary.counts) return;
    const c = summary.counts;
    const b = summary.bytes || {};
    $('summary-empty').classList.add('hidden');
    $('summary-cards').classList.remove('hidden');
    $('summary-cta').classList.remove('hidden');

    const keepTotal = c.effective_keep ?? c.keep ?? 0;
    const keepPhotos = c.effective_keep_photos ?? 0;
    const keepVideos = c.effective_keep_videos ?? 0;
    $('sum-keep').textContent = `${keepTotal} · ${fmtBytes(b.effective_keep || 0)}`;
    if ($('sum-keep-sub')) {
      const concatSub = c.concat_approved
        ? ` · ${c.concat_approved} ${pluralRu(c.concat_approved, ['склейка', 'склейки', 'склеек'])}`
        : '';
      $('sum-keep-sub').textContent = `📷 ${keepPhotos} фото (${fmtBytes(b.effective_keep_photos || 0)}) · 🎬 ${keepVideos} видео (${fmtBytes(b.effective_keep_videos || 0)})${concatSub}`;
    }

    if ($('sum-total')) {
      $('sum-total').textContent = `${c.total || 0} · ${fmtBytes(b.total || 0)}`;
    }
    if ($('sum-total-sub')) {
      $('sum-total-sub').textContent = `📷 ${c.total_photos || 0} фото (${fmtBytes(b.total_photos || 0)}) · 🎬 ${c.total_videos || 0} видео (${fmtBytes(b.total_videos || 0)})`;
    }

    $('sum-series').textContent = c.series_groups || 0;
    if ($('sum-series-sub')) {
      const sf = c.series_files ?? c.series ?? 0;
      const rev = c.series_reviewed || 0;
      $('sum-series-sub').textContent = c.series_groups
        ? `${sf} ${pluralRu(sf, ['кадр', 'кадра', 'кадров'])} · проверено ${rev}/${c.series_groups}`
        : 'похожих кадров нет';
    }

    $('sum-bad').textContent = c.bad || 0;
    if ($('sum-bad-sub')) {
      $('sum-bad-sub').textContent = c.bad ? fmtBytes(b.bad || 0) : 'чисто';
    }

    $('sum-nodate').textContent = c.no_date || 0;
    if ($('sum-nodate-sub')) {
      $('sum-nodate-sub').textContent = c.no_date ? 'требуют дату' : 'у всех есть дата';
    }

    $('sum-autotrash').textContent = c.auto_trash || 0;
    if ($('sum-autotrash-sub')) {
      $('sum-autotrash-sub').textContent = c.auto_trash ? fmtBytes(b.auto_trash || 0) : 'дублей нет';
    }

    $('sum-concat').textContent = c.concat_groups || 0;
    if ($('sum-concat-sub')) {
      const cc = c.concat_clips_total || 0;
      const ca = c.concat_approved || 0;
      $('sum-concat-sub').textContent = c.concat_groups
        ? `${cc} ${pluralRu(cc, ['клип', 'клипа', 'клипов'])} · утверждено ${ca}`
        : 'парных видео нет';
    }

    $('sum-freed').textContent = fmtBytes(b.effective_trash || 0);
    if ($('sum-freed-sub')) {
      const tr = c.effective_trash || 0;
      $('sum-freed-sub').textContent = tr
        ? `${tr} ${pluralRu(tr, ['файл', 'файла', 'файлов'])} (📷 ${c.effective_trash_photos || 0} · 🎬 ${c.effective_trash_videos || 0})`
        : 'корзина пуста';
    }

    $('cnt-series').textContent = c.series_groups || 0;
    $('cnt-bad').textContent = c.bad || 0;
    $('cnt-no_date').textContent = c.no_date || 0;
    $('cnt-auto_trash').textContent = c.auto_trash || 0;
    $('cnt-concat').textContent = c.concat_groups || 0;
    $('nav-review-cnt').textContent = (c.series_groups || 0) + (c.bad || 0) + (c.no_date || 0);
    const concatNote = c.concat_approved ? ` · Склеек: ${c.concat_approved}` : '';
    $('review-mini-sum').textContent = `В архив: ${keepTotal}${concatNote} · В корзину: ${c.effective_trash || 0} (${fmtBytes(b.effective_trash || 0)})`;
    updateReviewTabIndicators();
  }

  function restoreUiStateForSession(session) {
    if (!session || session.status === 'applied') return false;
    let saved = null;
    try {
      const raw = localStorage.getItem(UI_STATE_KEY);
      if (raw) saved = JSON.parse(raw);
    } catch {
      return false;
    }
    if (!saved || saved.session_id !== session.session_id) return false;

    state.visitedTabs = new Set(Array.isArray(saved.visitedTabs) ? saved.visitedTabs : []);
    if (REVIEW_ORDER.includes(saved.reviewTab)) state.reviewTab = saved.reviewTab;
    state.seriesIndex = Math.max(0, Number(saved.seriesIndex || 0));
    state.badIssue = String(saved.badIssue || '');
    state.badOffset = Math.max(0, Number(saved.badOffset || 0));
    state.noDateOffset = Math.max(0, Number(saved.noDateOffset || 0));
    state.autoTrashOffset = Math.max(0, Number(saved.autoTrashOffset || 0));
    state.foldersTab = saved.foldersTab === 'preview' ? 'preview' : 'months';
    const hasUiV3 = Number(saved.uiVer || 0) >= 3;
    state.previewScope = (hasUiV3 && ['keep', 'all', 'trash'].includes(saved.previewScope)) ? saved.previewScope : 'keep';
    state.previewTouchedIds = new Set(
      Array.isArray(saved.previewTouchedIds) ? saved.previewTouchedIds.map((x) => Number(x)).filter(Number.isFinite) : [],
    );
    state.previewMedia = ['all', 'photo', 'video'].includes(saved.previewMedia) ? saved.previewMedia : 'all';
    state.previewTzOnly = Boolean(saved.previewTzOnly);
    state.previewMonth = String(saved.previewMonth || '');
    state.previewQuery = String(saved.previewQuery || '');
    state.previewOffset = Math.max(0, Number(saved.previewOffset || 0));
    if (Array.isArray(saved.manualVideoPick)) {
      state.manualVideoPick = new Set(saved.manualVideoPick.map((x) => Number(x)));
      state.concatPickRestored = state.manualVideoPick.size > 0;
    }
    if ($('concat-manual-title') && saved.concatManualTitle) {
      $('concat-manual-title').value = String(saved.concatManualTitle);
    }
    if ($('preview-search')) $('preview-search').value = state.previewQuery;

    document.querySelectorAll('#bad-filters .pill').forEach((p) => {
      p.classList.toggle('active', p.dataset.issue === state.badIssue);
    });
    document.querySelectorAll('#preview-scope-pills .pill').forEach((p) => {
      p.classList.toggle('active', p.dataset.pscope === state.previewScope);
    });
    document.querySelectorAll('#preview-media-pills .pill').forEach((p) => {
      p.classList.toggle('active', p.dataset.pmedia === state.previewMedia);
    });
    if ($('btn-preview-tz-only')) $('btn-preview-tz-only').classList.toggle('active', state.previewTzOnly);
    document.querySelectorAll('.subtab[data-tab]').forEach((b) => {
      b.classList.toggle('active', b.dataset.tab === state.reviewTab);
    });
    document.querySelectorAll('#view-review .tab-pane').forEach((p) => {
      p.classList.toggle('active', p.id === `tab-${state.reviewTab}`);
    });
    document.querySelectorAll('[data-ftab]').forEach((b) => {
      b.classList.toggle('active', b.dataset.ftab === state.foldersTab);
    });
    if ($('ftab-months')) $('ftab-months').classList.toggle('active', state.foldersTab === 'months');
    if ($('ftab-preview')) $('ftab-preview').classList.toggle('active', state.foldersTab === 'preview');

    updateReviewTabIndicators();
    const targetView = ['start', 'review', 'folders', 'history'].includes(saved.view) ? saved.view : 'start';
    if (targetView !== 'start') {
      switchView(targetView);
      toast('Восстановлено состояние разбора');
    }
    return true;
  }

  async function loadLatestSession(restore = false) {
    const data = await api('/api/session/latest');
    state.session = data.session;
    if (state.session) {
      updateSummaryUI(state.session.summary);
      if (restore) restoreUiStateForSession(state.session);
    }
  }

  // ==================== TASK POLLING ====================

  function renderSubProgress(wrapId, barId, detailId, subPct, subDetail) {
    const wrap = $(wrapId);
    const bar = $(barId);
    const det = $(detailId);
    if (!wrap || !bar || !det) return;
    if (subPct == null && !subDetail) {
      wrap.classList.add('hidden');
      return;
    }
    wrap.classList.remove('hidden');
    if (subPct != null) {
      bar.classList.remove('indeterminate');
      bar.style.width = `${Math.max(0, Math.min(100, subPct))}%`;
      det.textContent = `${Math.round(subPct)}% · ${subDetail || ''}`;
    } else {
      bar.classList.add('indeterminate');
      det.textContent = subDetail || 'Обработка...';
    }
  }

  async function pollTask() {
    try {
      const t = await api('/api/task');
      const statusDot = $('global-status');
      const banner = $('global-task-banner');
      const kindRu = { scan: 'Сканирование', apply: 'Перенос и склейка', undo: 'Откат' }[t.kind] || t.kind;

      if (t.running) {
        state.taskRunning = true;
        statusDot.classList.add('busy');
        statusDot.textContent = `${kindRu}: ${t.done}/${t.total || '?'} (${fmtElapsed(t.elapsed_sec)})`;
        $('btn-scan').disabled = true;
        $('btn-cancel-task').classList.remove('hidden');
        banner.classList.remove('hidden');

        const pct = t.phase_pct ?? (t.total > 0 ? Math.min(100, Math.round((t.done / t.total) * 100)) : 0);
        const barIndet = t.total === 0;
        const stageLabel = t.stage_total > 1
          ? `[${t.stage_idx}/${t.stage_total}] ${t.stage_name}`
          : (t.stage_name || kindRu);
        const videoStage = t.kind === 'apply' && t.video_total && t.done >= t.move_total;
        const etaStr = t.kind !== 'apply' ? fmtEta(t.eta_sec) : t.eta_sec
          ? `до конца этапа ≈ ${fmtElapsed(t.eta_sec)} · около ${new Date(Date.now() + t.eta_sec * 1000).toLocaleTimeString('ru-RU')}`
          : 'Оцениваю время этапа…';
        const progressText = t.kind !== 'apply' ? `${t.done} / ${t.total} (${pct}%)`
          : videoStage
            ? `${pct}% по длительности · обработано групп ${t.done - t.move_total} из ${t.video_total} · перенос файлов ${t.move_total} из ${t.move_total}`
            : `Обработано файлов ${t.done} из ${t.move_total} (${pct}%)${t.video_total ? ' · далее склеек ' + t.video_total : ''}`;
        const idleNote = t.idle_sec >= 8 && !t.sub_detail ? ` · обработка файла (${t.idle_sec} с)...` : '';

        // Global banner (always visible)
        $('gb-title').textContent = `${kindRu}: ${stageLabel}`;
        $('gb-elapsed').textContent = `прошло ${fmtElapsed(t.elapsed_sec)}`;
        $('gb-eta').textContent = etaStr;
        $('gb-bar').classList.toggle('indeterminate', barIndet);
        if (!barIndet) $('gb-bar').style.width = `${pct}%`;
        $('gb-counter').textContent = t.total > 0 ? progressText + idleNote : `Выполняется...${idleNote}`;
        $('gb-current').textContent = t.current || '';
        $('gb-log').textContent = (t.logs || []).join('\n');
        $('gb-log').scrollTop = $('gb-log').scrollHeight;
        renderSubProgress('gb-sub-wrap', 'gb-sub-bar', 'gb-sub-detail', t.sub_pct, t.sub_detail);

        if (t.kind === 'scan') {
          $('task-panel').classList.remove('hidden');
          $('task-stage').textContent = stageLabel;
          $('task-eta').textContent = `прошло ${fmtElapsed(t.elapsed_sec)}${etaStr ? ' · ' + etaStr : ''}`;
          $('task-bar').classList.toggle('indeterminate', barIndet);
          if (!barIndet) $('task-bar').style.width = `${pct}%`;
          $('task-counter').textContent = `${t.done} / ${t.total} (${pct}%)`;
          $('task-current').textContent = t.current || '';
          $('task-log').textContent = (t.logs || []).join('\n');
          $('task-log').scrollTop = $('task-log').scrollHeight;
          renderSubProgress('task-sub-wrap', 'task-sub-bar', 'task-sub-detail', t.sub_pct, t.sub_detail);
        } else if (t.kind === 'apply') {
          $('apply-progress').classList.remove('hidden');
          $('apply-stage').textContent = `${stageLabel} · прошло ${fmtElapsed(t.elapsed_sec)} · ${etaStr}`;
          $('apply-bar').style.width = `${pct}%`;
          $('apply-counter').textContent = t.total ? progressText : 'Подготовка плана…';
          $('apply-current').textContent = t.current || '';
          renderSubProgress('apply-sub-wrap', 'apply-sub-bar', 'apply-sub-detail', t.sub_pct, t.sub_detail);
        } else if (t.kind === 'undo') {
          $('undo-progress').classList.remove('hidden');
          $('undo-stage').textContent = `${stageLabel} · прошло ${fmtElapsed(t.elapsed_sec)}`;
          $('undo-bar').style.width = `${pct}%`;
          $('undo-counter').textContent = `${t.done} / ${t.total} (${pct}%)`;
          renderSubProgress('undo-sub-wrap', 'undo-sub-bar', 'undo-sub-detail', t.sub_pct, t.sub_detail);
        }
        return true;
      }

      state.taskRunning = false;
      statusDot.classList.remove('busy');
      statusDot.textContent = 'Готов';
      $('btn-scan').disabled = false;
      $('btn-cancel-task').classList.add('hidden');
      banner.classList.add('hidden');

      if (state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        if (t.status === 'done') {
          if (t.kind === 'scan') {
            $('task-bar').classList.remove('indeterminate');
            $('task-bar').style.width = '100%';
            $('task-stage').textContent = `Сканирование завершено за ${fmtElapsed(t.elapsed_sec)}!`;
            renderSubProgress('task-sub-wrap', 'task-sub-bar', 'task-sub-detail', null, '');
            await loadLatestSession();
            toast('Скан готов! Можно переходить к разбору.');
          } else if (t.kind === 'apply') {
            $('apply-bar').style.width = '100%';
            renderSubProgress('apply-sub-wrap', 'apply-sub-bar', 'apply-sub-detail', null, '');
            $('apply-progress').classList.add('hidden');
            const r = t.result || {};
            const mNote = r.merged_groups ? `, склеено видео: ${r.merged_groups}` : '';
            const fNote = r.failed ? ` · ⚠ ОШИБОК: ${r.failed}` : '';
            toast(`Готово: в архив ${r.moved || 0}${mNote}, в корзину ${r.trashed || 0}${fNote}`);
            await loadLatestSession();
            switchView('history');
          } else if (t.kind === 'undo') {
            $('undo-bar').style.width = '100%';
            renderSubProgress('undo-sub-wrap', 'undo-sub-bar', 'undo-sub-detail', null, '');
            $('undo-progress').classList.add('hidden');
            const r = t.result || {};
            const fNote = r.failed ? ` · ⚠ ошибок: ${r.failed}` : '';
            toast(`Откат завершён: возвращено ${r.reverted || 0}${fNote}`);
            await loadLatestSession();
            await loadRuns();
          }
        } else if (t.status === 'cancelled') {
          $('apply-progress').classList.add('hidden');
          $('undo-progress').classList.add('hidden');
          $('task-stage').textContent = 'Отменено пользователем';
          toast('Задача отменена');
          if (t.kind === 'apply') {
            await loadLatestSession();
            switchView('history');
          }
        } else if (t.status === 'failed') {
          $('apply-progress').classList.add('hidden');
          $('undo-progress').classList.add('hidden');
          toast(`Ошибка: ${t.error}`);
        }
      }
      return false;
    } catch {
      return false;
    }
  }

  function startPolling() {
    if (state.pollTimer) return;
    pollTask();
    state.pollTimer = setInterval(pollTask, 450);
  }

  // ==================== SERIES TRIAGE ====================

  async function loadSeries() {
    if (!state.session) return;
    const sid = state.session.session_id;
    const allGroups = [];
    let offset = 0;
    let total = 0;
    const pageLimit = 200;
    do {
      const data = await api(`/api/session/${sid}/series?offset=${offset}&limit=${pageLimit}`);
      const batch = data.groups || [];
      total = Number(data.total || 0);
      allGroups.push(...batch);
      offset += batch.length;
      if (!batch.length) break;
    } while (offset < total);
    state.seriesGroups = allGroups;
    state.seriesTotal = total || allGroups.length;
    if (state.seriesIndex >= state.seriesGroups.length) state.seriesIndex = 0;
    renderCurrentSeries();
  }

  function _visibleSeriesIndices() {
    const out = [];
    for (let i = 0; i < state.seriesGroups.length; i++) {
      if (!state.seriesOnlyUnrev || !state.seriesGroups[i].reviewed) out.push(i);
    }
    return out;
  }

  function renderCurrentSeries() {
    const stage = $('series-stage');
    const strip = $('series-strip');
    const groups = state.seriesGroups;
    const onlyBtn = $('btn-series-only-unrev');
    if (onlyBtn) onlyBtn.classList.toggle('active-mode', state.seriesOnlyUnrev);

    if (!groups.length) {
      $('series-pos').textContent = 'Серий нет';
      $('series-rem').textContent = '';
      $('series-progress-bar').style.width = '100%';
      stage.innerHTML = '<div class="empty-state">Визуальных дублей и серий не найдено 🎉</div>';
      strip.innerHTML = '';
      return;
    }

    const revCount = groups.filter((x) => x.reviewed).length;
    const remCount = groups.length - revCount;
    const visIdx = _visibleSeriesIndices();
    if (state.seriesOnlyUnrev && !visIdx.length) {
      $('series-pos').textContent = 'Все разобраны';
      $('series-rem').textContent = `0 из ${groups.length}`;
      $('series-progress-bar').style.width = '100%';
      stage.innerHTML = '<div class="empty-state">Все серии уже разобраны ✓ Нажмите «Только неразобранные», чтобы показать все.</div>';
      strip.innerHTML = '';
      return;
    }
    if (state.seriesOnlyUnrev && !visIdx.includes(state.seriesIndex)) {
      state.seriesIndex = visIdx[0];
    }
    const g = groups[state.seriesIndex];
    $('series-pos').textContent = `Серия ${state.seriesIndex + 1} из ${state.seriesTotal || groups.length}`;
    $('series-rem').textContent = remCount > 0 ? `осталось разобрать: ${remCount}` : 'все просмотрены ✓';
    $('series-progress-bar').style.width = `${Math.round((revCount / groups.length) * 100)}%`;

    stage.innerHTML = g.files
      .map((f, idx) => {
        const isKeep = f.effective_action === 'keep';
        const imgSrc = thumbUrl(f.path, f.is_video, 1080);
        const badges = [];
        if (f.width && f.height) badges.push(`<span class="m-badge">${f.width}×${f.height}</span>`);
        badges.push(`<span class="m-badge">${fmtBytes(f.size)}</span>`);
        if (f.face_count > 0) {
          badges.push(`<span class="m-badge">Лиц: ${f.face_count}</span>`);
          if (f.face_sharpness != null) {
            const cls = f.face_sharpness >= 180 ? 'good' : f.face_sharpness < 80 ? 'bad' : '';
            badges.push(`<span class="m-badge ${cls}">Резкость лица: ${Math.round(f.face_sharpness)}</span>`);
          }
          badges.push(
            f.eyes_closed
              ? '<span class="m-badge bad">⚠ Глаза закрыты</span>'
              : '<span class="m-badge good">Глаза открыты</span>'
          );
          if (f.smile) badges.push('<span class="m-badge good">😊 Улыбка</span>');
        } else if (f.sharpness != null) {
          badges.push(`<span class="m-badge">Резкость: ${Math.round(f.sharpness)}</span>`);
        }
        if (f.blur_kind === 'motion') badges.push('<span class="m-badge bad">⚠ Смаз</span>');
        else if (f.blur_kind === 'defocus') badges.push('<span class="m-badge warn">Расфокус</span>');
        if (f.tz_differs) badges.push(tzBadgeHtml(f, 'meta'));

        return `
          <div class="series-card ${isKeep ? 'keep' : 'trash'}" data-idx="${idx}" data-item-id="${f.item_id}">
            <div class="series-img-wrap" data-open-cmp="${idx}" data-tip="Кликните, чтобы открыть сравнение 2 фото с синхронным зумом по глазам (Z)">
              <img src="${imgSrc}" alt="${esc(baseName(f.path))}" loading="eager">
              ${videoOverlayHtml(f.is_video, f.duration_sec)}
              <span class="card-hotkey">${idx + 1}</span>
              <span class="card-verdict">${isKeep ? '👑 Оставить' : '🗑 В корзину'}</span>
            </div>
            <div class="series-meta">
              <div class="series-fname">${esc(baseName(f.path))}</div>
              <div class="badge-row">${badges.join('')}</div>
              <div class="muted small">${esc(f.reason)}</div>
              <div class="series-card-btns">
                <button type="button" class="btn sm ${isKeep ? 'success' : 'secondary'}" data-pick-only="${idx}" data-tip="Оставить только этот кадр, остальные в серии отправить в корзину (клавиша ${idx + 1})">Только этот</button>
                <button type="button" class="btn sm ${isKeep ? 'danger' : 'secondary'}" data-toggle-one="${idx}" data-tip="Переключить статус только этого кадра (Shift+${idx + 1})">${isKeep ? 'В корзину' : 'Оставить'}</button>
              </div>
            </div>
          </div>
        `;
      })
      .join('');

    stage.querySelectorAll('.series-card').forEach((card) => {
      const idx = Number(card.dataset.idx);
      const f = g.files[idx];
      card.addEventListener('mouseenter', () => { state.hoveredFile = f; });
      card.querySelector('[data-open-cmp]').addEventListener('click', () => {
        if (g.files.length >= 2) {
          const other = idx === 0 ? 1 : 0;
          openCompare(other, idx);
        } else {
          openLightbox(f);
        }
      });
      card.querySelector('[data-pick-only]').addEventListener('click', () => pickSeriesWinner(idx));
      card.querySelector('[data-toggle-one]').addEventListener('click', () => toggleSeriesItem(idx));
    });

    strip.innerHTML = visIdx
      .map((i) => {
        const grp = groups[i];
        return `<button type="button" class="strip-dot ${grp.reviewed ? 'reviewed' : ''} ${i === state.seriesIndex ? 'current' : ''}" data-goto="${i}">${i + 1}</button>`;
      })
      .join('');
    strip.querySelectorAll('.strip-dot').forEach((b) => {
      b.addEventListener('click', () => {
        state.seriesIndex = Number(b.dataset.goto);
        persistUiState();
        renderCurrentSeries();
      });
    });
  }

  async function saveDecisions(decisions) {
    if (!state.session || !decisions.length) return;
    const res = await api(`/api/session/${state.session.session_id}/decisions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decisions }),
    });
    state.session.summary = res.summary;
    updateSummaryUI(res.summary);
  }

  async function pickSeriesWinner(idx) {
    const g = state.seriesGroups[state.seriesIndex];
    if (!g || idx < 0 || idx >= g.files.length) return;
    const decs = g.files.map((f, i) => {
      const action = i === idx ? 'keep' : 'trash';
      f.user_action = action;
      f.effective_action = action;
      return { item_id: f.item_id, action };
    });
    g.reviewed = true;
    await saveDecisions(decs);
    renderCurrentSeries();
  }

  async function toggleSeriesItem(idx) {
    const g = state.seriesGroups[state.seriesIndex];
    if (!g || idx < 0 || idx >= g.files.length) return;
    const f = g.files[idx];
    const next = f.effective_action === 'keep' ? 'trash' : 'keep';
    f.user_action = next;
    f.effective_action = next;
    g.reviewed = true;
    await saveDecisions([{ item_id: f.item_id, action: next }]);
    renderCurrentSeries();
  }

  async function approveCurrentSeriesAndNext() {
    const g = state.seriesGroups[state.seriesIndex];
    if (!g) return;
    const decs = g.files.map((f) => {
      f.user_action = f.effective_action;
      return { item_id: f.item_id, action: f.effective_action };
    });
    g.reviewed = true;
    await saveDecisions(decs);
    if (state.seriesIndex < state.seriesGroups.length - 1) {
      state.seriesIndex++;
      persistUiState();
      renderCurrentSeries();
    } else {
      toast('Все серии просмотрены!');
      renderCurrentSeries();
    }
  }

  async function setAllInSeries(action) {
    const g = state.seriesGroups[state.seriesIndex];
    if (!g) return;
    const decs = g.files.map((f) => {
      f.user_action = action;
      f.effective_action = action;
      return { item_id: f.item_id, action };
    });
    g.reviewed = true;
    await saveDecisions(decs);
    renderCurrentSeries();
  }

  // ==================== BAD SHOTS GRID (IN-PLACE UPDATES) ====================

  async function loadBadItems(offset = 0) {
    if (!state.session) return;
    state.badOffset = offset;
    persistUiState();
    const issueQ = state.badIssue ? `&issue=${encodeURIComponent(state.badIssue)}` : '';
    const data = await api(`/api/session/${state.session.session_id}/items?bucket=bad${issueQ}&offset=${offset}&limit=120`);
    state.badItems = data.items || [];
    state.badTotal = data.total || 0;
    state.badLastClickedIdx = -1;
    renderBadGrid();
  }

  function renderBadGrid() {
    const grid = $('bad-grid');
    if (!state.badItems.length) {
      grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">В этом фильтре неудачных кадров нет.</div>';
      $('bad-pager').innerHTML = '';
      return;
    }
    grid.innerHTML = state.badItems
      .map((it, i) => {
        const isKeep = it.effective_action === 'keep';
        const thumbHtml = isBrokenItem(it)
          ? brokenStubHtml('Повреждён')
          : `<img class="tile-img" loading="lazy" src="${thumbUrl(it.path, it.is_video, 720)}" onerror="window.__mo2ThumbErr(this)" alt="">`;
        return `
          <div class="grid-tile ${isKeep ? 'keep' : 'trash'} ${it.is_video ? 'is-video' : ''} ${it.tz_differs ? 'tz-diff' : ''}" data-idx="${i}" data-item-id="${it.item_id}">
            <div class="tile-img-wrap">
              ${thumbHtml}
              ${videoOverlayHtml(it.is_video, it.duration_sec)}
              ${tzBadgeHtml(it, 'corner')}
              <span class="tile-verdict">${isKeep ? '✓ Оставить' : '🗑 В корзину'}</span>
            </div>
            <div class="tile-body">
              <div class="tile-name" title="${esc(it.path)}">${it.is_video ? '<span class="inline-video-pill">ВИДЕО</span>' : ''}${esc(baseName(it.path))}</div>
              <div class="tile-reason">${esc(it.reason)}</div>
            </div>
          </div>
        `;
      })
      .join('');

    grid.querySelectorAll('.grid-tile').forEach((tile) => {
      const idx = Number(tile.dataset.idx);
      tile.addEventListener('mouseenter', () => { state.hoveredFile = state.badItems[idx]; });
      tile.addEventListener('click', (ev) => handleBadTileClick(idx, ev));
      tile.addEventListener('dblclick', (ev) => {
        ev.stopPropagation();
        openLightbox(state.badItems[idx], state.badItems, idx, (i, nextAct) => {
          const el = $('bad-grid').querySelector(`.grid-tile[data-idx="${i}"]`);
          if (el) updateTileInPlace(el, nextAct);
        });
      });
    });

    renderPager('bad-pager-top', state.badTotal, state.badOffset, 120, loadBadItems);
    renderPager('bad-pager', state.badTotal, state.badOffset, 120, loadBadItems);
  }

  function updateTileInPlace(tileEl, action) {
    const isKeep = action === 'keep';
    tileEl.classList.toggle('keep', isKeep);
    tileEl.classList.toggle('trash', !isKeep);
    const badge = tileEl.querySelector('.tile-verdict');
    if (badge) badge.textContent = isKeep ? '✓ Оставить' : '🗑 В корзину';
  }

  async function handleBadTileClick(idx, ev) {
    const item = state.badItems[idx];
    const targetAction = item.effective_action === 'keep' ? 'trash' : 'keep';
    const indices = [];
    if (ev.shiftKey && state.badLastClickedIdx >= 0) {
      const a = Math.min(state.badLastClickedIdx, idx);
      const b = Math.max(state.badLastClickedIdx, idx);
      for (let i = a; i <= b; i++) indices.push(i);
    } else {
      indices.push(idx);
    }
    state.badLastClickedIdx = idx;

    const decs = [];
    for (const i of indices) {
      state.badItems[i].user_action = targetAction;
      state.badItems[i].effective_action = targetAction;
      const el = $('bad-grid').querySelector(`.grid-tile[data-idx="${i}"]`);
      if (el) updateTileInPlace(el, targetAction);
      decs.push({ item_id: state.badItems[i].item_id, action: targetAction });
    }
    await saveDecisions(decs);
  }

  async function bulkBadFilter(action) {
    if (!state.badItems.length) return;
    const decs = state.badItems.map((it, i) => {
      it.user_action = action;
      it.effective_action = action;
      const el = $('bad-grid').querySelector(`.grid-tile[data-idx="${i}"]`);
      if (el) updateTileInPlace(el, action);
      return { item_id: it.item_id, action };
    });
    await saveDecisions(decs);
    toast(action === 'keep' ? 'Все в фильтре оставлены' : 'Все в фильтре отправлены в корзину');
  }

  // ==================== NO DATE & AUTO TRASH ====================

  async function loadNoDateItems(offset = 0) {
    if (!state.session) return;
    state.noDateOffset = offset;
    persistUiState();
    const data = await api(`/api/session/${state.session.session_id}/items?bucket=no_date&offset=${offset}&limit=80`);
    state.noDateItems = data.items || [];
    state.noDateTotal = data.total || 0;
    const root = $('nodate-list');
    const allHintsBtn = $('btn-nodate-apply-all-hints');
    const hintsCount = state.noDateItems.filter((it) => it.suggested_date && it.user_date_override !== it.suggested_date).length;
    if (allHintsBtn) {
      allHintsBtn.classList.toggle('hidden', hintsCount === 0);
      allHintsBtn.textContent = `📅 Подставить всем (${hintsCount})`;
    }
    if (!state.noDateItems.length) {
      root.innerHTML = '<div class="empty-state">Файлов без даты нет.</div>';
      $('nodate-pager-top').innerHTML = '';
      $('nodate-pager').innerHTML = '';
      return;
    }
    root.innerHTML = state.noDateItems
      .map((it, i) => {
        const isKeep = it.effective_action === 'keep';
        const hintBtn = it.suggested_date
          ? `<button type="button" class="btn secondary sm" data-use-hint="${i}">📅 ${esc(it.suggested_date)} (соседи)</button>`
          : '';
        const thumbHtml = isBrokenItem(it)
          ? brokenStubHtml('Битый')
          : `<img class="list-thumb" loading="lazy" src="${thumbUrl(it.path, it.is_video)}" onerror="window.__mo2ThumbErr(this)" alt="">`;
        return `
          <div class="list-row ${isKeep ? 'keep' : 'trash'} ${it.is_video ? 'is-video' : ''}" data-idx="${i}">
            <div class="list-thumb-wrap" data-lb="${i}">
              ${thumbHtml}
              ${it.is_video && !isBrokenItem(it) ? '<span class="video-play-overlay mini" aria-hidden="true">▶</span>' : ''}
            </div>
            <div class="list-info">
              <div class="list-title">${it.is_video ? `<span class="inline-video-pill">🎬 ВИДЕО${fmtDurShort(it.duration_sec) ? ` · ${fmtDurShort(it.duration_sec)}` : ''}</span>` : ''}${tzBadgeHtml(it)}${esc(baseName(it.path))}</div>
              <div class="list-sub" title="${esc(it.path)}">${esc(baseName(it.path))} · ${fmtBytes(it.size)}</div>
            </div>
            <div class="list-actions">
              ${hintBtn}
              <input type="date" value="${esc(it.user_date_override || '')}" data-date="${i}" style="width:145px;">
              <button type="button" class="btn sm ${isKeep ? 'danger' : 'success'}" data-toggle="${i}">${isKeep ? '🗑 В корзину' : '✓ Оставить'}</button>
            </div>
          </div>
        `;
      })
      .join('');

    root.querySelectorAll('.list-row').forEach((row) => {
      const idx = Number(row.dataset.idx);
      const it = state.noDateItems[idx];
      row.querySelector('[data-lb]').addEventListener('click', () =>
        openLightbox(it, state.noDateItems, idx, (i, nextAct) => {
          const r = root.querySelector(`.list-row[data-idx="${i}"]`);
          const b = r && r.querySelector(`[data-toggle="${i}"]`);
          if (r) {
            r.classList.toggle('keep', nextAct === 'keep');
            r.classList.toggle('trash', nextAct !== 'keep');
          }
          if (b) {
            b.className = `btn sm ${nextAct === 'keep' ? 'danger' : 'success'}`;
            b.textContent = nextAct === 'keep' ? '🗑 В корзину' : '✓ Оставить';
          }
        })
      );
      const hintEl = row.querySelector('[data-use-hint]');
      if (hintEl) {
        hintEl.addEventListener('click', async () => {
          it.user_date_override = it.suggested_date;
          it.user_action = 'keep';
          it.effective_action = 'keep';
          row.querySelector(`[data-date="${idx}"]`).value = it.suggested_date;
          row.classList.add('keep');
          row.classList.remove('trash');
          await saveDecisions([{ item_id: it.item_id, action: 'keep', date_override: it.suggested_date }]);
          toast(`Установлена дата ${it.suggested_date}`);
        });
      }
      row.querySelector(`[data-date="${idx}"]`).addEventListener('change', async (ev) => {
        const val = ev.target.value || null;
        it.user_date_override = val;
        await saveDecisions([{ item_id: it.item_id, date_override: val }]);
      });
      row.querySelector(`[data-toggle="${idx}"]`).addEventListener('click', async (ev) => {
        const next = it.effective_action === 'keep' ? 'trash' : 'keep';
        it.user_action = next;
        it.effective_action = next;
        row.classList.toggle('keep', next === 'keep');
        row.classList.toggle('trash', next !== 'keep');
        ev.target.className = `btn sm ${next === 'keep' ? 'danger' : 'success'}`;
        ev.target.textContent = next === 'keep' ? '🗑 В корзину' : '✓ Оставить';
        await saveDecisions([{ item_id: it.item_id, action: next }]);
      });
    });

    renderPager('nodate-pager-top', state.noDateTotal, state.noDateOffset, 80, loadNoDateItems);
    renderPager('nodate-pager', state.noDateTotal, state.noDateOffset, 80, loadNoDateItems);
  }

  async function loadAutoTrashItems(offset = 0) {
    if (!state.session) return;
    state.autoTrashOffset = offset;
    persistUiState();
    const data = await api(`/api/session/${state.session.session_id}/items?bucket=auto_trash&offset=${offset}&limit=100`);
    state.autoTrashItems = data.items || [];
    state.autoTrashTotal = data.total || 0;
    const root = $('autotrash-list');
    if (!state.autoTrashItems.length) {
      root.innerHTML = '<div class="empty-state">Автоудаление пусто.</div>';
      $('autotrash-pager').innerHTML = '';
      return;
    }
    root.innerHTML = state.autoTrashItems
      .map((it, i) => {
        const isKeep = it.effective_action === 'keep';
        const thumbHtml = isBrokenItem(it)
          ? brokenStubHtml('Повреждён')
          : `<img class="list-thumb" loading="lazy" src="${thumbUrl(it.path, it.is_video)}" onerror="window.__mo2ThumbErr(this)" alt="">`;
        return `
          <div class="list-row ${isKeep ? 'keep' : 'trash'} ${it.is_video ? 'is-video' : ''}" data-idx="${i}">
            <div class="list-thumb-wrap" data-lb="${i}">
              ${thumbHtml}
              ${it.is_video && !isBrokenItem(it) ? '<span class="video-play-overlay mini" aria-hidden="true">▶</span>' : ''}
            </div>
            <div class="list-info">
              <div class="list-title">${it.is_video ? `<span class="inline-video-pill">🎬 ВИДЕО${fmtDurShort(it.duration_sec) ? ` · ${fmtDurShort(it.duration_sec)}` : ''}</span>` : ''}${tzBadgeHtml(it)}${esc(baseName(it.path))}</div>
              <div class="list-sub">${esc(it.reason)} · ${fmtBytes(it.size)}</div>
            </div>
            <div class="list-actions">
              <button type="button" class="btn sm ${isKeep ? 'danger' : 'success'}" data-rescue="${i}">${isKeep ? 'Вернуть в корзину' : 'Спасти'}</button>
            </div>
          </div>
        `;
      })
      .join('');

    root.querySelectorAll('.list-row').forEach((row) => {
      const idx = Number(row.dataset.idx);
      const it = state.autoTrashItems[idx];
      row.querySelector('[data-lb]').addEventListener('click', () =>
        openLightbox(it, state.autoTrashItems, idx, (i, nextAct) => {
          const r = root.querySelector(`.list-row[data-idx="${i}"]`);
          const b = r && r.querySelector(`[data-rescue="${i}"]`);
          const isK = nextAct === 'keep';
          if (r) {
            r.classList.toggle('keep', isK);
            r.classList.toggle('trash', !isK);
          }
          if (b) {
            b.className = `btn sm ${isK ? 'danger' : 'success'}`;
            b.textContent = isK ? 'Вернуть в корзину' : 'Спасти';
          }
        })
      );
      row.querySelector('[data-rescue]').addEventListener('click', async (ev) => {
        const next = it.effective_action === 'keep' ? null : 'keep';
        it.user_action = next;
        it.effective_action = next || it.default_action;
        const isKeep = it.effective_action === 'keep';
        row.classList.toggle('keep', isKeep);
        row.classList.toggle('trash', !isKeep);
        ev.target.className = `btn sm ${isKeep ? 'danger' : 'success'}`;
        ev.target.textContent = isKeep ? 'Вернуть в корзину' : 'Спасти';
        await saveDecisions([{ item_id: it.item_id, action: next }]);
      });
    });

    renderPager('autotrash-pager-top', state.autoTrashTotal, state.autoTrashOffset, 100, loadAutoTrashItems);
    renderPager('autotrash-pager', state.autoTrashTotal, state.autoTrashOffset, 100, loadAutoTrashItems);
  }

  function renderPager(elId, total, offset, limit, fn) {
    const el = $(elId);
    if (total <= limit) { el.innerHTML = ''; return; }
    const page = Math.floor(offset / limit) + 1;
    const pages = Math.ceil(total / limit);
    el.innerHTML = `
      <button type="button" class="btn secondary sm" ${offset === 0 ? 'disabled' : ''} id="${elId}-prev">←</button>
      <span class="muted small">Страница ${page} из ${pages} (всего ${total})</span>
      <button type="button" class="btn secondary sm" ${offset + limit >= total ? 'disabled' : ''} id="${elId}-next">→</button>
    `;
    const prev = $(`${elId}-prev`);
    const next = $(`${elId}-next`);
    if (prev) prev.onclick = () => fn(Math.max(0, offset - limit));
    if (next) next.onclick = () => fn(offset + limit);
  }

  // ==================== VIDEO CONCAT ====================

  function fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return m > 0 ? `${m}м ${String(r).padStart(2, '0')}с` : `${r}с`;
  }

  function fmtDtShort(iso) {
    if (!iso) return 'без даты';
    return String(iso).slice(0, 16).replace('T', ' ');
  }

  function oriBadge(ori) {
    if (ori === 'portrait') return '<span class="m-badge">📱 Верт.</span>';
    if (ori === 'landscape') return '<span class="m-badge">🖥 Гориз.</span>';
    return '';
  }

  async function loadConcat(clearPick = false) {
    if (!state.session) return;
    const qs = state.concatShowAll ? '?include_all=true' : '';
    const data = await api(`/api/session/${state.session.session_id}/concat${qs}`);
    state.concatGroups = data.groups || [];
    state.unassignedVideos = data.unassigned_videos || [];
    const validIds = new Set(state.unassignedVideos.map((v) => Number(v.item_id)));
    if (clearPick) {
      state.manualVideoPick.clear();
    } else {
      for (const vid of Array.from(state.manualVideoPick)) {
        if (!validIds.has(Number(vid))) state.manualVideoPick.delete(vid);
      }
    }
    state.concatPickRestored = false;
    if (data.summary) {
      state.session.summary = data.summary;
      updateSummaryUI(data.summary);
    }
    renderConcat();
  }

  function clipDay(c) {
    return (c.user_date_override || c.date_iso || '').slice(0, 10);
  }

  function renderConcat() {
    const groups = state.concatGroups;
    const unassigned = state.unassignedVideos;
    const approvedCnt = groups.filter((g) => g.approved && g.included_count >= 2).length;
    $('concat-summary').textContent = `Предложено групп: ${groups.length} · Утверждено: ${approvedCnt} · Свободных видео: ${unassigned.length}`;

    const listEl = $('concat-groups-list');
    if (!groups.length) {
      listEl.innerHTML = '<div class="empty-state">Подходящих групп видео (в течение 1 часа, одна тема и ориентация) не найдено. Можно собрать группу вручную ниже.</div>';
    } else {
      listEl.innerHTML = groups
        .map((g, gi) => {
          const canApprove = g.included_count >= 2;
          const days = new Map();
          for (const clip of g.clips) {
            const day = clipDay(clip);
            if (clip.included && day) days.set(day, (days.get(day) || 0) + 1);
          }
          const dayButtons = days.size > 1 ? '⚠ Разные дни. Отметить клипы за ' +
            Array.from(days, ([day, count]) =>
              `<button type="button" class="btn secondary sm" data-pick-day="${esc(day)}">${esc(day.split('-').reverse().join('.'))} (${count})</button>`
            ).join(' ') : '';
          const addOpts = unassigned.length
            ? `<option value="">+ Добавить видео в эту группу...</option>` +
              unassigned.map((v) => `<option value="${v.item_id}">${esc(baseName(v.path))} (${fmtDtShort(v.date_iso)}, ${fmtDur(v.duration_sec)})</option>`).join('')
            : '';
          const clipsHtml = g.clips
            .map((c, cIdx) => {
              const gapTxt = c.gap_sec != null ? `+${Math.round(c.gap_sec / 60)} мин` : (cIdx ? 'Добавлен вручную' : '1-й клип');
              const simTxt = c.similarity != null ? ` · сходство ${Math.round(c.similarity * 100)}%` : '';
              return `
                <div class="concat-clip ${c.included ? '' : 'excluded'}" data-item-id="${c.item_id}">
                  <div class="concat-clip-thumb-wrap" data-play="${esc(c.path)}">
                    <input type="checkbox" class="concat-clip-cb" data-clip-pick="${c.item_id}" data-tip="Отметить видео для вывода в новую группу">
                    <img class="concat-clip-thumb" loading="lazy" src="${thumbUrl(c.path, true, 720)}" onerror="window.__mo2ThumbErr(this)" alt="">
                    ${videoOverlayHtml(true, c.duration_sec)}
                  </div>
                  <div class="concat-clip-body">
                    <div class="tile-name" title="${esc(c.path)}">${tzBadgeHtml(c)}${esc(baseName(c.path))}</div>
                    <div class="muted">${fmtDtShort(c.date_iso)} · ${fmtDur(c.duration_sec)}</div>
                    <div class="muted">${gapTxt}${simTxt}</div>
                    <div class="clip-actions-row">
                      <button type="button" class="btn secondary clip-move" data-move-clip="${cIdx}" data-dir="-1" ${cIdx === 0 ? 'disabled' : ''} data-tip="Сдвинуть клип левее">◀</button>
                      <button type="button" class="btn sm ${c.included ? 'success' : 'secondary'}" style="flex:1;" data-toggle-clip="${c.item_id}" data-tip="${c.included ? 'Исключить этот клип из склейки (останется отдельным видео)' : 'Включить этот клип обратно в склейку'}">
                        ${c.included ? '✓ Включён' : '✕ Исключён'}
                      </button>
                      <button type="button" class="btn secondary clip-detach" data-detach-clip="${c.item_id}" data-tip="Вывести из группы — пойдёт отдельным видео в архив">↗</button>
                      <button type="button" class="btn danger clip-trash" data-trash-clip="${c.item_id}" data-tip="Удалить это видео в корзину (убрать из группы и не переносить в архив)">🗑</button>
                      <button type="button" class="btn secondary clip-move" data-move-clip="${cIdx}" data-dir="1" ${cIdx === g.clips.length - 1 ? 'disabled' : ''} data-tip="Сдвинуть клип правее">▶</button>
                    </div>
                  </div>
                </div>
              `;
            })
            .join('');

          return `
            <div class="concat-card ${g.approved && canApprove ? 'approved' : ''}" data-gid="${esc(g.group_id)}">
              <div class="concat-card-head">
                <div class="concat-meta">
                  <span class="concat-num-badge">Группа #${gi + 1}</span>
                  ${oriBadge(g.orientation)}
                  <strong>${fmtDtShort(g.start_iso)}</strong>
                  <span class="m-badge">${g.included_count} из ${g.clips.length} кл. · ${fmtDur(g.total_duration)}</span>
                  <span class="muted small">${esc(g.reason)}</span>
                  <input type="text" class="concat-title-inp" data-group-title value="${esc(g.title || '')}" placeholder="Название склейки..." data-tip="Название для итогового склеенного видео (сохраняется автоматически)">
                </div>
                <div style="display:flex; gap:6px; flex-wrap:wrap;">
                  <button type="button" class="btn secondary sm hidden" data-split-new-group data-tip="Вывести отмеченные галочкой видео из этой группы в новую группу склейки">✨ В новую группу (0)</button>
                  <button type="button" class="btn sm ${g.approved && canApprove ? 'success' : 'primary'}" data-toggle-approve ${canApprove ? '' : 'disabled'} data-tip="${g.approved && canApprove ? 'Снять утверждение — клипы не будут склеены при переносе' : 'Утвердить склейку — при переносе клипы объединятся в одно видео'}">
                    ${g.approved && canApprove ? '✓ Утверждено' : 'Утвердить склейку'}
                  </button>
                  <button type="button" class="btn secondary sm" data-del-group data-tip="Расформировать группу — клипы останутся отдельными видео в архиве">↩ Разобрать</button>
                  <button type="button" class="btn danger sm" data-trash-group data-tip="Отправить все клипы этой группы в корзину и удалить группу">🗑 Удалить группу</button>
                </div>
              </div>
              ${dayButtons}
              <div class="concat-clips-row">${clipsHtml}</div>
              ${unassigned.length ? `
                <div class="concat-add-row">
                  <select data-add-select>${addOpts}</select>
                  <button type="button" class="btn secondary sm" data-add-btn>Добавить</button>
                </div>
              ` : ''}
            </div>
          `;
        })
        .join('');

      listEl.querySelectorAll('.concat-card').forEach((card) => {
        const gid = card.dataset.gid;
        const g = groups.find((x) => x.group_id === gid);
        const splitBtn = card.querySelector('[data-split-new-group]');
        const syncClipPicks = () => {
          const pickedIds = Array.from(card.querySelectorAll('.concat-clip-cb:checked')).map((cb) => Number(cb.dataset.clipPick));
          if (splitBtn) {
            splitBtn.classList.toggle('hidden', pickedIds.length === 0);
            splitBtn.textContent = `✨ В новую группу (${pickedIds.length})`;
          }
          return pickedIds;
        };
        card.querySelectorAll('[data-pick-day]').forEach((btn) => {
          btn.addEventListener('click', () => {
            card.querySelectorAll('.concat-clip-cb').forEach((cb, i) => {
              const clip = g.clips[i];
              cb.checked = clip.included && clipDay(clip) === btn.dataset.pickDay;
              cb.closest('.concat-clip').classList.toggle('picked', cb.checked);
            });
            syncClipPicks();
          });
        });
        card.querySelectorAll('.concat-clip-cb').forEach((cb) => {
          cb.addEventListener('click', (ev) => {
            ev.stopPropagation();
            const clipEl = cb.closest('.concat-clip');
            if (clipEl) clipEl.classList.toggle('picked', cb.checked);
            syncClipPicks();
          });
        });
        if (splitBtn) {
          splitBtn.addEventListener('click', async () => {
            const ids = syncClipPicks();
            if (!ids.length || !state.session) return;
            await api(`/api/session/${state.session.session_id}/concat/groups`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ item_ids: ids, title: '' }),
            });
            toast(
              ids.length >= 2
                ? `Выведено в новую группу: ${ids.length} видео`
                : 'Видео выведено в новую группу — можно добавить ещё клипы',
            );
            await loadConcat();
          });
        }
        card.querySelector('[data-toggle-approve]').addEventListener('click', async () => {
          await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ approved: !g.approved }),
          });
          await loadConcat();
        });
        card.querySelector('[data-del-group]').addEventListener('click', async () => {
          await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}`, {
            method: 'DELETE',
          });
          toast('Группа разобрана — видео останутся отдельно');
          await loadConcat();
        });
        card.querySelector('[data-trash-group]').addEventListener('click', async () => {
          const ok = await confirmDialog(
            'Удалить группу видео?',
            `Все ${g.clips.length} видео этой группы будут отправлены в корзину (можно восстановить в «Истории»), а группа удалится.`
          );
          if (!ok) return;
          const res = await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}/trash`, {
            method: 'POST',
          });
          toast(`Группа удалена — в корзину отправлено видео: ${res.trashed || g.clips.length}`);
          await loadConcat();
        });
        card.querySelectorAll('[data-toggle-clip]').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const iid = Number(btn.dataset.toggleClip);
            const clip = g.clips.find((c) => c.item_id === iid);
            await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}`, {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ clips: [{ item_id: iid, included: !clip.included }] }),
            });
            await loadConcat();
          });
        });
        const titleInp = card.querySelector('[data-group-title]');
        if (titleInp) {
          let tTimer = 0;
          const saveTitle = async () => {
            clearTimeout(tTimer);
            const nextTitle = titleInp.value.trim();
            if (nextTitle === (g.title || '').trim()) return;
            await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}`, {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ title: nextTitle }),
            });
            g.title = nextTitle;
          };
          titleInp.addEventListener('change', saveTitle);
          titleInp.addEventListener('input', () => {
            clearTimeout(tTimer);
            tTimer = setTimeout(() => { saveTitle().catch(() => {}); }, 450);
          });
        }
        card.querySelectorAll('[data-move-clip]').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const idx = Number(btn.dataset.moveClip);
            const dir = Number(btn.dataset.dir);
            const targetIdx = idx + dir;
            if (targetIdx < 0 || targetIdx >= g.clips.length) return;
            const order = g.clips.map((c) => ({ item_id: c.item_id }));
            const tmp = order[idx];
            order[idx] = order[targetIdx];
            order[targetIdx] = tmp;
            await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}`, {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ clips: order.map((c, pos) => ({ item_id: c.item_id, position: pos })) }),
            });
            await loadConcat();
          });
        });
        card.querySelectorAll('[data-detach-clip]').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const iid = Number(btn.dataset.detachClip);
            const res = await api(
              `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}/clips/${iid}`,
              { method: 'DELETE' },
            );
            if (res.summary && state.session) {
              state.session.summary = res.summary;
              updateSummaryUI(res.summary);
            }
            toast(
              res.group_deleted
                ? 'Видео выведено — группа разобрана, оба пойдут отдельно'
                : 'Видео выведено из группы — пойдёт отдельно в архив',
            );
            await loadConcat();
          });
        });
        card.querySelectorAll('[data-trash-clip]').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const iid = Number(btn.dataset.trashClip);
            const res = await api(
              `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}/clips/${iid}/trash`,
              { method: 'POST' },
            );
            state.manualVideoPick.delete(iid);
            if (res.summary && state.session) {
              state.session.summary = res.summary;
              updateSummaryUI(res.summary);
            }
            toast(res.group_deleted ? 'Видео в корзине — группа разобрана' : 'Видео отправлено в корзину');
            await loadConcat();
          });
        });
        card.querySelectorAll('[data-play]').forEach((img) => {
          img.addEventListener('click', () => {
            const clipList = g.clips.map((x) => {
              const gapTxt = x.gap_sec != null ? `+${Math.round(x.gap_sec / 60)} мин` : '1-й клип';
              const simTxt = x.similarity != null ? ` · сходство ${Math.round(x.similarity * 100)}%` : '';
              return {
                ...x,
                is_video: true,
                _concatGid: gid,
                reason: `${fmtDtShort(x.date_iso)} · ${fmtDur(x.duration_sec)} · ${gapTxt}${simTxt}`,
              };
            });
            const cIdx = clipList.findIndex((x) => x.path === img.dataset.play);
            if (cIdx >= 0) openLightbox(clipList[cIdx], clipList, cIdx);
          });
        });
        const addBtn = card.querySelector('[data-add-btn]');
        if (addBtn) {
          addBtn.addEventListener('click', async () => {
            const sel = card.querySelector('[data-add-select]');
            if (!sel.value) return;
            const addId = Number(sel.value);
            state.manualVideoPick.delete(addId);
            await api(`/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(gid)}`, {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ add_item_ids: [addId] }),
            });
            await loadConcat();
          });
        }
      });
    }

    const targetSel = $('concat-target-group');
    const addToGroupBtn = $('btn-concat-add-to-group');
    if (targetSel && addToGroupBtn) {
      const newOpt = '<option value="__new__">✨ + Новая группа</option>';
      const groupOpts = groups.map((g, gi) => {
        const lbl = `Группа #${gi + 1} (${fmtDtShort(g.start_iso)}) ${g.title || ''}`;
        return `<option value="${esc(g.group_id)}">→ ${esc(lbl)}</option>`;
      }).join('');
      targetSel.innerHTML = newOpt + groupOpts;
      targetSel.value = '__new__';
      targetSel.classList.remove('hidden');
      addToGroupBtn.classList.remove('hidden');
    }

    const uGrid = $('concat-unassigned-grid');
    if (!unassigned.length) {
      uGrid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">Свободных видео нет.</div>';
    } else {
      const uList = unassigned.map((x) => ({
        ...x,
        is_video: true,
        _unassignedVideo: true,
        reason: `${fmtDtShort(x.date_iso)} · ${fmtDur(x.duration_sec)}${x.effective_action === 'trash' ? ' · было в корзине' : ''}`,
      }));
      uGrid.innerHTML = unassigned
        .map((v) => {
          const picked = state.manualVideoPick.has(v.item_id);
          const isTrashed = v.effective_action === 'trash';
          return `
            <div class="grid-tile v-pick-tile is-video ${picked ? 'picked' : ''} ${isTrashed ? 'is-trashed' : ''}" data-vid="${v.item_id}">
              <input type="checkbox" class="v-pick-cb" ${picked ? 'checked' : ''} data-vcb="${v.item_id}">
              <div class="tile-img-wrap" data-tip="Нажмите, чтобы посмотреть видео">
                <img class="tile-img" loading="lazy" src="${thumbUrl(v.path, true, 720)}" alt="">
                ${videoOverlayHtml(true, v.duration_sec)}
                ${isTrashed ? '<span class="v-trash-pill">🗑 в корзине</span>' : ''}
              </div>
              <div class="tile-body">
                <div class="tile-name" title="${esc(v.path)}">${tzBadgeHtml(v)}${esc(baseName(v.path))}</div>
                <div class="tile-reason">${fmtDtShort(v.date_iso)} · ${fmtDur(v.duration_sec)} ${v.orientation === 'portrait' ? '📱' : v.orientation === 'landscape' ? '🖥' : ''}</div>
                <div class="v-pick-foot">
                  ${isTrashed ? '' : `<button type="button" class="btn danger sm" data-trash-unassigned="${v.item_id}" data-tip="Отправить это видео в корзину (можно восстановить в «Истории»)">🗑 В корзину</button>`}
                </div>
              </div>
            </div>
          `;
        })
        .join('');

      uGrid.querySelectorAll('.v-pick-tile').forEach((tile) => {
        const vid = Number(tile.dataset.vid);
        const cb = tile.querySelector('.v-pick-cb');
        const toggle = () => {
          if (state.manualVideoPick.has(vid)) state.manualVideoPick.delete(vid);
          else state.manualVideoPick.add(vid);
          cb.checked = state.manualVideoPick.has(vid);
          tile.classList.toggle('picked', cb.checked);
          updateManualConcatBtn();
        };
        cb.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (cb.checked) state.manualVideoPick.add(vid);
          else state.manualVideoPick.delete(vid);
          tile.classList.toggle('picked', cb.checked);
          updateManualConcatBtn();
        });
        const imgWrap = tile.querySelector('.tile-img-wrap');
        if (imgWrap) {
          imgWrap.addEventListener('click', (ev) => {
            ev.stopPropagation();
            const uIdx = uList.findIndex((x) => x.item_id === vid);
            if (uIdx >= 0) openLightbox(uList[uIdx], uList, uIdx);
          });
        }
        const body = tile.querySelector('.tile-body');
        if (body) body.addEventListener('click', toggle);
        const trashBtn = tile.querySelector('[data-trash-unassigned]');
        if (trashBtn) {
          trashBtn.addEventListener('click', async (ev) => {
            ev.stopPropagation();
            state.manualVideoPick.delete(vid);
            await saveDecisions([{ item_id: vid, action: 'trash' }]);
            toast('Видео отправлено в корзину');
            await loadConcat();
          });
        }
      });
    }
    updateManualConcatBtn();
  }

  function updateManualConcatBtn() {
    const n = state.manualVideoPick.size;
    const btn = $('btn-concat-create-manual');
    btn.disabled = n < 1;
    btn.textContent = `🎬 Собрать выбранные (${n})`;
    const addBtn = $('btn-concat-add-to-group');
    const targetSel = $('concat-target-group');
    if (addBtn && targetSel) {
      addBtn.disabled = n < 1 || !targetSel.value;
      addBtn.textContent = targetSel.value === '__new__' ? `+ В новую группу (${n})` : `+ В группу (${n})`;
    }
  }

  // ==================== FOLDERS & APPLY ====================

  function previewReqThumbSize() {
    return state.previewThumbSize > PREVIEW_HD_THRESHOLD ? 900 : 480;
  }

  function setPreviewThumbSize(px) {
    const prevHd = state.previewThumbSize > PREVIEW_HD_THRESHOLD;
    const clamped = Math.max(PREVIEW_THUMB_MIN, Math.min(PREVIEW_THUMB_MAX, Math.round(Number(px) || PREVIEW_THUMB_DEFAULT)));
    state.previewThumbSize = clamped;
    try { localStorage.setItem(PREVIEW_THUMB_KEY, String(clamped)); } catch {}

    const grid = $('preview-grid');
    if (grid) grid.style.setProperty('--preview-tile-size', `${clamped}px`);
    const slider = $('preview-size-slider');
    if (slider) slider.value = String(clamped);
    const valEl = $('preview-size-val');
    if (valEl) valEl.textContent = `${clamped} px`;
    document.querySelectorAll('[data-plimit]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const val = Number(btn.dataset.plimit);
        if (val !== 20 && val !== 50 && val !== 100) return;
        state.previewLimit = val;
        try { localStorage.setItem(PREVIEW_LIMIT_KEY, String(val)); } catch {}
        document.querySelectorAll('[data-plimit]').forEach((b) => {
          b.classList.toggle('active', Number(b.dataset.plimit) === val);
        });
        loadApplyPreview(0);
      });
    });
    document.querySelectorAll('[data-tsize]').forEach((btn) => {
      btn.classList.toggle('active', Number(btn.dataset.tsize) === clamped);
    });

    const nextHd = clamped > PREVIEW_HD_THRESHOLD;
    if (grid && prevHd !== nextHd) {
      const reqSize = previewReqThumbSize();
      grid.querySelectorAll('img.preview-img[data-src-path]').forEach((img) => {
        const nextUrl = thumbUrl(img.dataset.srcPath, img.dataset.isVideo === '1', reqSize);
        if (img.getAttribute('src') !== nextUrl) img.setAttribute('src', nextUrl);
      });
    }
  }

  function switchFoldersTab(tab, shouldLoad = true) {
    state.foldersTab = tab === 'preview' ? 'preview' : 'months';
    document.querySelectorAll('[data-ftab]').forEach((b) => {
      b.classList.toggle('active', b.dataset.ftab === state.foldersTab);
    });
    const mPane = $('ftab-months');
    const pPane = $('ftab-preview');
    if (mPane) mPane.classList.toggle('active', state.foldersTab === 'months');
    if (pPane) pPane.classList.toggle('active', state.foldersTab === 'preview');
    persistUiState();
    if (shouldLoad && state.foldersTab === 'preview' && state.session) {
      loadApplyPreview(state.previewOffset);
    } else if (shouldLoad && mPane) {
      mPane.querySelectorAll('.month-card').forEach((card) => card.dispatchEvent(new Event('refresh-range')));
    }
  }

  function updatePreviewBulkBar() {
    const n = state.previewSelected.size;
    const cntEl = $('preview-sel-count');
    if (cntEl) cntEl.textContent = `Выбрано: ${n}`;
    const clearBtn = $('btn-preview-clear-sel');
    if (clearBtn) clearBtn.disabled = n === 0;
    const trashBtn = $('btn-preview-trash-sel');
    if (trashBtn) {
      trashBtn.disabled = n === 0;
      trashBtn.textContent = `🗑 В корзину (${n})`;
    }
    const keepBtn = $('btn-preview-keep-sel');
    if (keepBtn) {
      keepBtn.disabled = n === 0;
      keepBtn.textContent = `↩ В архив (${n})`;
    }
  }

  async function refreshFoldersHeaderCounters() {
    if (!state.session) return;
    const data = await api(`/api/session/${state.session.session_id}/folders`);
    const s = data.summary.counts;
    const b = data.summary.bytes;
    state.session.summary = data.summary;
    updateSummaryUI(data.summary);
    const outFiles = Math.max(0, (s.effective_keep || 0) - (data.concat_clips_approved || 0) + (data.concat_approved_count || 0));
    const concatText = data.concat_approved_count > 0
      ? ` (из ${s.effective_keep} исходных, включая ${data.concat_approved_count} ${pluralRu(data.concat_approved_count, ['склейку', 'склейки', 'склеек'])} из ${data.concat_clips_approved} ${pluralRu(data.concat_clips_approved, ['клипа', 'клипов', 'клипов'])})`
      : '';
    $('folders-summary').textContent = `В архив: ${outFiles} ${pluralRu(outFiles, ['итоговый файл', 'итоговых файла', 'итоговых файлов'])}${concatText} (${fmtBytes(b.effective_keep)}) · В корзину: ${s.effective_trash} ${pluralRu(s.effective_trash, ['файл', 'файла', 'файлов'])} (${fmtBytes(b.effective_trash)})`;
    if ($('cnt-folders-preview')) $('cnt-folders-preview').textContent = outFiles || 0;
    if ($('pcnt-keep')) $('pcnt-keep').textContent = outFiles || 0;
    if ($('pcnt-trash')) $('pcnt-trash').textContent = s.effective_trash || 0;
  }

  async function applyPreviewDecisionsInPlace(indices, nextAction) {
    const uniq = Array.from(new Set(indices)).filter((i) => {
      const it = state.previewItems[i];
      return it && it.item_id != null && it.op_type !== 'concat' && !it.is_companion;
    });
    if (!uniq.length) return;
    const decs = uniq.map((i) => ({ item_id: state.previewItems[i].item_id, action: nextAction }));
    await saveDecisions(decs);

    const grid = $('preview-grid');
    uniq.forEach((idx) => {
      const it = state.previewItems[idx];
      const nextOp = nextAction === 'trash' ? 'trash' : 'move';
      it.op_type = nextOp;
      if (it.item_id != null) {
        if (nextOp === 'trash') state.previewTouchedIds.add(Number(it.item_id));
        else state.previewTouchedIds.delete(Number(it.item_id));
      }
      state.previewSelected.delete(idx);
      const tile = grid ? grid.querySelector(`.preview-tile[data-idx="${idx}"]`) : null;
      if (!tile) return;
      tile.classList.remove('move', 'trash', 'selected');
      tile.classList.add(nextOp);
      const verdictEl = tile.querySelector('.preview-verdict');
      if (verdictEl) verdictEl.textContent = nextOp === 'trash' ? '🗑 В корзину' : 'В архив';
      const btn = tile.querySelector(`[data-ptoggle="${idx}"]`);
      if (btn) {
        btn.className = `btn sm ${nextOp === 'trash' ? 'success' : 'danger'}`;
        btn.textContent = nextOp === 'trash' ? '↩ В архив' : '🗑 В корзину';
        btn.dataset.tip = nextOp === 'trash' ? 'Вернуть этот файл в архив' : 'Убрать этот файл в корзину перед переносом';
      }
      const cb = tile.querySelector('.preview-pick-cb');
      if (cb) cb.checked = false;
    });
    updatePreviewBulkBar();
    persistUiState();
    await refreshFoldersHeaderCounters();
    if (uniq.length > 1) {
      toast(nextAction === 'trash'
        ? `Отмечено в корзину: ${uniq.length}`
        : `Возвращено в архив: ${uniq.length}`);
    }
  }

  async function loadApplyPreview(offset = 0) {
    if (!state.session) return;
    state.previewOffset = Math.max(0, offset);
    state.previewSelected.clear();
    state.previewLastCheckedIdx = -1;
    updatePreviewBulkBar();
    persistUiState();
    const params = new URLSearchParams({
      scope: state.previewScope,
      media: state.previewMedia,
      tz_only: state.previewTzOnly ? 'true' : 'false',
      offset: String(state.previewOffset),
      limit: String(state.previewLimit),
    });
    if (state.previewMonth) params.set('month', state.previewMonth);
    if (state.previewQuery.trim()) params.set('q', state.previewQuery.trim());
    if (state.previewScope === 'keep' && state.previewTouchedIds.size > 0) {
      params.set('keep_visible_ids', Array.from(state.previewTouchedIds).join(','));
    }

    const data = await api(`/api/session/${state.session.session_id}/apply-preview?${params.toString()}`);
    state.previewItems = data.items || [];
    state.previewTotal = data.total || 0;

    const counts = data.counts || {};
    if ($('pcnt-keep')) $('pcnt-keep').textContent = counts.keep ?? 0;
    if ($('pcnt-all')) $('pcnt-all').textContent = counts.all ?? 0;
    if ($('pcnt-trash')) $('pcnt-trash').textContent = counts.trash ?? 0;
    if ($('pmcnt-photo')) $('pmcnt-photo').textContent = counts.scope_photos ?? 0;
    if ($('pmcnt-video')) $('pmcnt-video').textContent = counts.scope_videos ?? 0;
    if ($('pmcnt-tz')) $('pmcnt-tz').textContent = counts.scope_tz_diff ?? 0;
    if ($('cnt-folders-preview')) $('cnt-folders-preview').textContent = counts.keep ?? 0;

    const monthSel = $('preview-month-sel');
    if (monthSel) {
      const availMonths = data.months || [];
      if (state.previewMonth && !availMonths.includes(state.previewMonth)) {
        availMonths.push(state.previewMonth);
        availMonths.sort();
      }
      monthSel.innerHTML =
        `<option value="">Все месяцы</option>` +
        availMonths.map((mk) => `<option value="${esc(mk)}">${esc(mk)}</option>`).join('');
      monthSel.value = state.previewMonth;
    }

    const grid = $('preview-grid');
    grid.style.setProperty('--preview-tile-size', `${state.previewThumbSize}px`);

    if (!state.previewItems.length) {
      grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">По выбранным фильтрам файлов нет.</div>';
      $('preview-pager-top').innerHTML = '';
      $('preview-pager').innerHTML = '';
      return;
    }

    const reqSize = previewReqThumbSize();
    grid.innerHTML = state.previewItems
      .map((it, idx) => {
        const cls = it.op_type === 'trash' ? 'trash' : (it.op_type === 'concat' ? 'concat' : 'move');
        const verdictTxt = it.op_type === 'trash'
          ? '🗑 В корзину'
          : (it.op_type === 'concat' ? `🎬 Склейка (${it.clip_count})` : (it.is_companion ? 'Пара · архив' : 'В архив'));
        const folderLabel = it.dst_folder ? `${it.dst_folder}\\` : '';
        const canToggle = it.item_id != null && it.op_type !== 'concat' && !it.is_companion;
        const toggleBtn = canToggle
          ? `<button type="button" class="btn sm ${it.op_type === 'trash' ? 'success' : 'danger'}" data-ptoggle="${idx}" data-tip="${it.op_type === 'trash' ? 'Вернуть этот файл в архив' : 'Убрать этот файл в корзину перед переносом'}">${it.op_type === 'trash' ? '↩ В архив' : '🗑 В корзину'}</button>`
          : (it.is_companion ? '<span class="muted small">следует за парой</span>' : '');
        const pickCb = canToggle
          ? `<input type="checkbox" class="preview-pick-cb" data-pidx="${idx}" ${state.previewSelected.has(idx) ? 'checked' : ''} aria-label="Выбрать файл" data-tip="Выбрать для массового действия (Shift+клик — диапазон)">`
          : '';
        const tzLine = it.tz_differs && it.tz_local_hm && it.tz_home_hm
          ? `<div class="tz-home-hint">${esc(it.tz_local_hm)} ${esc(it.tz_offset)} · дома ${esc(it.tz_home_hm)}</div>`
          : '';
        const previewThumb = isBrokenItem(it)
          ? brokenStubHtml('Повреждён')
          : `<img class="preview-img" loading="lazy" data-src-path="${esc(it.src)}" data-is-video="${it.is_video ? '1' : '0'}" src="${thumbUrl(it.src, it.is_video, reqSize)}" onerror="window.__mo2ThumbErr(this)" alt="">`;
        const seriesBadge = it.from_series
          ? `<span class="preview-series-badge" data-tip="Прошёл отбор в разделе «Серии и дубли»${it.series_reviewed ? ' (проверено вами)' : ' (автовыбор программы)'}">◈ Из серии</span>`
          : '';
        return `
          <div class="preview-tile ${cls} ${canToggle ? 'has-pick' : ''} ${state.previewSelected.has(idx) ? 'selected' : ''} ${it.is_video ? 'is-video' : ''} ${it.tz_differs ? 'tz-diff' : ''}" data-idx="${idx}">
            <div class="preview-img-wrap" data-plb="${idx}" data-tip="Открыть в полном размере">
              ${pickCb}
              ${previewThumb}
              ${videoOverlayHtml(it.is_video, it.duration_sec, it.op_type === 'concat' ? it.clip_count : 0)}
              ${tzBadgeHtml(it, 'corner')}
              ${seriesBadge}
              <span class="preview-verdict">${esc(verdictTxt)}</span>
            </div>
            <div class="preview-tile-body">
              <div class="preview-dst-name" title="${esc(it.dst)}">${it.is_video ? `<span class="inline-video-pill">${it.op_type === 'concat' ? `🎬 СКЛЕЙКА (${it.clip_count})` : '🎬 ВИДЕО'}</span>` : ''}${esc(it.dst_name)}</div>
              <div class="preview-dst-folder" title="${esc(it.dst_rel)}">${esc(folderLabel || '(корень)')}</div>
              ${tzLine}
              <div class="preview-src-name" title="${esc(it.src)}">← ${esc(it.src_name)} · ${fmtBytes(it.size)}</div>
              <div class="preview-tile-foot">
                <span class="muted small truncate" title="${esc(it.reason || '')}">${esc(it.month_key)}${it.reason ? ` · ${esc(it.reason)}` : ''}</span>
                ${toggleBtn}
              </div>
            </div>
          </div>
        `;
      })
      .join('');

    grid.querySelectorAll('.preview-pick-cb').forEach((cb) => {
      cb.addEventListener('click', (ev) => {
        ev.stopPropagation();
        const idx = Number(cb.dataset.pidx);
        const checked = cb.checked;
        if (ev.shiftKey && state.previewLastCheckedIdx >= 0) {
          const a = Math.min(state.previewLastCheckedIdx, idx);
          const b = Math.max(state.previewLastCheckedIdx, idx);
          for (let i = a; i <= b; i++) {
            const tile = grid.querySelector(`.preview-tile[data-idx="${i}"]`);
            const c = tile ? tile.querySelector('.preview-pick-cb') : null;
            if (!c) continue;
            c.checked = checked;
            if (checked) state.previewSelected.add(i);
            else state.previewSelected.delete(i);
            tile.classList.toggle('selected', checked);
          }
        } else {
          if (checked) state.previewSelected.add(idx);
          else state.previewSelected.delete(idx);
          const tile = grid.querySelector(`.preview-tile[data-idx="${idx}"]`);
          if (tile) tile.classList.toggle('selected', checked);
        }
        state.previewLastCheckedIdx = idx;
        updatePreviewBulkBar();
      });
    });

    grid.querySelectorAll('[data-plb]').forEach((el) => {
      el.addEventListener('click', () => {
        const idx = Number(el.dataset.plb);
        if (!state.previewItems[idx]) return;
        const lbList = state.previewItems.map((x, i) => ({
          ...x,
          path: x.src,
          effective_action: x.op_type === 'trash' ? 'trash' : 'keep',
          _previewIdx: i,
          _fromPreview: true,
          reason: x.dst_rel,
        }));
        openLightbox(lbList[idx], lbList, idx, async (i, nextAct) => {
          const item = lbList[i];
          item.op_type = nextAct === 'trash' ? 'trash' : 'move';
          item.effective_action = nextAct;
          await applyPreviewDecisionsInPlace([item._previewIdx], nextAct);
        });
      });
    });

    grid.querySelectorAll('[data-ptoggle]').forEach((btn) => {
      btn.addEventListener('click', async (ev) => {
        ev.stopPropagation();
        const idx = Number(btn.dataset.ptoggle);
        const it = state.previewItems[idx];
        if (!it || it.item_id == null) return;
        const nextAction = it.op_type === 'trash' ? 'keep' : 'trash';
        await applyPreviewDecisionsInPlace([idx], nextAction);
      });
    });

    renderPager('preview-pager-top', state.previewTotal, state.previewOffset, state.previewLimit, loadApplyPreview);
    renderPager('preview-pager', state.previewTotal, state.previewOffset, state.previewLimit, loadApplyPreview);
  }

  function combineEventName(base, suffix, enabled) {
    const b = String(base || '').trim();
    const s = enabled ? String(suffix || '').trim() : '';
    if (!s) return b;
    if (!b) return s;
    const noComma = /^[(\[\-—–,./]/.test(s);
    return noComma ? `${b} ${s}` : `${b}, ${s}`;
  }

  function _defaultSuffixRule(m) {
    const day = m.min_date || `${m.month_key}-01`;
    return {
      enabled: true,
      mode: 'date',
      from_nnn: m.start_nnn || 1,
      to_nnn: m.start_nnn || 1,
      from_date: day,
      to_date: day,
      text: '',
    };
  }

  async function loadRangeFiles(sid, month) {
    const files = [];
    let offset = 0;
    while (true) {
      const params = new URLSearchParams({ month, scope: 'keep', offset, limit: 500 });
      const data = await api(`/api/session/${sid}/apply-preview?${params}`);
      for (const item of data.items) {
        if (item.is_companion) continue;
        const [num, day] = item.dst_name.split(' ', 2);
        files.push({ ...item, num: Number(num), day });
      }
      offset += data.items.length;
      if (!data.items.length || offset >= data.total) return files;
    }
  }

  function filesInRange(files, rule) {
    const date = rule.mode === 'date';
    const start = date ? rule.from_date : rule.from_nnn;
    const end = date ? rule.to_date : rule.to_nnn;
    return files.filter((file) => {
      const value = date ? file.day : file.num;
      return (!start || value >= start) && (!end || value <= end);
    });
  }

  function pickFileRange(month, onPick, matches = null) {
    const dialog = document.createElement('dialog');
    dialog.className = 'range-picker';
    dialog.innerHTML = `
      <div class="range-head">
        <strong>Файлы за ${esc(month)}</strong>
        <button type="button" class="btn secondary sm" data-close>${matches ? 'Закрыть' : 'Отмена'}</button>
      </div>
      <p aria-live="polite">${matches ? 'Файлов в диапазоне — ' + matches.length : 'Выберите первый файл диапазона.'}</p>
      <div class="range-grid"></div>
      <div class="range-head">
        <button type="button" class="btn secondary sm" data-prev disabled>← Назад</button>
        <span class="muted small"></span>
        <button type="button" class="btn secondary sm" data-next disabled>Далее →</button>
      </div>`;
    document.body.append(dialog);
    dialog.onclose = () => {
      if (state.rangeDialog !== dialog && !dialog.open) dialog.remove();
    };
    dialog.querySelector('[data-close]').onclick = () => dialog.close();
    dialog.showModal();
    const grid = dialog.querySelector('.range-grid');
    const prev = dialog.querySelector('[data-prev]');
    const next = dialog.querySelector('[data-next]');
    const sid = state.session.session_id;
    const limit = 60;
    let first = null;
    async function page(offset) {
      prev.disabled = next.disabled = true;
      grid.textContent = 'Загрузка…';
      try {
        const params = new URLSearchParams({ month, scope: 'keep', offset, limit });
        const data = matches
          ? { items: matches.slice(offset, offset + limit), total: matches.length }
          : await api(`/api/session/${sid}/apply-preview?${params}`);
        if (!dialog.open) return;
        grid.innerHTML = data.items.map((it, i) => {
          const match = /^(\d+) (\d{4})-(\d{2})-(\d{2}) (\d{2})\.(\d{2})/.exec(it.dst_name);
          if (!match || it.is_companion) return '';
          const [, num, , mm, dd, hh, min] = match;
          return `<button type="button" data-num="${num}" data-index="${offset + i}" title="${esc(it.src)}" ${matches ? '' : `aria-pressed="${first === Number(num)}"`}>
            <img loading="lazy" alt="" src="${esc(thumbUrl(it.src, it.is_video, 320))}">
            <strong>${it.is_video ? '▶ ' : ''}№ ${num}</strong>
            <small>${dd}.${mm} · ${hh}:${min}</small>
          </button>`;
        }).join('') || 'На этой странице нет доступных файлов.';
        grid.scrollTop = 0;
        dialog.querySelector('.range-head span').textContent =
          `Страница ${offset / limit + 1} из ${Math.max(1, Math.ceil(data.total / limit))}`;
        prev.disabled = offset === 0;
        next.disabled = offset + limit >= data.total;
        prev.onclick = () => page(offset - limit);
        next.onclick = () => page(offset + limit);
      } catch (e) {
        grid.textContent = e.message;
      }
    }
    grid.onclick = (event) => {
      const tile = event.target.closest('[data-num]');
      if (!tile) return;
      if (matches) {
        const files = matches.map((it) => ({
          ...it, path: it.src, effective_action: 'keep', _fromPreview: true,
          src_name: it.op_type === 'concat' ? 'Первый клип будущей склейки' : it.src_name,
        }));
        const index = Number(tile.dataset.index);
        state.rangeDialog = dialog;
        dialog.close();
        openLightbox(files[index], files, index);
        return;
      }
      const n = Number(tile.dataset.num);
      if (first === null) {
        first = n;
        tile.setAttribute('aria-pressed', 'true');
        dialog.querySelector('p').textContent = `Выбран № ${n}. Укажите последний файл или нажмите тот же ещё раз для одного файла.`;
      } else {
        dialog.close();
        onPick(Math.min(first, n), Math.max(first, n));
      }
    };
    page(0);
  }

  function _formatRulePreview(rule, baseName, sampleDate, nnnWidth = 3) {
    const txt = String(rule.text || '').trim();
    if (!txt) return '';
    const combined = combineEventName(baseName, txt, true);
    const safeCombined = sanitizeComponent(combined);
    let rangeLbl = '';
    let sampleNnn = 1;
    if (rule.mode === 'date') {
      const fd = rule.from_date || 'начала';
      const td = rule.to_date ? `по ${rule.to_date}` : 'до конца месяца';
      rangeLbl = `с ${fd} ${td}`;
      sampleDate = rule.from_date || sampleDate || '2025-04-19';
    } else {
      const fn = Math.max(1, Number(rule.from_nnn || 1));
      sampleNnn = fn;
      rangeLbl = rule.to_nnn ? `№ ${fn}–${rule.to_nnn}` : `с № ${fn} до конца`;
    }
    const nStr = String(sampleNnn).padStart(Math.max(nnnWidth, String(sampleNnn).length), '0');
    return `${rangeLbl} → ${nStr} ${sampleDate || 'YYYY-MM-DD'} 12.00 ${safeCombined}.jpg`;
  }

  async function loadFolders() {
    if (!state.session) return;
    if (!state.taskRunning) {
      $('apply-progress').classList.add('hidden');
    }
    const data = await api(`/api/session/${state.session.session_id}/folders`);
    const s = data.summary.counts;
    const b = data.summary.bytes;
    const outFiles = Math.max(0, (s.effective_keep || 0) - (data.concat_clips_approved || 0) + (data.concat_approved_count || 0));
    const concatText = data.concat_approved_count > 0
      ? ` (из ${s.effective_keep} исходных, включая ${data.concat_approved_count} ${pluralRu(data.concat_approved_count, ['склейку', 'склейки', 'склеек'])} из ${data.concat_clips_approved} ${pluralRu(data.concat_clips_approved, ['клипа', 'клипов', 'клипов'])})`
      : '';
    $('folders-summary').textContent = `В архив: ${outFiles} ${pluralRu(outFiles, ['итоговый файл', 'итоговых файла', 'итоговых файлов'])}${concatText} (${fmtBytes(b.effective_keep)}) · В корзину: ${s.effective_trash} ${pluralRu(s.effective_trash, ['файл', 'файла', 'файлов'])} (${fmtBytes(b.effective_trash)})`;
    if ($('cnt-folders-preview')) $('cnt-folders-preview').textContent = outFiles || 0;
    const tzNote = $('folders-tz-note');
    if (tzNote) {
      if (data.tz_diff_total > 0) {
        const verb = data.tz_diff_total === 1 ? 'снят' : 'сняты';
        tzNote.textContent = `🌍 ${data.tz_diff_total} ${pluralRu(data.tz_diff_total, ['файл', 'файла', 'файлов'])} ${verb} в другом часовом поясе (отличном от ${data.home_timezone}) — переименуются по местному времени съёмки.`;
        tzNote.classList.remove('hidden');
      } else {
        tzNote.classList.add('hidden');
      }
    }
    const warn = $('undated-warning');
    if (data.undated_keep > 0) {
      warn.textContent = `⚠ Внимание: ${data.undated_keep} ${pluralRu(data.undated_keep, ['файл', 'файла', 'файлов'])} без надёжной даты. Для них будет использована дата изменения файла (mtime).`;
      warn.classList.remove('hidden');
    } else {
      warn.classList.add('hidden');
    }

    const grid = $('months-grid');
    state.foldersMonths = data.months || [];
    if (!state.foldersMonths.length) {
      grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">Нет файлов, отмеченных для переноса в архив.</div>';
    } else {
      grid.innerHTML = state.foldersMonths
        .map((m) => {
          const thumbs = m.samples
            .map(
              (sm) => `
                <div class="month-thumb-wrap ${sm.is_video ? 'is-video' : ''}" data-tip="Нажмите, чтобы просмотреть все эскизы за ${esc(m.month_key)}">
                  <img loading="lazy" src="${thumbUrl(sm.path, sm.is_video)}" alt="">
                  ${sm.is_video ? '<span class="video-play-overlay mini" aria-hidden="true">▶</span><span class="month-thumb-vtag">ВИДЕО</span>' : ''}
                </div>
              `
            )
            .join('');
          const opts = [
            `<option value="">Создать / использовать папку по названию ниже</option>`,
            ...m.existing_folders.map(
              (ef) => `<option value="${esc(ef.folder)}" ${m.selected_folder === ef.folder ? 'selected' : ''}>Существующая: ${esc(ef.rel_path)} (${ef.file_count} ф.)</option>`
            ),
          ].join('');
          const videoBadge = m.videos > 0
            ? `<span class="month-video-badge">🎬 ${m.videos} видео</span>`
            : '';
          const tzBadge = m.tz_diff_count > 0
            ? `<span class="month-tz-badge" data-tip="Эти файлы переименуются по времени EXIF того часового пояса, в котором были сняты">🌍 ${m.tz_diff_count} · ${esc((m.tz_offsets || []).join(', '))}</span>`
            : '';
          const showKidsBtn = m.kids_age_suggestion && m.kids_age_suggestion !== m.suggested_name;
          const suggestButtons = [];
          if (m.suggested_name) {
            suggestButtons.push(`<button type="button" class="btn secondary sm m-use-suggest" data-tip="Подставить и сохранить предложенное название (${esc(m.suggested_source || '')})">✨ Использовать: «${esc(m.suggested_name)}»</button>`);
          }
          if (showKidsBtn) {
            suggestButtons.push(`<button type="button" class="btn secondary sm m-use-kids" data-tip="Подставить возраст детей на дату съёмки (Женя 03.08.2012, Ева 27.12.2018)">👶 ${esc(m.kids_age_suggestion)}</button>`);
          }
          const rules = Array.isArray(m.file_suffix_rules) ? m.file_suffix_rules : [];
          const sufOn = rules.some((r) => r && r.enabled !== false);
          const suggestRow = suggestButtons.length
            ? `<div class="suggest-row">${suggestButtons.join('')}${m.suggested_name ? `<span class="muted small">${esc(m.suggested_source || '')}</span>` : ''}</div>`
            : '';
          const rangeMeta = m.start_nnn && m.end_nnn
            ? `№ ${m.start_nnn}–${m.end_nnn}${m.min_date ? ` · ${m.min_date}${m.max_date && m.max_date !== m.min_date ? ' … ' + m.max_date : ''}` : ''}`
            : '';
          return `
            <div class="month-card" data-mk="${esc(m.month_key)}">
              <div class="month-head">
                <span class="month-title">${esc(m.month_key)}</span>
                <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                  <span class="muted small">${m.photos} фото</span>
                  ${videoBadge}
                  ${tzBadge}
                </div>
              </div>
              <div class="month-thumbs">${thumbs}</div>
              <label class="field-label" style="margin-top:0;">Целевая папка в архиве</label>
              <select class="m-folder-sel">${opts}</select>
              <label class="field-label">Название события (для новой папки)</label>
              <input type="text" class="m-event-inp" value="${esc(m.event_name)}" placeholder="Например: Жене 12 лет, Еве 6 лет">
              ${suggestRow}
              <div class="m-suffix-box">
                <label class="m-suffix-toggle" data-tip="Добавить суффикс только к части файлов внутри папки — с указанного номера счётчика или с даты (включая «до конца месяца»)">
                  <input type="checkbox" class="m-suffix-cb" ${sufOn ? 'checked' : ''}>
                  <span>Суффикс к файлам по диапазону (№ или дата)</span>
                </label>
                <div class="m-suffix-panel ${sufOn ? '' : 'hidden'}">
                  <div class="m-suffix-meta muted small">${rangeMeta ? `Файлы месяца: ${esc(rangeMeta)}` : ''}</div>
                  <div class="m-suffix-rules"></div>
                  <button type="button" class="btn secondary sm m-suffix-add" data-tip="Добавить ещё один диапазон (например, вторая поездка в этом же месяце)">+ ещё диапазон</button>
                  <div class="m-suffix-preview"></div>
                </div>
              </div>
              <div class="preview-path">→ ${esc(m.preview_rel)}</div>
              <div class="actions-row" style="margin-top:10px;">
                <button type="button" class="btn secondary sm m-open-preview" data-tip="Открыть все файлы за ${esc(m.month_key)} крупными эскизами с новыми именами">🖼 Все эскизы (${m.total})</button>
                ${m.videos > 0 ? `<button type="button" class="btn secondary sm m-open-videos" data-tip="Показать только видео за ${esc(m.month_key)}">🎬 Только видео (${m.videos})</button>` : ''}
              </div>
            </div>
          `;
        })
        .join('');

      grid.querySelectorAll('.month-card').forEach((card) => {
        const mk = card.dataset.mk;
        const m = state.foldersMonths.find((x) => x.month_key === mk);
        const sel = card.querySelector('.m-folder-sel');
        const inp = card.querySelector('.m-event-inp');
        const sufCb = card.querySelector('.m-suffix-cb');
        const sufPanel = card.querySelector('.m-suffix-panel');
        const sufRulesWrap = card.querySelector('.m-suffix-rules');
        const sufAddBtn = card.querySelector('.m-suffix-add');
        const sufPreview = card.querySelector('.m-suffix-preview');
        const preview = card.querySelector('.preview-path');
        let debounceTimer = 0;
        let localRules = Array.isArray(m && m.file_suffix_rules)
          ? m.file_suffix_rules.map((r) => ({ ...r }))
          : [];

        const currentBaseEventName = () => {
          if (sel.value && m && Array.isArray(m.existing_folders)) {
            const ef = m.existing_folders.find((x) => x.folder === sel.value);
            if (ef) return String(ef.name || '');
          }
          return inp.value.trim();
        };

        const activePayloadRules = () => {
          if (!sufCb.checked) return localRules.map((r) => ({ ...r, enabled: false }));
          return localRules.map((r) => ({ ...r, enabled: true }));
        };

        let rangeFiles = null;
        let loading = null;
        const refreshCounts = () => {
          if (!sufCb.checked || !localRules.length || !card.isConnected) return;
          const buttons = sufRulesWrap.querySelectorAll('.sr-count');
          if (!rangeFiles) {
            buttons.forEach((btn) => {
              btn.disabled = true;
              btn.textContent = 'Считаю фото и видео…';
            });
            if (loading) return;
            const request = loading = loadRangeFiles(state.session.session_id, mk);
            request.then((files) => {
              if (request !== loading) return;
              rangeFiles = files;
              loading = null;
              refreshCounts();
            }).catch(() => {
              if (request !== loading) return;
              loading = null;
              sufRulesWrap.querySelectorAll('.sr-count').forEach((btn) => {
                btn.disabled = false;
                btn.textContent = 'Не удалось посчитать · Повторить';
                btn.onclick = refreshCounts;
              });
            });
            return;
          }
          buttons.forEach((btn, idx) => {
            const matches = filesInRange(rangeFiles, localRules[idx]);
            const videos = matches.filter((it) => it.is_video).length;
            btn.disabled = !matches.length;
            btn.textContent = `📷 ${matches.length - videos} фото · 🎬 ${videos} видео` +
              (matches.length ? ' · Миниатюры →' : '');
            btn.onclick = () => pickFileRange(mk, null, matches);
          });
        };
        card.addEventListener('refresh-range', () => {
          rangeFiles = loading = null;
          refreshCounts();
        });
        const updateSuffixPreview = () => {
          refreshCounts();
          if (!sufPreview) return;
          if (!sufCb.checked) {
            sufPreview.textContent = '';
            return;
          }
          const base = currentBaseEventName();
          const lines = localRules
            .map((r) => _formatRulePreview(r, base, m && m.min_date))
            .filter(Boolean);
          sufPreview.innerHTML = lines.length
            ? lines.map((ln) => `<div>${esc(ln)}</div>`).join('')
            : '<span class="muted">Введите текст суффикса, чтобы увидеть пример имени файла.</span>';
        };

        const buildPayload = () => ({
          target_folder: sel.value || null,
          event_name: inp.value.trim() || null,
          file_suffix_rules: activePayloadRules(),
        });

        const openMonthPreview = (mediaFilter = 'all') => {
          state.previewScope = 'keep';
          state.previewMedia = mediaFilter;
          document.querySelectorAll('#preview-scope-pills .pill').forEach((p) => {
            p.classList.toggle('active', p.dataset.pscope === 'keep');
          });
          document.querySelectorAll('#preview-media-pills .pill').forEach((p) => {
            p.classList.toggle('active', p.dataset.pmedia === mediaFilter);
          });
          state.previewMonth = mk;
          state.previewOffset = 0;
          switchFoldersTab('preview');
        };
        const updatePreviewText = () => {
          const y = mk.slice(0, 4);
          const fiveStart = Math.floor(Number(y) / 5) * 5;
          if (sel.value) {
            preview.textContent = `→ ${sel.value}`;
          } else {
            const ev = inp.value.trim();
            const safeEv = ev ? ' ' + sanitizeComponent(ev) : '';
            preview.textContent = `→ ${fiveStart}-${fiveStart + 4}\\${y}\\${mk}${safeEv}`;
          }
          updateSuffixPreview();
        };
        const save = async () => {
          clearTimeout(debounceTimer);
          const payload = buildPayload();
          state.pendingFolderSaves.delete(mk);
          await api(`/api/session/${state.session.session_id}/folders`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ month_key: mk, ...payload }),
          });
          if (m) {
            if ((m.selected_folder || '') !== (payload.target_folder || '') ||
                (m.event_name || '') !== (payload.event_name || '')) {
              rangeFiles = loading = null;
            }
            m.event_name = payload.event_name || '';
            m.selected_folder = payload.target_folder || '';
            m.file_suffix_rules = payload.file_suffix_rules;
          }
          updatePreviewText();
        };
        const queueSave = () => {
          updatePreviewText();
          state.pendingFolderSaves.set(mk, buildPayload());
          clearTimeout(debounceTimer);
          debounceTimer = setTimeout(() => { save().catch(() => {}); }, 350);
        };

        const renderRules = () => {
          if (!sufRulesWrap) return;
          sufRulesWrap.innerHTML = localRules
            .map((r, idx) => {
              const isDate = r.mode === 'date';
              const toEnd = isDate ? !r.to_date : (r.to_nnn === null || r.to_nnn === undefined || r.to_nnn === '');
              const delBtn = localRules.length > 1
                ? `<button type="button" class="btn secondary sm sr-del" data-ridx="${idx}" data-tip="Удалить этот диапазон">✕</button>`
                : '';
              const rangeInputs = isDate
                ? `
                  <span class="muted small">с</span>
                  <input type="date" class="sr-from-date" data-ridx="${idx}" value="${esc(r.from_date || '')}">
                  <span class="muted small">по</span>
                  <input type="date" class="sr-to-date" data-ridx="${idx}" value="${esc(r.to_date || '')}" ${toEnd ? 'disabled' : ''}>
                `
                : `
                  <span class="muted small">с №</span>
                  <input type="number" min="1" class="sr-from-nnn" data-ridx="${idx}" value="${esc(r.from_nnn ?? 1)}">
                  <span class="muted small">по №</span>
                  <input type="number" min="1" class="sr-to-nnn" data-ridx="${idx}" value="${esc(r.to_nnn ?? '')}" placeholder="∞" ${toEnd ? 'disabled' : ''}>
                `;
              return `
                <div class="m-suffix-rule" data-ridx="${idx}">
                  <div class="m-suffix-top-row">
                    <input type="text" class="sr-text" data-ridx="${idx}" value="${esc(r.text || '')}" placeholder="Например: поездка в Омск">
                    <select class="sr-mode" data-ridx="${idx}" data-tip="Выбрать правило применения суффикса">
                      <option value="date" ${isDate ? 'selected' : ''}>По дате съёмки</option>
                      <option value="nnn" ${!isDate ? 'selected' : ''}>По номеру файла</option>
                    </select>
                    ${delBtn}
                  </div>
                  <div class="m-suffix-range-row">
                    ${rangeInputs}
                    <label class="m-suffix-end-toggle" data-tip="Применять суффикс до конца месяца">
                      <input type="checkbox" class="sr-to-end" data-ridx="${idx}" ${toEnd ? 'checked' : ''}>
                      <span>до конца</span>
                    </label>
                  </div>
                  ${isDate ? '' : `
                    <div class="muted small">Номер — первые цифры имени в архиве. Например, 012 означает № 12. Оба края диапазона включены.</div>
                    <button type="button" class="btn secondary sm sr-pick" data-ridx="${idx}">Выбрать первый и последний файл по миниатюрам</button>
                  `}
                  <button type="button" class="btn secondary sm sr-count" disabled>Считаю фото и видео…</button>
                </div>
              `;
            })
            .join('');

          sufRulesWrap.querySelectorAll('.sr-pick').forEach((el) => {
            el.addEventListener('click', () => {
              const rule = localRules[Number(el.dataset.ridx)];
              pickFileRange(mk, (from, to) => {
                rule.from_nnn = from;
                rule.to_nnn = to;
                renderRules();
                queueSave();
              });
            });
          });
          sufRulesWrap.querySelectorAll('.sr-text').forEach((el) => {
            el.addEventListener('input', () => {
              localRules[Number(el.dataset.ridx)].text = el.value;
              queueSave();
            });
            el.addEventListener('change', () => { save().catch(() => {}); });
          });
          sufRulesWrap.querySelectorAll('.sr-mode').forEach((el) => {
            el.addEventListener('change', () => {
              const r = localRules[Number(el.dataset.ridx)];
              r.mode = el.value === 'date' ? 'date' : 'nnn';
              if (r.mode === 'date' && !r.from_date) {
                r.from_date = (m && m.min_date) || `${mk}-01`;
                r.to_date = r.from_date;
              }
              if (r.mode === 'nnn' && !r.from_nnn) r.from_nnn = (m && m.start_nnn) || 1;
              renderRules();
              updateSuffixPreview();
              save().catch(() => {});
            });
          });
          sufRulesWrap.querySelectorAll('.sr-from-nnn').forEach((el) => {
            el.addEventListener('input', () => {
              const v = el.value ? Math.max(1, Number(el.value)) : 1;
              const r = localRules[Number(el.dataset.ridx)];
              if (r.to_nnn != null && (r.to_nnn === r.from_nnn || r.to_nnn < v)) {
                r.to_nnn = v;
                el.closest('.m-suffix-rule').querySelector('.sr-to-nnn').value = v;
              }
              r.from_nnn = v;
              queueSave();
            });
          });
          sufRulesWrap.querySelectorAll('.sr-to-nnn').forEach((el) => {
            el.addEventListener('input', () => {
              const r = localRules[Number(el.dataset.ridx)];
              r.to_nnn = el.value ? Math.max(1, Number(el.value)) : null;
              queueSave();
            });
          });
          sufRulesWrap.querySelectorAll('.sr-from-date').forEach((el) => {
            el.addEventListener('change', () => {
              const r = localRules[Number(el.dataset.ridx)];
              const end = el.closest('.m-suffix-rule').querySelector('.sr-to-date');
              if (!end.disabled && (!r.to_date || r.to_date === r.from_date || r.to_date < el.value)) {
                r.to_date = el.value;
                end.value = el.value;
              }
              r.from_date = el.value;
              updateSuffixPreview();
              save().catch(() => {});
            });
          });
          sufRulesWrap.querySelectorAll('.sr-to-date').forEach((el) => {
            el.addEventListener('change', () => {
              const r = localRules[Number(el.dataset.ridx)];
              if (!el.value || el.value < r.from_date) el.value = r.from_date;
              r.to_date = el.value;
              updateSuffixPreview();
              save().catch(() => {});
            });
          });
          sufRulesWrap.querySelectorAll('.sr-to-end').forEach((el) => {
            el.addEventListener('change', () => {
              const idx = Number(el.dataset.ridx);
              const r = localRules[idx];
              if (r.mode === 'date') {
                r.to_date = el.checked ? '' : (r.from_date || (m && m.min_date) || `${mk}-01`);
              } else {
                r.to_nnn = el.checked ? null : ((m && m.end_nnn) || r.from_nnn || 1);
              }
              renderRules();
              updateSuffixPreview();
              save().catch(() => {});
            });
          });
          sufRulesWrap.querySelectorAll('.sr-del').forEach((el) => {
            el.addEventListener('click', () => {
              localRules.splice(Number(el.dataset.ridx), 1);
              renderRules();
              updateSuffixPreview();
              save().catch(() => {});
            });
          });
        };

        if (sufCb.checked) {
          if (!localRules.length && m) localRules = [_defaultSuffixRule(m)];
          renderRules();
          updateSuffixPreview();
        }

        sel.addEventListener('change', save);
        inp.addEventListener('change', save);
        inp.addEventListener('input', queueSave);
        sufCb.addEventListener('change', () => {
          sufPanel.classList.toggle('hidden', !sufCb.checked);
          if (sufCb.checked) {
            if (!localRules.length && m) localRules = [_defaultSuffixRule(m)];
            renderRules();
            const firstTxt = sufRulesWrap.querySelector('.sr-text');
            if (firstTxt && !firstTxt.value) firstTxt.focus();
          }
          updateSuffixPreview();
          save().catch(() => {});
        });
        if (sufAddBtn) {
          sufAddBtn.addEventListener('click', () => {
            if (m) localRules.push(_defaultSuffixRule(m));
            renderRules();
            updateSuffixPreview();
            const allTxt = sufRulesWrap.querySelectorAll('.sr-text');
            if (allTxt.length) allTxt[allTxt.length - 1].focus();
          });
        }
        const sugBtn = card.querySelector('.m-use-suggest');
        if (sugBtn && m && m.suggested_name) {
          sugBtn.addEventListener('click', async () => {
            sel.value = '';
            inp.value = m.suggested_name;
            updatePreviewText();
            await save();
            toast(`Подставлено название «${m.suggested_name}»`);
          });
        }
        const useKidsBtn = card.querySelector('.m-use-kids');
        if (useKidsBtn && m && m.kids_age_suggestion) {
          useKidsBtn.addEventListener('click', async () => {
            sel.value = '';
            inp.value = m.kids_age_suggestion;
            updatePreviewText();
            await save();
            toast(`Подставлено название «${m.kids_age_suggestion}»`);
          });
        }
        card.querySelector('.m-open-preview').addEventListener('click', () => openMonthPreview('all'));
        const vidBtn = card.querySelector('.m-open-videos');
        if (vidBtn) vidBtn.addEventListener('click', () => openMonthPreview('video'));
        card.querySelectorAll('.month-thumb-wrap').forEach((wrap) => {
          wrap.addEventListener('click', () => openMonthPreview('all'));
        });
      });
    }

    if (state.foldersTab === 'preview') {
      await loadApplyPreview(state.previewOffset);
    }
  }

  // ==================== HISTORY & TRASH ====================

  function runTime(iso) {
    return iso ? new Date(iso).toLocaleString('ru-RU') : 'Нет отметки';
  }

  async function loadRuns() {
    const data = await api('/api/runs');
    const runs = data.runs || [];
    const wrap = $('runs-table-wrap');
    if (!runs.length) {
      wrap.innerHTML = '<div class="empty-state">Запусков переноса пока нет.</div>';
      return;
    }
    wrap.innerHTML = `
      <table>
        <thead>
          <tr>
            <th>Перенос · местное время</th>
            <th>В архив</th>
            <th>Куда перенесено</th>
            <th>В корзину</th>
            <th>Размер корзины</th>
            <th>Статус</th>
            <th>Действия</th>
          </tr>
        </thead>
        <tbody>
          ${runs
            .map((r) => {
              const end = r.finished_at || r.estimated_finish;
              const approx = !r.finished_at && end ? '≈ ' : '';
              const duration = end ? fmtElapsed((Date.parse(end) - Date.parse(r.created_at)) / 1000) : '';
              const timeline = (r.merges || []).map((op) =>
                `<div class="merge-entry"><time>${runTime(op.finished_at)}</time>
                <span>${op.status === 'failed' ? 'Ошибка · ' : ''}${esc(op.name)}</span></div>`
              ).join('');
              const canUndo = r.status === 'applied' || r.status === 'partial' || r.status === 'cancelled';
              const canEmpty = r.trash_exists && r.status !== 'purged' && r.status !== 'undone' && r.status !== 'running';
              const statusRu = { applied: 'применён', partial: 'частично', cancelled: 'отменён', undone: 'откачен', purged: 'корзина очищена', running: 'выполняется' }[r.status] || r.status;
              const mp = r.moved_photos || 0;
              const mv = r.moved_videos || 0;
              const tp = r.trashed_photos || 0;
              const tv = r.trashed_videos || 0;
              const movedSub = (mp || mv)
                ? `<div class="run-cell-sub">📷 ${mp} · 🎬 ${mv}${r.concat_merged_count ? ` (скл. ${r.concat_merged_count})` : ''}</div>`
                : '';
              const trashedSub = (tp || tv)
                ? `<div class="run-cell-sub">📷 ${tp} · 🎬 ${tv}</div>`
                : '';
              const folders = r.target_folders || [];
              let foldersHtml = '<span class="muted small">—</span>';
              if (folders.length) {
                const shown = folders.slice(0, 3).map(
                  (f) => `<span class="run-folder-pill" title="${esc(f.folder)} (${f.count} ф.)">${esc(f.folder)} · ${f.count}</span>`
                ).join('');
                const more = folders.length > 3
                  ? `<span class="muted small" title="${esc(folders.slice(3).map((f) => `${f.folder} (${f.count})`).join('\n'))}">+${folders.length - 3} ещё</span>`
                  : '';
                foldersHtml = `<div class="run-folders-list">${shown}${more}</div>`;
              }
              return `
                <tr>
                  <td class="run-times" title="ID запуска ${esc(r.run_id)}">
                    <div>Начало · ${runTime(r.created_at)}</div>
                    <strong>Конец · ${r.status === 'running' ? 'в работе' : approx + runTime(end)}</strong>
                    ${duration ? `<div>Длительность · ${approx}${duration}</div>` : ''}
                    ${approx ? '<div class="run-cell-sub">По времени записи manifest.json</div>' : ''}
                  </td>
                  <td><strong>${r.moved_count}</strong>${movedSub}</td>
                  <td>${foldersHtml}</td>
                  <td><strong>${r.trashed_count}</strong>${trashedSub}</td>
                  <td>${fmtBytes(r.live_trash_bytes)}</td>
                  <td><span class="badge ${esc(r.status)}">${esc(statusRu)}</span></td>
                  <td>
                    <div style="display:flex; gap:6px; flex-wrap:wrap;">
                      ${canUndo ? `<button type="button" class="btn secondary sm" data-undo="${esc(r.run_id)}" data-tip="Вернуть все файлы этого запуска на исходные места и удалить склеенные видео">↩ Откатить</button>` : ''}
                      ${canEmpty ? `<button type="button" class="btn danger sm" data-empty="${esc(r.run_id)}" data-sz="${r.live_trash_bytes}" data-dir="${esc(r.trash_dir)}" data-tip="Окончательно удалить папку корзины этого запуска, освободив место (откат станет невозможен)">🗑 Очистить корзину</button>` : ''}
                    </div>
                  </td>
                </tr>
                ${timeline ? `<tr><td colspan="7"><details class="merge-history">
                  <summary>Склейки · ${r.merges.length} · ${r.finished_at ? 'время завершения каждого файла' : 'время отдельных файлов не записано'}</summary>
                  <div>${timeline}</div>
                </details></td></tr>` : ''}
              `;
            })
            .join('')}
        </tbody>
      </table>
    `;

    wrap.querySelectorAll('[data-undo]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.undo;
        if (!(await confirmDialog('Откатить перенос?', `Все файлы запуска ${rid} вернутся на исходные места.`))) return;
        await api(`/api/runs/${encodeURIComponent(rid)}/undo`, { method: 'POST' });
        startPolling();
      });
    });

    wrap.querySelectorAll('[data-empty]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const rid = btn.dataset.empty;
        const sz = fmtBytes(btn.dataset.sz);
        const dir = btn.dataset.dir;
        if (!(await confirmDialog('Очистить корзину безвозвратно?', `Папка:\n${dir}\n\nБудет освобождено: ${sz}. Откат после этого станет невозможен.`))) return;
        const res = await api(`/api/runs/${encodeURIComponent(rid)}/empty-trash`, { method: 'POST' });
        toast(`Корзина очищена, освобождено ${fmtBytes(res.freed_bytes)}`);
        await loadRuns();
      });
    });
  }

  // ==================== LIGHTBOX ====================

  function _renderLightboxCurrent() {
    const lb = $('lightbox');
    const c = $('lb-content');
    const file = state.lbList && state.lbIdx >= 0 ? state.lbList[state.lbIdx] : state.lbCurrentFile;
    if (!file) return;
    const isTrash = file.op_type === 'trash' || file.effective_action === 'trash';
    lb.classList.toggle('lb-is-trash', isTrash);
    const trashBanner = $('lb-trash-banner');
    if (trashBanner) trashBanner.classList.toggle('hidden', !isTrash);
    if (isBrokenItem(file)) {
      c.innerHTML = `<div class="lb-broken"><strong>⚠ Файл повреждён или пуст</strong><div class="muted small">${esc(baseName(file.path))} · ${fmtBytes(file.size)}<br>${esc(file.reason || 'Не удалось декодировать изображение')}</div></div>`;
    } else if (file.is_video) {
      c.innerHTML = `<video controls autoplay src="${mediaUrl(file.path)}"></video>`;
    } else {
      c.innerHTML = `<img src="${viewImageUrl(file.path)}" alt="">`;
    }
    const posStr = (state.lbList && state.lbList.length > 1) ? `[${state.lbIdx + 1}/${state.lbList.length}] ` : '';
    if (file._fromPreview) {
      const fLbl = file.dst_folder ? `${file.dst_folder}\\` : '';
      $('lb-caption').textContent = `${posStr}${file.dst_name} · ${fLbl} · ${fmtBytes(file.size)} · ← ${file.src_name}`;
    } else {
      $('lb-caption').textContent = `${posStr}${baseName(file.path)} · ${fmtBytes(file.size)} · ${file.reason || ''}`;
    }

    const badgesEl = $('lb-badges');
    if (badgesEl) {
      const pills = [];
      if (file._fromPreview) {
        if (file.op_type === 'trash') pills.push('<span class="lb-pill trash">🗑 В корзину</span>');
        else if (file.op_type === 'concat') pills.push(`<span class="lb-pill concat">🎬 Склейка (${file.clip_count || 0})</span>`);
        else if (file.is_companion) pills.push('<span class="lb-pill keep">Пара · архив</span>');
        else pills.push('<span class="lb-pill keep">В архив</span>');
      } else if (isTrash) {
        pills.push('<span class="lb-pill trash">🗑 В корзину</span>');
      }
      if (file.is_video) {
        const durTxt = file.duration_sec != null ? ` · ${fmtDur(file.duration_sec)}` : '';
        pills.push(`<span class="lb-pill video">🎬 ВИДЕО${durTxt}</span>`);
      }
      if (file.tz_differs && file.tz_diff_label) {
        const hm = file.tz_local_hm && file.tz_home_hm ? ` (${file.tz_local_hm} · дома ${file.tz_home_hm})` : '';
        pills.push(`<span class="lb-pill tz">🌍 ${esc(file.tz_diff_label)}${esc(hm)}</span>`);
      }
      if (file.from_series) {
        pills.push(`<span class="lb-pill series">◈ Из серии${file.series_reviewed ? ' · проверено' : ' · авто'}</span>`);
      }
      badgesEl.innerHTML = pills.join('');
      badgesEl.classList.toggle('hidden', pills.length === 0);
    }

    const prevBtn = $('lb-prev');
    const nextBtn = $('lb-next');
    const hasList = Array.isArray(state.lbList) && state.lbList.length > 1;
    prevBtn.classList.toggle('hidden', !hasList);
    nextBtn.classList.toggle('hidden', !hasList);
    if (hasList) {
      prevBtn.disabled = state.lbIdx <= 0;
      nextBtn.disabled = state.lbIdx >= state.lbList.length - 1;
    }

    const actWrap = $('lb-actions');
    const toggleBtn = $('lb-toggle-action');
    const ccWrap = $('lb-concat-actions');
    const isConcat = Boolean(file._concatGid);
    const isUnassigned = Boolean(file._unassignedVideo);
    const previewLocked = Boolean(file._fromPreview && (file.op_type === 'concat' || file.is_companion));
    const canToggle = !isConcat && !isUnassigned && !previewLocked && file.item_id != null && state.lbOnChange != null;
    actWrap.classList.toggle('hidden', !canToggle);
    if (canToggle) {
      const isKeep = file.effective_action === 'keep';
      toggleBtn.className = `btn sm ${isKeep ? 'danger' : 'success'}`;
      toggleBtn.textContent = isKeep ? '🗑 В корзину (Space)' : '✓ Оставить (Space)';
    }
    if (ccWrap) {
      ccWrap.classList.toggle('hidden', !(isConcat || isUnassigned));
      if (isConcat || isUnassigned) {
        _syncLightboxConcatControls(file);
      }
    }
    lb.classList.remove('hidden');
  }

  function _syncLightboxConcatControls(file) {
    const isConcat = Boolean(file._concatGid);
    const hasList = Array.isArray(state.lbList) && state.lbList.length > 1;
    const leftBtn = $('lb-cc-left');
    const rightBtn = $('lb-cc-right');
    const togBtn = $('lb-cc-toggle');
    const detBtn = $('lb-cc-detach');
    if (leftBtn) {
      leftBtn.classList.toggle('hidden', !isConcat);
      leftBtn.disabled = !hasList || state.lbIdx <= 0;
    }
    if (rightBtn) {
      rightBtn.classList.toggle('hidden', !isConcat);
      rightBtn.disabled = !hasList || state.lbIdx >= state.lbList.length - 1;
    }
    if (detBtn) detBtn.classList.toggle('hidden', !isConcat);
    if (togBtn) {
      togBtn.classList.toggle('hidden', !isConcat);
      if (isConcat) {
        const inc = Boolean(file.included);
        togBtn.className = `btn sm ${inc ? 'success' : 'secondary'}`;
        togBtn.textContent = inc ? '✓ Включён' : '✕ Исключён';
      }
    }
    const posStr = (state.lbList && state.lbList.length > 1) ? `[${state.lbIdx + 1}/${state.lbList.length}] ` : '';
    $('lb-caption').textContent = `${posStr}${baseName(file.path)} · ${fmtBytes(file.size)} · ${file.reason || ''}`;
  }

  function _advanceLightboxAfterRemove(groupDeleted) {
    if (groupDeleted || !Array.isArray(state.lbList)) {
      closeLightbox();
      return;
    }
    state.lbList.splice(state.lbIdx, 1);
    if (!state.lbList.length) {
      closeLightbox();
      return;
    }
    if (state.lbIdx >= state.lbList.length) state.lbIdx = state.lbList.length - 1;
    _renderLightboxCurrent();
  }

  function openLightbox(file, list = null, idx = -1, onChange = null) {
    if (!file) return;
    hideTooltip();
    state.lbCurrentFile = file;
    state.lbList = Array.isArray(list) ? list : null;
    state.lbIdx = idx;
    state.lbOnChange = onChange;
    _renderLightboxCurrent();
  }

  function closeLightbox() {
    const lb = $('lightbox');
    lb.classList.add('hidden');
    lb.classList.remove('lb-is-trash');
    const trashBanner = $('lb-trash-banner');
    if (trashBanner) trashBanner.classList.add('hidden');
    $('lb-content').innerHTML = '';
    state.lbCurrentFile = null;
    if (state.rangeDialog) {
      state.rangeDialog.showModal();
      state.rangeDialog = null;
    }
    state.lbList = null;
    state.lbIdx = -1;
    state.lbOnChange = null;
  }

  async function toggleLightboxItemAction() {
    const file = state.lbList && state.lbIdx >= 0 ? state.lbList[state.lbIdx] : state.lbCurrentFile;
    if (!file || file.item_id == null || !state.lbOnChange) return;
    if (file._fromPreview && (file.op_type === 'concat' || file.is_companion)) return;
    const next = file.effective_action === 'keep' ? 'trash' : 'keep';
    file.user_action = next;
    file.effective_action = next;
    if (file._fromPreview) {
      file.op_type = next === 'trash' ? 'trash' : 'move';
      _renderLightboxCurrent();
      await state.lbOnChange(state.lbIdx, next);
      return;
    }
    state.lbOnChange(state.lbIdx, next);
    _renderLightboxCurrent();
    await saveDecisions([{ item_id: file.item_id, action: next }]);
  }

  function stepLightbox(delta) {
    if (!state.lbList || state.lbIdx < 0) return;
    const nextIdx = state.lbIdx + delta;
    if (nextIdx < 0 || nextIdx >= state.lbList.length) return;
    state.lbIdx = nextIdx;
    _renderLightboxCurrent();
  }

  // ==================== SPLIT 2-PHOTO SYNCHRONIZED COMPARE ====================

  function getFaceAnchor(file) {
    if (!state.cmpFaceMode || !file || !Array.isArray(file.face_bbox) || file.face_bbox.length !== 4) {
      return { x: 0.5, y: 0.5 };
    }
    const [x1, y1, x2, y2] = file.face_bbox.map(Number);
    const ax = (x1 + x2) / 2;
    const ay = y1 + (y2 - y1) * 0.38; // прямо по уровню глаз!
    return {
      x: Math.max(0.05, Math.min(0.95, ax)),
      y: Math.max(0.05, Math.min(0.95, ay)),
    };
  }

  function openCompare(idxA = 0, idxB = 1) {
    hideTooltip();
    const g = state.seriesGroups[state.seriesIndex];
    if (!g || g.files.length < 2) {
      if (g && g.files[0]) openLightbox(g.files[0]);
      return;
    }
    state.cmpOpen = true;
    state.cmpIdxA = Math.min(idxA, g.files.length - 1);
    state.cmpIdxB = Math.min(idxB, g.files.length - 1);
    if (state.cmpIdxA === state.cmpIdxB) {
      state.cmpIdxB = (state.cmpIdxA + 1) % g.files.length;
    }
    state.cmpPanX = 0;
    state.cmpPanY = 0;
    document.body.classList.add('cmp-open');
    $('compare-modal').classList.remove('hidden');
    renderCompare();
  }

  function closeCompare() {
    state.cmpOpen = false;
    document.body.classList.remove('cmp-open');
    $('compare-modal').classList.add('hidden');
  }

  function formatCmpHead(file, slotLabel) {
    const isKeep = file.effective_action === 'keep';
    const badges = [];
    if (file.face_sharpness != null) {
      badges.push(`<span class="m-badge ${file.face_sharpness >= 180 ? 'good' : file.face_sharpness < 80 ? 'bad' : ''}">Лицо: ${Math.round(file.face_sharpness)}</span>`);
    }
    if (file.face_count > 0) {
      badges.push(file.eyes_closed ? '<span class="m-badge bad">⚠ Глаза закрыты</span>' : '<span class="m-badge good">Глаза открыты</span>');
    }
    if (file.width && file.height) badges.push(`<span class="m-badge">${file.width}×${file.height}</span>`);
    badges.push(`<span class="m-badge">${fmtBytes(file.size)}</span>`);
    if (file.tz_differs) badges.push(tzBadgeHtml(file, 'meta'));
    return `
      <div style="display:flex; align-items:center; gap:6px; min-width:0;">
        <span class="m-badge" style="background:var(--accent); color:#fff;">${slotLabel}</span>
        <strong class="truncate" style="max-width:220px;" title="${esc(file.path)}">${esc(baseName(file.path))}</strong>
      </div>
      <div style="display:flex; align-items:center; gap:5px; flex-wrap:wrap;">
        ${badges.join('')}
        <span class="badge ${isKeep ? 'applied' : 'undone'}" style="${isKeep ? '' : 'background:var(--red-bg); color:var(--red-text); border-color:var(--red-border);'}">${isKeep ? '👑 Оставить' : '🗑 В корзину'}</span>
      </div>
    `;
  }

  function renderCompare() {
    const g = state.seriesGroups[state.seriesIndex];
    if (!g || !state.cmpOpen) return;
    const fA = g.files[state.cmpIdxA];
    const fB = g.files[state.cmpIdxB];
    const revCount = state.seriesGroups.filter((x) => x.reviewed).length;
    const remCount = state.seriesGroups.length - revCount;
    const keepInSeries = g.files.filter((x) => x.effective_action === 'keep').length;
    const trashInSeries = g.files.length - keepInSeries;

    $('cmp-title').textContent = `Серия ${state.seriesIndex + 1} из ${state.seriesGroups.length} · Сравнение 2 фото`;
    $('cmp-rem').textContent = `${remCount > 0 ? `Осталось разобрать серий: ${remCount}` : 'Все серии просмотрены ✓'} · Кадров в серии: ${g.files.length} (остаётся: ${keepInSeries}, в корзину: ${trashInSeries})`;
    $('cmp-series-progress').style.width = `${Math.round((revCount / Math.max(1, state.seriesGroups.length)) * 100)}%`;
    $('cmp-prev-series').disabled = state.seriesIndex <= 0;
    $('cmp-next-series-nav').disabled = state.seriesIndex >= state.seriesGroups.length - 1;
    $('cmp-zoom-label').textContent = `${Math.round(state.cmpZoom * 100)}%`;
    $('cmp-mode-btn').textContent = state.cmpFaceMode ? '🎯 Фокус на лицах/глазах' : '📐 Одинаковые координаты';
    $('cmp-mode-btn').classList.toggle('active-mode', state.cmpFaceMode);

    $('cmp-pane-a').className = `cmp-pane ${fA.effective_action === 'keep' ? 'keep' : 'trash'}`;
    $('cmp-pane-b').className = `cmp-pane ${fB.effective_action === 'keep' ? 'keep' : 'trash'}`;
    $('cmp-head-a').innerHTML = formatCmpHead(fA, `A · #${state.cmpIdxA + 1}`);
    $('cmp-head-b').innerHTML = formatCmpHead(fB, `B · #${state.cmpIdxB + 1}`);

    const imgA = $('cmp-img-a');
    const imgB = $('cmp-img-b');
    const srcA = viewImageUrl(fA.path);
    const srcB = viewImageUrl(fB.path);
    if (imgA.dataset.src !== srcA) {
      imgA.dataset.src = srcA;
      imgA.onload = () => scheduleCompareTransform();
      imgA.src = srcA;
    }
    if (imgB.dataset.src !== srcB) {
      imgB.dataset.src = srcB;
      imgB.onload = () => scheduleCompareTransform();
      imgB.src = srcB;
    }

    const strip = $('cmp-filmstrip');
    strip.innerHTML = g.files
      .map((f, i) => {
        const slot = i === state.cmpIdxA ? 'A' : i === state.cmpIdxB ? 'B' : '';
        const isKeep = f.effective_action === 'keep';
        return `
          <div class="cmp-thumb ${isKeep ? 'keep' : 'trash'}" data-cidx="${i}" title="Клик → B, Shift+клик → A">
            <img src="${thumbUrl(f.path, f.is_video, 320)}" alt="">
            ${slot ? `<span class="cmp-slot">${slot}</span>` : ''}
            <button type="button" class="cmp-strip-status ${isKeep ? 'keep' : 'trash'}" data-strip-toggle="${i}" title="${isKeep ? 'Остаётся в архиве (клик — убрать в корзину)' : 'В корзину (клик — оставить в архиве)'}">${isKeep ? '✓' : '🗑'}</button>
          </div>
        `;
      })
      .join('');
    strip.querySelectorAll('[data-strip-toggle]').forEach((btn) => {
      btn.addEventListener('click', async (ev) => {
        ev.stopPropagation();
        await toggleSeriesItem(Number(btn.dataset.stripToggle));
        renderCompare();
      });
    });
    strip.querySelectorAll('.cmp-thumb').forEach((el) => {
      el.addEventListener('click', (ev) => {
        const i = Number(el.dataset.cidx);
        if (ev.shiftKey) state.cmpIdxA = i;
        else state.cmpIdxB = i;
        state.cmpPanX = 0;
        state.cmpPanY = 0;
        renderCompare();
      });
    });

    scheduleCompareTransform();
  }

  function scheduleCompareTransform() {
    if (state.cmpRaf) return;
    state.cmpRaf = requestAnimationFrame(() => {
      state.cmpRaf = 0;
      applyCompareTransform('a', state.cmpIdxA);
      applyCompareTransform('b', state.cmpIdxB);
    });
  }

  function applyCompareTransform(side, idx) {
    const g = state.seriesGroups[state.seriesIndex];
    if (!g) return;
    const file = g.files[idx];
    const vp = $(`cmp-vp-${side}`);
    const img = $(`cmp-img-${side}`);
    if (!vp || !img || !img.naturalWidth || !img.naturalHeight) return;

    const vw = vp.clientWidth;
    const vh = vp.clientHeight;
    if (vw <= 0 || vh <= 0) return;

    const iw = img.naturalWidth;
    const ih = img.naturalHeight;
    const fitScale = Math.min(vw / iw, vh / ih);
    const scale = fitScale * state.cmpZoom;
    const anchor = getFaceAnchor(file);

    const dispW = iw * scale;
    const dispH = ih * scale;
    const tx = vw / 2 - anchor.x * dispW + state.cmpPanX * vw;
    const ty = vh / 2 - anchor.y * dispH + state.cmpPanY * vh;

    img.style.width = `${iw}px`;
    img.style.height = `${ih}px`;
    img.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${scale})`;
  }

  function setCmpZoom(nextZoom) {
    state.cmpZoom = Math.max(1.0, Math.min(8.0, nextZoom));
    $('cmp-zoom-label').textContent = `${Math.round(state.cmpZoom * 100)}%`;
    saveCmpPrefs();
    scheduleCompareTransform();
  }

  function bindCompareInteractions() {
    let dragging = false;
    let startX = 0;
    let startY = 0;
    let origPanX = 0;
    let origPanY = 0;
    let activeVp = null;

    ['cmp-vp-a', 'cmp-vp-b'].forEach((id) => {
      const vp = $(id);
      vp.addEventListener('pointerdown', (ev) => {
        dragging = true;
        activeVp = vp;
        startX = ev.clientX;
        startY = ev.clientY;
        origPanX = state.cmpPanX;
        origPanY = state.cmpPanY;
        vp.classList.add('dragging');
        vp.setPointerCapture(ev.pointerId);
      });
      vp.addEventListener('pointermove', (ev) => {
        if (!dragging || !activeVp) return;
        const w = Math.max(1, activeVp.clientWidth);
        const h = Math.max(1, activeVp.clientHeight);
        state.cmpPanX = origPanX + (ev.clientX - startX) / w;
        state.cmpPanY = origPanY + (ev.clientY - startY) / h;
        scheduleCompareTransform();
      });
      const endDrag = () => {
        dragging = false;
        if (activeVp) activeVp.classList.remove('dragging');
        activeVp = null;
      };
      vp.addEventListener('pointerup', endDrag);
      vp.addEventListener('pointercancel', endDrag);
      vp.addEventListener('dblclick', () => {
        state.cmpPanX = 0;
        state.cmpPanY = 0;
        scheduleCompareTransform();
      });
      vp.addEventListener('wheel', (ev) => {
        ev.preventDefault();
        const factor = ev.deltaY < 0 ? 1.18 : 1 / 1.18;
        setCmpZoom(state.cmpZoom * factor);
      }, { passive: false });
    });

    window.addEventListener('resize', () => {
      if (state.cmpOpen) scheduleCompareTransform();
    });

    document.querySelectorAll('[data-czoom]').forEach((b) => {
      b.addEventListener('click', () => setCmpZoom(Number(b.dataset.czoom)));
    });
    $('cmp-mode-btn').addEventListener('click', () => {
      state.cmpFaceMode = !state.cmpFaceMode;
      state.cmpPanX = 0;
      state.cmpPanY = 0;
      saveCmpPrefs();
      renderCompare();
    });
    $('cmp-close').addEventListener('click', closeCompare);
    $('cmp-pick-a').addEventListener('click', async () => {
      await pickSeriesWinner(state.cmpIdxA);
      renderCompare();
    });
    $('cmp-toggle-a').addEventListener('click', async () => {
      await toggleSeriesItem(state.cmpIdxA);
      renderCompare();
    });
    $('cmp-pick-b').addEventListener('click', async () => {
      await pickSeriesWinner(state.cmpIdxB);
      renderCompare();
    });
    if ($('cmp-toggle-b')) {
      $('cmp-toggle-b').addEventListener('click', async () => {
        await toggleSeriesItem(state.cmpIdxB);
        renderCompare();
      });
    }
    if ($('cmp-next-b')) {
      $('cmp-next-b').addEventListener('click', () => {
        const g = state.seriesGroups[state.seriesIndex];
        if (!g || g.files.length < 2) return;
        let nextB = (state.cmpIdxB + 1) % g.files.length;
        if (nextB === state.cmpIdxA && g.files.length > 2) {
          nextB = (nextB + 1) % g.files.length;
        }
        state.cmpIdxB = nextB;
        renderCompare();
      });
    }
    $('cmp-keep-both').addEventListener('click', async () => {
      const g = state.seriesGroups[state.seriesIndex];
      if (!g) return;
      const fA = g.files[state.cmpIdxA];
      const fB = g.files[state.cmpIdxB];
      fA.user_action = 'keep'; fA.effective_action = 'keep';
      fB.user_action = 'keep'; fB.effective_action = 'keep';
      g.reviewed = true;
      await saveDecisions([
        { item_id: fA.item_id, action: 'keep' },
        { item_id: fB.item_id, action: 'keep' },
      ]);
      renderCurrentSeries();
      renderCompare();
    });
    $('cmp-trash-b-next').addEventListener('click', async () => {
      const g = state.seriesGroups[state.seriesIndex];
      if (!g) return;
      const fB = g.files[state.cmpIdxB];
      fB.user_action = 'trash'; fB.effective_action = 'trash';
      g.reviewed = true;
      await saveDecisions([{ item_id: fB.item_id, action: 'trash' }]);
      renderCurrentSeries();
      // Ищем следующий кадр в серии, не равный A
      const nextB = (state.cmpIdxB + 1) % g.files.length;
      if (nextB !== state.cmpIdxA && g.files.length > 2) {
        state.cmpIdxB = nextB;
        renderCompare();
      } else {
        await approveCurrentSeriesAndNext();
        if (state.seriesIndex < state.seriesGroups.length) openCompare(0, 1);
        else closeCompare();
      }
    });
    $('cmp-next-series').addEventListener('click', async () => {
      await approveCurrentSeriesAndNext();
      const g = state.seriesGroups[state.seriesIndex];
      if (g && g.files.length >= 2) openCompare(0, 1);
      else closeCompare();
    });
    $('cmp-keep-series').addEventListener('click', async () => {
      await setAllInSeries('keep');
      toast('Вся серия оставлена в архиве');
      if (state.seriesIndex < state.seriesGroups.length - 1) {
        state.seriesIndex++;
        renderCurrentSeries();
        const g = state.seriesGroups[state.seriesIndex];
        if (g && g.files.length >= 2) openCompare(0, 1);
        else closeCompare();
      } else {
        closeCompare();
      }
    });
    $('cmp-trash-series').addEventListener('click', async () => {
      await setAllInSeries('trash');
      toast('Вся серия отправлена в корзину');
      if (state.seriesIndex < state.seriesGroups.length - 1) {
        state.seriesIndex++;
        renderCurrentSeries();
        const g = state.seriesGroups[state.seriesIndex];
        if (g && g.files.length >= 2) openCompare(0, 1);
        else closeCompare();
      } else {
        closeCompare();
      }
    });
    $('cmp-prev-series').addEventListener('click', () => {
      if (state.seriesIndex > 0) {
        state.seriesIndex--;
        renderCurrentSeries();
        openCompare(0, 1);
      }
    });
    $('cmp-next-series-nav').addEventListener('click', () => {
      if (state.seriesIndex < state.seriesGroups.length - 1) {
        state.seriesIndex++;
        renderCurrentSeries();
        openCompare(0, 1);
      }
    });
  }

  // ==================== EVENTS & HOTKEYS ====================

  function bindEvents() {
    document.querySelectorAll('.step-btn').forEach((b) => {
      b.addEventListener('click', () => {
        if (b.dataset.view === 'folders') tryGoFolders();
        else switchView(b.dataset.view);
      });
    });
    document.querySelectorAll('.subtab[data-tab]').forEach((b) => {
      b.addEventListener('click', () => switchReviewTab(b.dataset.tab));
    });
    document.querySelectorAll('#preset-group .seg-btn').forEach((b) => {
      b.addEventListener('click', () => setPresetUI(b.dataset.mode));
    });
    document.querySelectorAll('.stat-card[data-jump]').forEach((card) => {
      card.addEventListener('click', () => {
        const j = card.dataset.jump;
        if (j === 'folders') tryGoFolders();
        else { switchView('review'); switchReviewTab(j); }
      });
    });

    $('btn-save-cfg').addEventListener('click', saveConfig);
    $('btn-scan').addEventListener('click', async () => {
      const ok = await saveConfig();
      if (!ok) return;
      try {
        await api('/api/scan', { method: 'POST' });
        startPolling();
      } catch (e) {
        toast(e.message);
      }
    });
    $('btn-cancel-task').addEventListener('click', async () => {
      await api('/api/task/cancel', { method: 'POST' });
    });
    $('btn-go-review').addEventListener('click', () => { switchView('review'); switchReviewTab('series'); });
    $('btn-go-folders').addEventListener('click', () => tryGoFolders());
    $('btn-to-folders').addEventListener('click', () => tryGoFolders());
    $('btn-review-next-step').addEventListener('click', (ev) => {
      const target = ev.currentTarget.dataset.targetTab;
      if (target === '__folders__') tryGoFolders();
      else if (target) switchReviewTab(target);
    });

    // Theme switcher
    document.querySelectorAll('[data-theme-pick]').forEach((b) => {
      b.addEventListener('click', () => applyTheme(b.dataset.themePick));
    });

    // Global banner controls
    $('gb-cancel').addEventListener('click', async () => {
      await api('/api/task/cancel', { method: 'POST' });
    });
    $('gb-log-toggle').addEventListener('click', () => {
      $('gb-log').classList.toggle('hidden');
    });

    // Scroll to top button
    const scrollBtn = $('btn-scroll-top');
    window.addEventListener('scroll', () => {
      scrollBtn.classList.toggle('hidden', window.scrollY < 350);
    }, { passive: true });
    scrollBtn.addEventListener('click', () => {
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });

    // Convenient navigation links
    $('btn-back-start').addEventListener('click', () => switchView('start'));
    $('btn-folders-back').addEventListener('click', () => switchView('review'));
    $('btn-history-start').addEventListener('click', () => switchView('start'));
    document.querySelectorAll('[data-next-tab]').forEach((b) => {
      b.addEventListener('click', () => switchReviewTab(b.dataset.nextTab));
    });
    const onlyUnrevBtn = $('btn-series-only-unrev');
    if (onlyUnrevBtn) {
      onlyUnrevBtn.addEventListener('click', () => {
        state.seriesOnlyUnrev = !state.seriesOnlyUnrev;
        renderCurrentSeries();
      });
    }
    const allHintsBtn = $('btn-nodate-apply-all-hints');
    if (allHintsBtn) {
      allHintsBtn.addEventListener('click', async () => {
        const targets = state.noDateItems.filter((it) => it.suggested_date && it.user_date_override !== it.suggested_date);
        if (!targets.length) return;
        const decs = targets.map((it) => ({
          item_id: it.item_id,
          action: 'keep',
          date_override: it.suggested_date,
        }));
        await saveDecisions(decs);
        toast(`Подставлена дата соседей (${targets.length})`);
        await loadNoDateItems(state.noDateOffset);
      });
    }
    $('btn-series-next-unrev').addEventListener('click', () => {
      const gs = state.seriesGroups;
      if (!gs.length) return;
      for (let step = 1; step <= gs.length; step++) {
        const i = (state.seriesIndex + step) % gs.length;
        if (!gs[i].reviewed) {
          state.seriesIndex = i;
          renderCurrentSeries();
          return;
        }
      }
      toast('Все серии уже разобраны ✓');
    });

    // Series controls
    $('btn-series-prev').addEventListener('click', () => {
      if (state.seriesIndex > 0) { state.seriesIndex--; persistUiState(); renderCurrentSeries(); }
    });
    $('btn-series-next').addEventListener('click', approveCurrentSeriesAndNext);
    $('btn-toggle-zoom').addEventListener('click', () => openCompare(0, 1));
    $('btn-series-keep-all').addEventListener('click', () => setAllInSeries('keep'));
    $('btn-series-trash-all').addEventListener('click', () => setAllInSeries('trash'));
    $('btn-series-accept-all').addEventListener('click', async () => {
      if (!state.session) return;
      const ok = await confirmDialog(
        'Принять все рекомендации программы?',
        'Автовыбор программы будет применён ко всем ещё не разобранным сериям. Уже проверенные вами серии не изменятся.',
        { okLabel: 'Принять все', okClass: 'btn primary' },
      );
      if (!ok) return;
      const res = await api(`/api/session/${state.session.session_id}/series/accept-all`, { method: 'POST' });
      state.session.summary = res.summary;
      updateSummaryUI(res.summary);
      toast(`Приняты рекомендации программы (${res.updated} кадров)`);
      await loadSeries();
    });

    // Video concat controls
    $('btn-concat-approve-all').addEventListener('click', async () => {
      if (!state.session) return;
      const res = await api(`/api/session/${state.session.session_id}/concat/approve-all`, { method: 'POST' });
      toast(`Утверждено групп: ${res.updated}`);
      await loadConcat();
    });
    if ($('cb-concat-show-all')) {
      $('cb-concat-show-all').addEventListener('change', async () => {
        state.concatShowAll = $('cb-concat-show-all').checked;
        await loadConcat(false);
      });
    }
    if ($('concat-target-group')) {
      $('concat-target-group').addEventListener('change', updateManualConcatBtn);
    }
    if ($('btn-concat-add-to-group')) {
      $('btn-concat-add-to-group').addEventListener('click', async () => {
        const targetGid = $('concat-target-group').value;
        if (!state.session || !targetGid || state.manualVideoPick.size < 1) return;
        const ids = Array.from(state.manualVideoPick);
        if (targetGid === '__new__') {
          const title = $('concat-manual-title').value.trim();
          await api(`/api/session/${state.session.session_id}/concat/groups`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ item_ids: ids, title }),
          });
          $('concat-manual-title').value = '';
          toast(ids.length >= 2 ? 'Новая группа создана и утверждена' : 'Новая группа создана — добавьте ещё хотя бы 1 видео');
          await loadConcat(true);
          return;
        }
        await api(
          `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(targetGid)}`,
          {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ add_item_ids: ids }),
          },
        );
        toast(`Добавлено в группу: ${ids.length} (статус сброшен в «в архив»)`);
        await loadConcat(true);
      });
    }
    $('btn-concat-create-manual').addEventListener('click', async () => {
      if (!state.session || state.manualVideoPick.size < 1) return;
      const ids = Array.from(state.manualVideoPick);
      const title = $('concat-manual-title').value.trim();
      await api(`/api/session/${state.session.session_id}/concat/groups`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ item_ids: ids, title }),
      });
      $('concat-manual-title').value = '';
      toast(ids.length >= 2 ? 'Группа видео создана и утверждена' : 'Новая группа создана — добавьте ещё хотя бы 1 видео');
      await loadConcat(true);
    });

    bindCompareInteractions();

    // Bad shots controls
    document.querySelectorAll('#bad-filters .pill').forEach((p) => {
      p.addEventListener('click', () => {
        document.querySelectorAll('#bad-filters .pill').forEach((x) => x.classList.remove('active'));
        p.classList.add('active');
        state.badIssue = p.dataset.issue;
        loadBadItems(0);
      });
    });
    $('btn-bad-keep-all').addEventListener('click', () => bulkBadFilter('keep'));
    $('btn-bad-trash-all').addEventListener('click', () => bulkBadFilter('trash'));

    // Folders tabs & apply preview controls
    document.querySelectorAll('[data-ftab]').forEach((b) => {
      b.addEventListener('click', () => switchFoldersTab(b.dataset.ftab));
    });
    document.querySelectorAll('#preview-scope-pills .pill').forEach((p) => {
      p.addEventListener('click', () => {
        document.querySelectorAll('#preview-scope-pills .pill').forEach((x) => x.classList.remove('active'));
        p.classList.add('active');
        state.previewScope = p.dataset.pscope;
        loadApplyPreview(0);
      });
    });
    document.querySelectorAll('#preview-media-pills .pill').forEach((p) => {
      p.addEventListener('click', () => {
        document.querySelectorAll('#preview-media-pills .pill').forEach((x) => x.classList.remove('active'));
        p.classList.add('active');
        state.previewMedia = p.dataset.pmedia;
        loadApplyPreview(0);
      });
    });
    if ($('btn-preview-tz-only')) {
      $('btn-preview-tz-only').addEventListener('click', () => {
        state.previewTzOnly = !state.previewTzOnly;
        $('btn-preview-tz-only').classList.toggle('active', state.previewTzOnly);
        loadApplyPreview(0);
      });
    }
    if ($('btn-preview-select-page')) {
      $('btn-preview-select-page').addEventListener('click', () => {
        const grid = $('preview-grid');
        grid.querySelectorAll('.preview-pick-cb').forEach((cb) => {
          const idx = Number(cb.dataset.pidx);
          cb.checked = true;
          state.previewSelected.add(idx);
          const tile = grid.querySelector(`.preview-tile[data-idx="${idx}"]`);
          if (tile) tile.classList.add('selected');
        });
        updatePreviewBulkBar();
      });
    }
    if ($('btn-preview-clear-sel')) {
      $('btn-preview-clear-sel').addEventListener('click', () => {
        state.previewSelected.clear();
        state.previewLastCheckedIdx = -1;
        const grid = $('preview-grid');
        grid.querySelectorAll('.preview-pick-cb').forEach((cb) => { cb.checked = false; });
        grid.querySelectorAll('.preview-tile.selected').forEach((t) => t.classList.remove('selected'));
        updatePreviewBulkBar();
      });
    }
    if ($('btn-preview-trash-sel')) {
      $('btn-preview-trash-sel').addEventListener('click', async () => {
        await applyPreviewDecisionsInPlace(Array.from(state.previewSelected), 'trash');
      });
    }
    if ($('btn-preview-keep-sel')) {
      $('btn-preview-keep-sel').addEventListener('click', async () => {
        await applyPreviewDecisionsInPlace(Array.from(state.previewSelected), 'keep');
      });
    }

    // Guide modal
    const guideModal = $('guide-modal');
    const closeGuide = () => { if (guideModal) guideModal.classList.add('hidden'); };
    if ($('btn-open-guide') && guideModal) {
      $('btn-open-guide').addEventListener('click', () => {
        hideTooltip();
        guideModal.classList.remove('hidden');
      });
    }
    if ($('guide-close')) $('guide-close').addEventListener('click', closeGuide);
    if ($('guide-ok')) $('guide-ok').addEventListener('click', closeGuide);
    if (guideModal) {
      guideModal.addEventListener('click', (ev) => {
        if (ev.target === guideModal) closeGuide();
      });
    }
    $('btn-apply-suggested-names').addEventListener('click', async () => {
      if (!state.session || !state.foldersMonths.length) return;
      const targets = state.foldersMonths.filter((m) => m.suggested_name && !m.selected_folder && !m.event_name);
      if (!targets.length) {
        toast('Для всех месяцев названия или папки уже заданы');
        return;
      }
      for (const m of targets) {
        await api(`/api/session/${state.session.session_id}/folders`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            month_key: m.month_key,
            target_folder: null,
            event_name: m.suggested_name,
          }),
        });
      }
      toast(`Применены предложенные названия (${targets.length})`);
      await loadFolders();
    });
    $('concat-manual-title').addEventListener('input', persistUiState);
    window.addEventListener('pagehide', () => {
      persistUiState();
      flushPendingFolderSaves();
    });
    window.addEventListener('beforeunload', (ev) => {
      persistUiState();
      flushPendingFolderSaves();
      if (state.taskRunning) {
        ev.preventDefault();
        ev.returnValue = '';
      }
    });
    $('preview-month-sel').addEventListener('change', (ev) => {
      state.previewMonth = ev.target.value;
      loadApplyPreview(0);
    });
    $('preview-search').addEventListener('input', (ev) => {
      state.previewQuery = ev.target.value;
      clearTimeout(state.previewSearchTimer);
      state.previewSearchTimer = setTimeout(() => loadApplyPreview(0), 220);
    });
    document.querySelectorAll('[data-plimit]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const val = Number(btn.dataset.plimit);
        if (val !== 20 && val !== 50 && val !== 100) return;
        state.previewLimit = val;
        try { localStorage.setItem(PREVIEW_LIMIT_KEY, String(val)); } catch {}
        document.querySelectorAll('[data-plimit]').forEach((b) => {
          b.classList.toggle('active', Number(b.dataset.plimit) === val);
        });
        loadApplyPreview(0);
      });
    });
    document.querySelectorAll('[data-tsize]').forEach((btn) => {
      btn.addEventListener('click', () => setPreviewThumbSize(Number(btn.dataset.tsize)));
    });
    $('preview-size-slider').addEventListener('input', (ev) => {
      setPreviewThumbSize(Number(ev.target.value));
    });

    // Apply & History
    $('btn-apply').addEventListener('click', async () => {
      if (!state.session) return;
      if (!(await confirmDialog('Применить изменения?', 'Файлы будут перенесены в архив и в единую корзину. Всё можно откатить в «Истории».', { okText: 'Применить', okClass: 'btn primary' }))) return;
      try {
        const url = `/api/session/${state.session.session_id}/apply`;
        try {
          await api(url, { method: 'POST' });
        } catch (e) {
          if (!e.concatToken) throw e;
          const proceed = await confirmDialog('Склеить видео разных дней?', e.message +
            '. Каждая группа станет одним файлом с датой первого клипа. Для исправления откройте раздел склейки.',
            { okText: 'Склеить и применить' });
          if (!proceed) return;
          await api(`${url}?confirmed_concat=${encodeURIComponent(e.concatToken)}`, { method: 'POST' });
        }
        startPolling();
      } catch (e) {
        toast(e.message);
      }
    });
    $('btn-refresh-runs').addEventListener('click', loadRuns);

    // Lightbox
    $('lb-close').addEventListener('click', closeLightbox);
    $('lb-prev').addEventListener('click', () => stepLightbox(-1));
    $('lb-next').addEventListener('click', () => stepLightbox(1));
    $('lb-toggle-action').addEventListener('click', toggleLightboxItemAction);
    const _getLbFile = () => (state.lbList && state.lbIdx >= 0 ? state.lbList[state.lbIdx] : state.lbCurrentFile);
    if ($('lb-cc-toggle')) {
      $('lb-cc-toggle').addEventListener('click', async () => {
        const f = _getLbFile();
        if (!f || !f._concatGid || !state.session) return;
        const nextInc = !f.included;
        await api(
          `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(f._concatGid)}`,
          {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ clips: [{ item_id: f.item_id, included: nextInc }] }),
          },
        );
        f.included = nextInc;
        _syncLightboxConcatControls(f);
        toast(nextInc ? 'Клип включён в склейку' : 'Клип исключён из склейки');
        await loadConcat();
      });
    }
    const _moveLbConcatClip = async (dir) => {
      const f = _getLbFile();
      if (!f || !f._concatGid || !Array.isArray(state.lbList) || !state.session) return;
      const idx = state.lbIdx;
      const targetIdx = idx + dir;
      if (targetIdx < 0 || targetIdx >= state.lbList.length) return;
      const tmp = state.lbList[idx];
      state.lbList[idx] = state.lbList[targetIdx];
      state.lbList[targetIdx] = tmp;
      state.lbIdx = targetIdx;
      await api(
        `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(f._concatGid)}`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            clips: state.lbList.map((c, pos) => ({ item_id: c.item_id, position: pos })),
          }),
        },
      );
      const prevBtn = $('lb-prev');
      const nextBtn = $('lb-next');
      if (prevBtn) prevBtn.disabled = state.lbIdx <= 0;
      if (nextBtn) nextBtn.disabled = state.lbIdx >= state.lbList.length - 1;
      _syncLightboxConcatControls(state.lbList[state.lbIdx]);
      await loadConcat();
    };
    if ($('lb-cc-left')) $('lb-cc-left').addEventListener('click', () => _moveLbConcatClip(-1));
    if ($('lb-cc-right')) $('lb-cc-right').addEventListener('click', () => _moveLbConcatClip(1));
    if ($('lb-cc-detach')) {
      $('lb-cc-detach').addEventListener('click', async () => {
        const f = _getLbFile();
        if (!f || !f._concatGid || !state.session) return;
        const res = await api(
          `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(f._concatGid)}/clips/${f.item_id}`,
          { method: 'DELETE' },
        );
        if (res.summary) {
          state.session.summary = res.summary;
          updateSummaryUI(res.summary);
        }
        toast(
          res.group_deleted
            ? 'Видео выведено — группа разобрана, оба пойдут отдельно'
            : 'Видео выведено из группы — пойдёт отдельно в архив',
        );
        _advanceLightboxAfterRemove(Boolean(res.group_deleted));
        await loadConcat();
      });
    }
    if ($('lb-cc-trash')) {
      $('lb-cc-trash').addEventListener('click', async () => {
        const f = _getLbFile();
        if (!f || !state.session) return;
        if (f._concatGid) {
          const res = await api(
            `/api/session/${state.session.session_id}/concat/groups/${encodeURIComponent(f._concatGid)}/clips/${f.item_id}/trash`,
            { method: 'POST' },
          );
          state.manualVideoPick.delete(f.item_id);
          if (res.summary) {
            state.session.summary = res.summary;
            updateSummaryUI(res.summary);
          }
          toast(res.group_deleted ? 'Видео в корзине — группа разобрана' : 'Видео отправлено в корзину');
          _advanceLightboxAfterRemove(Boolean(res.group_deleted));
          await loadConcat();
        } else if (f._unassignedVideo) {
          state.manualVideoPick.delete(f.item_id);
          await saveDecisions([{ item_id: f.item_id, action: 'trash' }]);
          toast('Видео отправлено в корзину');
          _advanceLightboxAfterRemove(false);
          await loadConcat();
        }
      });
    }
    $('lightbox').addEventListener('click', (ev) => {
      if (ev.target === $('lightbox')) closeLightbox();
    });

    // Global keyboard shortcuts
    document.addEventListener('keydown', (ev) => {
      if (!$('confirm-modal').classList.contains('hidden')) {
        if (ev.key === 'Escape') {
          ev.preventDefault();
          if (_confirmCancelFn) _confirmCancelFn();
        }
        return;
      }
      if ($('guide-modal') && !$('guide-modal').classList.contains('hidden')) {
        if (ev.key === 'Escape') {
          ev.preventDefault();
          $('guide-modal').classList.add('hidden');
        }
        return;
      }
      const tag = (ev.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      if (ev.key === 'Escape') {
        if (state.cmpOpen) { closeCompare(); return; }
        closeLightbox();
        return;
      }
      if (!$('lightbox').classList.contains('hidden')) {
        if (ev.key === 'ArrowLeft') { ev.preventDefault(); stepLightbox(-1); }
        else if (ev.key === 'ArrowRight') { ev.preventDefault(); stepLightbox(1); }
        else if (ev.key === 'Delete') {
          ev.preventDefault();
          const curF = state.lbList && state.lbIdx >= 0 ? state.lbList[state.lbIdx] : state.lbCurrentFile;
          if (curF && (curF._concatGid || curF._unassignedVideo) && $('lb-cc-trash')) {
            $('lb-cc-trash').click();
          } else {
            toggleLightboxItemAction();
          }
        } else if (ev.key === ' ' && state.lbOnChange) {
          ev.preventDefault();
          toggleLightboxItemAction();
        }
        return;
      }

      if (state.cmpOpen) {
        const k = ev.key.toLowerCase();
        if (k === 'z') { ev.preventDefault(); closeCompare(); }
        else if (k === '1' || k === 'l') { ev.preventDefault(); $('cmp-pick-a').click(); }
        else if (k === '2' || k === 'r') { ev.preventDefault(); $('cmp-pick-b').click(); }
        else if (k === 'x') { ev.preventDefault(); $('cmp-trash-b-next').click(); }
        else if (k === 'b') { ev.preventDefault(); $('cmp-keep-both').click(); }
        else if (k === 'q') { ev.preventDefault(); $('cmp-toggle-a').click(); }
        else if (ev.key === ' ') { ev.preventDefault(); if ($('cmp-toggle-b')) $('cmp-toggle-b').click(); }
        else if (k === 'a') { ev.preventDefault(); $('cmp-keep-series').click(); }
        else if (ev.key === '+' || ev.key === '=') { ev.preventDefault(); setCmpZoom(state.cmpZoom * 1.25); }
        else if (ev.key === '-') { ev.preventDefault(); setCmpZoom(state.cmpZoom / 1.25); }
        else if (ev.key === '0') { ev.preventDefault(); state.cmpPanX = 0; state.cmpPanY = 0; setCmpZoom(1.0); }
        else if (ev.key === 'Delete') { ev.preventDefault(); $('cmp-trash-series').click(); }
        else if (ev.key === 'Enter') { ev.preventDefault(); $('cmp-next-series').click(); }
        else if (ev.shiftKey && ev.key === 'ArrowLeft') { ev.preventDefault(); $('cmp-prev-series').click(); }
        else if (ev.shiftKey && ev.key === 'ArrowRight') { ev.preventDefault(); $('cmp-next-series-nav').click(); }
        else if (ev.key === ']') {
          ev.preventDefault();
          const g = state.seriesGroups[state.seriesIndex];
          if (g) { state.cmpIdxB = (state.cmpIdxB + 1) % g.files.length; renderCompare(); }
        } else if (ev.key === '[') {
          ev.preventDefault();
          const g = state.seriesGroups[state.seriesIndex];
          if (g) { state.cmpIdxB = (state.cmpIdxB - 1 + g.files.length) % g.files.length; renderCompare(); }
        }
        return;
      }

      if (ev.key.toLowerCase() === 'f' && state.hoveredFile) {
        ev.preventDefault();
        openLightbox(state.hoveredFile);
        return;
      }

      if (state.view !== 'review' || state.reviewTab !== 'series' || !state.seriesGroups.length) return;

      if (ev.key === 'Enter' || ev.key === 'ArrowRight') {
        ev.preventDefault();
        approveCurrentSeriesAndNext();
      } else if (ev.key === 'ArrowLeft') {
        ev.preventDefault();
        if (state.seriesIndex > 0) { state.seriesIndex--; persistUiState(); renderCurrentSeries(); }
      } else if (ev.key.toLowerCase() === 'z') {
        ev.preventDefault();
        openCompare(0, 1);
      } else if (ev.key.toLowerCase() === 'a') {
        ev.preventDefault();
        setAllInSeries('keep');
      } else if (ev.key === 'Delete') {
        ev.preventDefault();
        setAllInSeries('trash');
      } else if (/^[1-9]$/.test(ev.key)) {
        const idx = Number(ev.key) - 1;
        if (ev.shiftKey) toggleSeriesItem(idx);
        else pickSeriesWinner(idx);
      }
    });
  }

  async function init() {
    applyTheme(document.documentElement.dataset.theme || 'dark');
    setPreviewThumbSize(state.previewThumbSize);
    document.querySelectorAll('[data-plimit]').forEach((b) => {
      b.classList.toggle('active', Number(b.dataset.plimit) === state.previewLimit);
    });
    initTooltips();
    bindEvents();
    await loadConfig();
    await loadLatestSession(true);
    const busy = await pollTask();
    if (busy) startPolling();
  }

  init().catch((e) => toast(`Ошибка инициализации: ${e.message}`));
})();
