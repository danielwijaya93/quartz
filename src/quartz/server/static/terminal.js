import {
  XTERM_THEMES,
  applyModifiersToInput,
  buildRailItems,
  buildStreamUrl,
  createInputQueue,
  createResizeScheduler,
  decodeB64Bytes,
  describeConnectionState,
  filterTerminals,
  formatArtifactSize,
  isValidFontSize,
  mergeArtifact,
  parseArtifactLink,
  resolveListViewState,
  selectInboxTerminals,
  shortPath as formatShortPath,
  terminalDisplayTitle,
  updateMruOrder,
} from './terminal_protocol.js';

const ACCENT_PRESETS = {
  teal:    { light: '#0a7e8c', dark: '#2dd4bf', lightFg: '#ffffff', darkFg: '#051816' },
  blue:    { light: '#2563eb', dark: '#60a5fa', lightFg: '#ffffff', darkFg: '#061326' },
  violet:  { light: '#7c3aed', dark: '#a78bfa', lightFg: '#ffffff', darkFg: '#160a2e' },
  rose:    { light: '#e11d48', dark: '#fb7185', lightFg: '#ffffff', darkFg: '#2a0610' },
  amber:   { light: '#b45309', dark: '#fbbf24', lightFg: '#ffffff', darkFg: '#241403' },
  emerald: { light: '#059669', dark: '#34d399', lightFg: '#ffffff', darkFg: '#041c13' },
  mono:    { light: '#27272a', dark: '#e4e7ec', lightFg: '#ffffff', darkFg: '#0c0e11' },
};

function safeGetStorage(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function safeSetStorage(key, value) {
  try { localStorage.setItem(key, value); } catch {}
}

function safeRemoveStorage(key) {
  try { localStorage.removeItem(key); } catch {}
}

function storedAccentChoice() {
  const v = (safeGetStorage('quartz_accent') || '').trim().toLowerCase();
  if (v && Object.prototype.hasOwnProperty.call(ACCENT_PRESETS, v)) return v;
  return 'teal';
}

function applyAccentChoice(choice, { persist = true } = {}) {
  const key = Object.prototype.hasOwnProperty.call(ACCENT_PRESETS, choice) ? choice : 'teal';
  const preset = ACCENT_PRESETS[key];
  const root = document.documentElement.style;
  root.setProperty('--accent-light', preset.light);
  root.setProperty('--accent-dark', preset.dark);
  root.setProperty('--accent-fg-light', preset.lightFg);
  root.setProperty('--accent-fg-dark', preset.darkFg);
  if (persist) {
    if (key === 'teal') safeRemoveStorage('quartz_accent');
    else safeSetStorage('quartz_accent', key);
  }
}

const darkMql = window.matchMedia('(prefers-color-scheme: dark)');

function storedThemeChoice() {
  const v = safeGetStorage('color-scheme');
  if (v === 'light' || v === 'dark') return v;
  return 'system';
}

function resolvedThemeName(choice) {
  if (choice === 'light' || choice === 'dark') return choice;
  return darkMql.matches ? 'dark' : 'light';
}

function applyThemeChoice(choice, { persist = true } = {}) {
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.content = choice === 'system' ? 'light dark' : choice;
  if (persist) {
    if (choice === 'system') safeRemoveStorage('color-scheme');
    else safeSetStorage('color-scheme', choice);
  }
  const resolved = resolvedThemeName(choice);
  if (state.term) state.term.options.theme = XTERM_THEMES[resolved];
  for (const btn of document.querySelectorAll('[data-theme-choice]')) {
    btn.classList.toggle('is-active', btn.dataset.themeChoice === choice);
  }
  if (window.AndroidQuartz && typeof window.AndroidQuartz.onThemeChanged === 'function') {
    window.AndroidQuartz.onThemeChanged(resolved);
  }
}

function loadWebPinned() {
  try {
    const arr = JSON.parse(localStorage.getItem('quartz_pinned_terms') || '[]');
    return new Set(Array.isArray(arr) ? arr : []);
  } catch {
    return new Set();
  }
}

function saveWebPinned(set) {
  try {
    localStorage.setItem('quartz_pinned_terms', JSON.stringify([...set]));
  } catch {}
}

const state = {
  termId: null,
  lastSeq: 0,
  cwd: '',
  defaultCwd: '',
  homeDir: '',
  browsePath: '',
  es: null,
  notifyES: null,
  term: null,
  fitAddon: null,
  fontSize: Number(safeGetStorage('quartz_term_font') || (window.innerWidth < 640 ? 12 : 14)),
  currentFilesPath: '',
  currentFileEntries: [],
  filesTab: 'files',
  artifacts: [],
  ctrlArmed: false,
  altArmed: false,
  localTerminals: [],
  androidRailSessions: null,
  webPinned: loadWebPinned(),
  mruOrder: [],
  connStatus: 'connecting',
  lastSyncMs: null,
};

const els = {
  rail: document.getElementById('rail'),
  railSlots: document.getElementById('rail-slots'),
  railTotal: document.getElementById('rail-total'),
  sessionBadge: document.getElementById('btn-session-badge'),
  btnNewSession: document.getElementById('btn-new-session'),
  btnRailTheme: document.getElementById('btn-rail-theme'),
  btnRailCollapse: document.getElementById('btn-rail-collapse'),
  btnRailReopen: document.getElementById('btn-rail-reopen'),
  mount: document.getElementById('terminal-mount'),
  connStatus: document.getElementById('conn-status'),
  connStatusLabel: document.getElementById('conn-status-label'),
  btnConnRetry: document.getElementById('btn-conn-retry'),
  btnJumpBottom: document.getElementById('btn-jump-bottom'),
  fileInput: document.getElementById('term-file-input'),
  btnAttach: document.getElementById('btn-term-attach'),
  btnFiles: document.getElementById('btn-term-files'),
  drawer: document.getElementById('drawer'),
  drawerTitle: document.getElementById('drawer-title'),
  drawerSearch: document.getElementById('drawer-search'),
  drawerClose: document.getElementById('drawer-close'),
  inboxSection: document.getElementById('inbox-section'),
  inboxSessionsHead: document.getElementById('inbox-sessions-head'),
  inboxTerminals: document.getElementById('inbox-terminals'),
  activeSessionsHead: document.getElementById('active-sessions-head'),
  btnCloseIdle: document.getElementById('btn-close-idle'),
  activeTerminals: document.getElementById('active-terminals'),
  recentWorkspaces: document.getElementById('recent-workspaces'),
  openPathForm: document.getElementById('open-path-form'),
  openPathInput: document.getElementById('open-path-input'),
  browseUp: document.getElementById('browse-up'),
  browsePath: document.getElementById('browse-path'),
  browseOpenHere: document.getElementById('browse-open-here'),
  browseDirs: document.getElementById('browse-dirs'),
  filesDialog: document.getElementById('files-dialog'),
  filesTabArtifacts: document.getElementById('files-tab-artifacts'),
  filesTabFiles: document.getElementById('files-tab-files'),
  filesArtifactsCount: document.getElementById('files-artifacts-count'),
  filesPanelArtifacts: document.getElementById('files-panel-artifacts'),
  filesPanelFiles: document.getElementById('files-panel-files'),
  filesUp: document.getElementById('files-up'),
  filesCwdLabel: document.getElementById('files-cwd-label'),
  filesRefresh: document.getElementById('files-refresh'),
  filesArtifactsList: document.getElementById('files-artifacts-list'),
  filesFilter: document.getElementById('files-filter'),
  filesList: document.getElementById('files-list'),
  previewDialog: document.getElementById('preview-dialog'),
  previewTitle: document.getElementById('preview-dialog-title'),
  previewFrame: document.getElementById('preview-frame'),
  previewDownload: document.getElementById('preview-download'),
  previewNewtab: document.getElementById('preview-newtab'),
  authDialog: document.getElementById('auth-dialog'),
  authForm: document.getElementById('auth-form'),
  authTokenInput: document.getElementById('auth-token-input'),
  authError: document.getElementById('auth-error'),
  toast: document.getElementById('toast'),
};

function shortPath(p) {
  return formatShortPath(p, state.homeDir);
}

let toastTimer = null;
function showToast(msg) {
  els.toast.textContent = msg;
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 2800);
}

async function api(path, opts = {}) {
  const res = await fetch(path, { credentials: 'same-origin', ...opts });
  if (res.status === 401) {
    if (!els.authDialog.open) els.authDialog.showModal();
    throw new Error('Unauthorized');
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data.error) msg = data.error;
    } catch {}
    throw new Error(msg);
  }
  return res.json();
}

function touchMru(termId) {
  state.mruOrder = updateMruOrder(state.mruOrder, termId);
}

/* Smart Working-Set Rail (max 5 slots: Active > Pinned > MRU) */
function renderRail() {
  if (!els.railSlots) return;
  els.railSlots.replaceChildren();

  let items;
  let totalCount;

  if (Array.isArray(state.androidRailSessions)) {
    totalCount = state.androidRailSessions.length;
    items = state.androidRailSessions.slice(0, 5);
  } else {
    ({ items, totalCount } = buildRailItems(state.localTerminals, {
      activeTermId: state.termId,
      pinnedIds: state.webPinned,
      mruOrder: state.mruOrder,
      homeDir: state.homeDir,
    }));
  }

  for (const item of items) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'RailSlot' + (item.active ? ' is-active' : '');
    btn.title = item.label || item.code;
    btn.setAttribute('aria-label', item.label || item.code);

    if (item.pinned) {
      const pin = document.createElement('span');
      pin.className = 'RailSlot-pin';
      btn.appendChild(pin);
    }

    btn.appendChild(document.createTextNode(item.code || 'QZ'));

    const pip = document.createElement('span');
    const pipState = item.status === 'working'
      ? 'is-working'
      : item.status === 'error'
        ? 'is-error'
        : (item.status === 'done' && item.inInbox ? 'is-done' : 'is-idle');
    pip.className = `RailSlot-pip ${pipState}`;
    btn.appendChild(pip);

    btn.addEventListener('click', () => {
      if (item.machineId && window.AndroidQuartz && typeof window.AndroidQuartz.selectSession === 'function') {
        window.AndroidQuartz.selectSession(item.machineId, item.termId);
      } else if (item.termId) {
        connectTerminalStream(item.termId);
      }
    });
    els.railSlots.appendChild(btn);
  }

  if (els.railTotal) els.railTotal.textContent = String(totalCount);
}

/* Rail collapse / expand */
function setRailCollapsed(collapsed) {
  els.rail?.classList.toggle('is-collapsed', collapsed);
  if (els.btnRailReopen) els.btnRailReopen.hidden = !collapsed;
  try { localStorage.setItem('quartz_rail_collapsed', collapsed ? '1' : '0'); } catch {}
  scheduleResize();
}

els.btnRailCollapse?.addEventListener('click', () => setRailCollapsed(true));
els.btnRailReopen?.addEventListener('click', () => setRailCollapsed(false));
if (safeGetStorage('quartz_rail_collapsed') === '1') {
  els.rail?.classList.add('is-collapsed');
  if (els.btnRailReopen) els.btnRailReopen.hidden = false;
}

/* Rail theme cycle */
els.btnRailTheme?.addEventListener('click', () => {
  if (window.AndroidQuartz && typeof window.AndroidQuartz.cycleTheme === 'function') {
    window.AndroidQuartz.cycleTheme();
    return;
  }
  const modes = ['system', 'dark', 'light'];
  const cur = storedThemeChoice();
  const next = modes[(modes.indexOf(cur) + 1) % modes.length];
  applyThemeChoice(next);
  showToast(`theme: ${next === 'system' ? 'auto' : next}`);
});

/* Rail + New Session */
els.btnNewSession?.addEventListener('click', () => {
  if (window.AndroidQuartz && typeof window.AndroidQuartz.openNewSession === 'function') {
    window.AndroidQuartz.openNewSession();
    return;
  }
  openDrawer();
  setTimeout(() => els.openPathInput?.focus(), 180);
});

/* Navigation Drawer (modern-web-guidance: navigation-drawer) */
const drawerScroller = els.drawer.querySelector('.Drawer-scroller');
const drawerSheet = els.drawer.querySelector('.Drawer-sheet');

async function openDrawer() {
  if (els.drawer.open) return;
  els.drawer.showModal();
  if (!CSS.supports('scroll-initial-target', 'nearest')) {
    drawerScroller.scrollTo({ left: drawerScroller.offsetWidth, behavior: 'instant' });
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  }
  drawerScroller.scrollTo({ left: 0, behavior: 'auto' });
  refreshDrawer();
}

function closeDrawer() {
  if (!els.drawer.open) return;
  drawerScroller.scrollTo({ left: drawerScroller.offsetWidth, behavior: 'auto' });
}

if (!CSS.supports('animation-timeline: scroll()')) {
  drawerScroller.addEventListener('scroll', () => {
    const ratio = Math.max(0, Math.min(1, 1 - drawerScroller.scrollLeft / Math.max(1, drawerSheet.offsetWidth)));
    els.drawer.style.setProperty('--drawer-backdrop', String(ratio));
  });
}

const drawerVisibleThreshold = 1 / Math.max(320, window.innerWidth);
const drawerObserver = new IntersectionObserver(
  (entries) => {
    const entry = entries.at(-1);
    if (!entry) return;
    if (entry.intersectionRatio < drawerVisibleThreshold && els.drawer.open) {
      els.drawer.close();
    }
  },
  { root: els.drawer, threshold: [drawerVisibleThreshold, 1] },
);
drawerObserver.observe(drawerSheet);

function handleOpenMenu() {
  if (window.AndroidQuartz && typeof window.AndroidQuartz.openCommandCenter === 'function') {
    window.AndroidQuartz.openCommandCenter();
    return;
  }
  openDrawer();
}

els.sessionBadge?.addEventListener('click', handleOpenMenu);
els.drawerClose.addEventListener('click', closeDrawer);
els.drawer.addEventListener('click', (event) => {
  if (!drawerSheet.contains(event.target)) closeDrawer();
});
els.drawer.addEventListener('cancel', (event) => {
  if (event.cancelable) {
    event.preventDefault();
    closeDrawer();
  }
});

if (!('closedBy' in HTMLDialogElement.prototype)) {
  const outside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener('pointerdown', (e) => { pressedOutside = outside(e, dialog); });
    dialog.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e, dialog)) dialog.close(); });
  }
}

for (const btn of document.querySelectorAll('[data-close-dialog]')) {
  btn.addEventListener('click', () => {
    const target = document.getElementById(btn.dataset.closeDialog);
    if (target && target.open) target.close();
  });
}

function notifyAndroidModifiers() {
  if (window.AndroidQuartz && typeof window.AndroidQuartz.onModifiersChanged === 'function') {
    window.AndroidQuartz.onModifiersChanged(state.ctrlArmed, state.altArmed);
  }
}

function applyArmedModifiers(data) {
  if (!data || (!state.ctrlArmed && !state.altArmed)) return data;
  const useCtrl = state.ctrlArmed;
  const useAlt = state.altArmed;
  state.ctrlArmed = false;
  state.altArmed = false;
  notifyAndroidModifiers();
  return applyModifiersToInput(data, useCtrl, useAlt);
}

const inputQueue = createInputQueue({
  sendChunk: (termId, data) => api(`/api/terminals/${encodeURIComponent(termId)}/input`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ data }),
  }),
  onError: (err) => showToast(err.message),
});

function sendInput(data, termId = state.termId) {
  const targetId = termId || state.termId;
  if (!targetId || !data) return;
  inputQueue.enqueue(targetId, data);
}

const resizeScheduler = createResizeScheduler({
  delayMs: 160,
  sendResize: (termId, cols, rows) => api(`/api/terminals/${encodeURIComponent(termId)}/resize`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ cols, rows }),
  }),
});

function syncResize({ force = false, immediate = false } = {}) {
  if (!state.term || !state.fitAddon) return;
  state.fitAddon.fit();
  if (!state.termId) return;
  resizeScheduler.schedule(state.termId, state.term.cols, state.term.rows, { force, immediate });
}

function updateJumpBottomVisibility() {
  if (!state.term) return;
  const buf = state.term.buffer.active;
  const nextHidden = !(buf.baseY - buf.viewportY > 2);
  if (els.btnJumpBottom.hidden !== nextHidden) {
    els.btnJumpBottom.hidden = nextHidden;
  }
}

let fitRaf = null;
function scheduleResize() {
  if (fitRaf !== null) return;
  fitRaf = requestAnimationFrame(() => {
    fitRaf = null;
    syncResize({ immediate: false });
  });
}

function initXterm() {
  if (state.term) return;
  const term = new window.Terminal({
    cursorBlink: true,
    fontSize: state.fontSize,
    fontFamily: '"JetBrains Mono", "Fira Code", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    theme: XTERM_THEMES[resolvedThemeName(storedThemeChoice())],
    scrollback: 5000,
    scrollSensitivity: 3,
    smoothScrollDuration: 0,
    convertEol: false,
    linkHandler: {
      activate(_ev, uri) {
        const artifact = parseArtifactLink(uri, state.termId);
        if (artifact) {
          openOrDownloadArtifact(artifact);
          return;
        }
        if (typeof uri === 'string' && /^https?:\/\//i.test(uri.trim())) {
          const url = uri.trim();
          if (window.AndroidQuartz && typeof window.AndroidQuartz.openExternal === 'function') {
            window.AndroidQuartz.openExternal(url);
          } else {
            window.open(url, '_blank', 'noopener,noreferrer');
          }
        }
      },
    },
  });
  const fitAddon = new window.FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(els.mount);
  fitAddon.fit();
  term.onData((data) => sendInput(applyArmedModifiers(data)));
  term.onScroll(() => updateJumpBottomVisibility());
  term.onRender(() => updateJumpBottomVisibility());
  const viewport = els.mount.querySelector('.xterm-viewport');
  if (viewport) {
    viewport.addEventListener('click', () => term.focus());
  }

  state.term = term;
  state.fitAddon = fitAddon;
  setTimeout(() => syncResize({ immediate: true }), 150);
  window.addEventListener('resize', scheduleResize);
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', scheduleResize);
  }
  if (typeof ResizeObserver === 'function' && els.mount) {
    new ResizeObserver(() => scheduleResize()).observe(els.mount);
  }
}

function renderConnStatus() {
  if (!els.connStatus || !els.connStatusLabel) return;
  const info = describeConnectionState(state.connStatus, state.lastSyncMs, Date.now());
  if (els.connStatus.dataset.connState !== info.state) {
    els.connStatus.dataset.connState = info.state;
  }
  if (els.connStatusLabel.textContent !== info.label) {
    els.connStatusLabel.textContent = info.label;
  }
  if (els.btnConnRetry && els.btnConnRetry.hidden !== !info.canRetry) {
    els.btnConnRetry.hidden = !info.canRetry;
  }
}

function setConnStatus(status, { synced = false } = {}) {
  state.connStatus = status;
  if (synced) state.lastSyncMs = Date.now();
  renderConnStatus();
}

function ensureNotificationStream() {
  if (!state.notifyES || state.notifyES.readyState === EventSource.CLOSED) {
    connectNotificationStream();
  }
}

function reconnectActiveTerminal() {
  ensureNotificationStream();
  if (state.termId) {
    connectTerminalStream(state.termId, { force: true, afterSeq: state.lastSeq > 0 ? state.lastSeq : null });
  } else {
    boot();
  }
}

els.btnConnRetry?.addEventListener('click', reconnectActiveTerminal);
window.addEventListener('offline', () => setConnStatus('disconnected'));
window.addEventListener('online', () => {
  if (state.termId) reconnectActiveTerminal();
});
setInterval(renderConnStatus, 5000);
renderConnStatus();

function connectTerminalStream(termId, { force = false, afterSeq = null } = {}) {
  if (!force && termId === state.termId && state.es && state.es.readyState !== EventSource.CLOSED) {
    state.term?.focus();
    state.term?.scrollToBottom();
    return;
  }
  const switchingTerm = termId !== state.termId;
  if (switchingTerm) {
    state.lastSeq = 0;
    state.artifacts = [];
    renderArtifacts();
  }
  if (state.es) {
    state.es.close();
    state.es = null;
  }
  state.termId = termId;
  touchMru(termId);
  safeSetStorage('quartz_last_term', termId);
  renderRail();
  setConnStatus(switchingTerm || !state.lastSyncMs ? 'connecting' : 'reconnecting');

  if (window.AndroidQuartz && typeof window.AndroidQuartz.onActiveTerminalChanged === 'function') {
    window.AndroidQuartz.onActiveTerminalChanged(termId);
  }
  const es = new EventSource(buildStreamUrl(termId, afterSeq));
  state.es = es;

  es.addEventListener('open', () => {
    if (es !== state.es) return;
    setConnStatus('live', { synced: true });
  });

  es.addEventListener('connected', (ev) => {
    if (es !== state.es) return;
    const data = JSON.parse(ev.data);
    state.cwd = data.cwd || state.cwd;
    if (typeof data.seq === 'number') state.lastSeq = data.seq;
    setConnStatus('live', { synced: true });
    void loadArtifacts(termId);
    if (state.term) {
      const isDelta = data.replay_mode === 'delta';
      if (!isDelta) {
        state.term.reset();
      }
      if (data.replay_b64) {
        state.term.write(decodeB64Bytes(data.replay_b64), () => {
          state.term?.scrollToBottom();
          syncResize({ immediate: true });
        });
        return;
      }
    }
    syncResize({ immediate: true });
  });

  es.addEventListener('output', (ev) => {
    if (es !== state.es) return;
    const data = JSON.parse(ev.data);
    if (typeof data.seq === 'number') {
      if (state.lastSeq > 0 && data.seq !== state.lastSeq + 1) {
        connectTerminalStream(termId, { force: true, afterSeq: state.lastSeq });
        return;
      }
      state.lastSeq = data.seq;
    }
    setConnStatus('live', { synced: true });
    if (data.b64 && state.term) state.term.write(decodeB64Bytes(data.b64));
  });

  es.addEventListener('artifact', (ev) => {
    if (es !== state.es) return;
    const data = JSON.parse(ev.data);
    state.artifacts = mergeArtifact(state.artifacts, data);
    renderArtifacts();
  });

  es.addEventListener('error', (ev) => {
    if (es !== state.es) return;
    if (ev && typeof ev.data === 'string' && ev.data) {
      let msg = 'stream error';
      try {
        const parsed = JSON.parse(ev.data);
        if (parsed && parsed.error) msg = parsed.error;
      } catch {}
      es.close();
      state.es = null;
      setConnStatus('disconnected');
      showToast(msg);
      return;
    }
    if (es.readyState === EventSource.CLOSED || navigator.onLine === false) {
      setConnStatus('disconnected');
    } else {
      setConnStatus('reconnecting');
    }
  });

  es.addEventListener('exit', (ev) => {
    if (es !== state.es) return;
    es.close();
    state.es = null;
    const data = JSON.parse(ev.data);
    showToast(`quartz exited (${data.exit_code ?? 0})`);
    if (window.AndroidQuartz && typeof window.AndroidQuartz.onTerminalExited === 'function') {
      window.AndroidQuartz.onTerminalExited(termId);
    }
    refreshLocalTerminals();
  });
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    ensureNotificationStream();
    if (state.termId) {
      if (!state.es || state.es.readyState !== EventSource.OPEN) {
        connectTerminalStream(state.termId, { force: true, afterSeq: state.lastSeq > 0 ? state.lastSeq : null });
      } else {
        renderConnStatus();
      }
    }
  }
});

function connectNotificationStream() {
  if (state.notifyES) {
    state.notifyES.close();
    state.notifyES = null;
  }
  const es = new EventSource('/api/notifications/stream');
  state.notifyES = es;

  for (const evName of ['turn_done', 'turn_error']) {
    es.addEventListener(evName, (ev) => {
      const data = JSON.parse(ev.data);
      const title = data.title || 'quartz';
      const body = data.body || '';
      if (document.hidden && 'Notification' in window && Notification.permission === 'granted') {
        const n = new Notification(title, { body });
        n.onclick = () => {
          window.focus();
          if (data.term_id) connectTerminalStream(data.term_id);
        };
      } else if (data.term_id !== state.termId) {
        showToast(`${title}: ${body}`);
      }
    });
  }

  es.addEventListener('terminal_status', (ev) => {
    try {
      const data = JSON.parse(ev.data);
      const tid = data.term_id;
      if (!tid) return;
      const idx = state.localTerminals.findIndex((t) => t.term_id === tid);
      if (idx >= 0) {
        if (data.alive === false) {
          state.localTerminals.splice(idx, 1);
        } else {
          state.localTerminals[idx] = { ...state.localTerminals[idx], ...data };
        }
        renderRail();
        if (els.drawer.open) renderActiveTerminals(state.localTerminals);
      } else if (data.alive !== false) {
        refreshLocalTerminals();
      }
    } catch {}
  });
}

async function refreshLocalTerminals() {
  try {
    const list = await api('/api/terminals');
    state.localTerminals = list.terminals || [];
    renderRail();
  } catch {}
}

async function createTerminalIn(cwd) {
  initXterm();
  state.fitAddon.fit();
  const res = await api('/api/terminals', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      cwd,
      cols: state.term.cols || 80,
      rows: state.term.rows || 24,
    }),
  });
  closeDrawer();
  await refreshLocalTerminals();
  connectTerminalStream(res.term_id);
  return res.term_id;
}

async function openOrCreateTerminalIn(cwd, { forceNew = false } = {}) {
  initXterm();
  if (!forceNew) {
    const list = await api('/api/terminals');
    state.localTerminals = list.terminals || [];
    const existing = state.localTerminals.find((t) => t.alive && t.cwd === cwd);
    if (existing) {
      closeDrawer();
      connectTerminalStream(existing.term_id);
      return;
    }
  }
  await createTerminalIn(cwd);
}

function renderListState(listEl, { viewState, loadingText = 'loading…', emptyText = 'none', errorText = 'failed to load', onRetry = null } = {}) {
  if (!listEl) return;
  listEl.dataset.viewState = viewState;
  listEl.replaceChildren();
  if (viewState === 'ready') return;

  const li = document.createElement('li');
  li.className = `StateRow is-${viewState} Mono`;
  if (viewState === 'loading') {
    li.setAttribute('role', 'status');
    li.textContent = loadingText;
  } else if (viewState === 'empty') {
    li.textContent = emptyText;
  } else if (viewState === 'error') {
    li.setAttribute('role', 'alert');
    const msg = document.createElement('span');
    msg.className = 'StateRow-msg';
    msg.textContent = errorText;
    li.appendChild(msg);
    if (typeof onRetry === 'function') {
      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'ChipBtn RetryBtn Mono';
      retryBtn.textContent = 'retry';
      retryBtn.addEventListener('click', () => onRetry());
      li.appendChild(retryBtn);
    }
  }
  listEl.appendChild(li);
}

async function loadDrawerTerminals() {
  renderListState(els.activeTerminals, {
    viewState: resolveListViewState({ loading: true }),
    loadingText: 'loading sessions…',
  });
  try {
    const termData = await api('/api/terminals');
    state.localTerminals = termData.terminals || [];
    renderRail();
    renderActiveTerminals(state.localTerminals);
  } catch (err) {
    if (err.message === 'Unauthorized') return;
    renderListState(els.activeTerminals, {
      viewState: resolveListViewState({ error: err }),
      errorText: err.message || 'failed to load sessions',
      onRetry: () => loadDrawerTerminals(),
    });
  }
}

async function loadRecentWorkspaces() {
  renderListState(els.recentWorkspaces, {
    viewState: resolveListViewState({ loading: true }),
    loadingText: 'loading workspaces…',
  });
  try {
    const recentData = await api('/api/workspaces/recent');
    renderRecentWorkspaces(recentData.workspaces || []);
  } catch (err) {
    if (err.message === 'Unauthorized') return;
    renderListState(els.recentWorkspaces, {
      viewState: resolveListViewState({ error: err }),
      errorText: err.message || 'failed to load workspaces',
      onRetry: () => loadRecentWorkspaces(),
    });
  }
}

async function refreshDrawer() {
  await Promise.allSettled([
    loadDrawerTerminals(),
    loadRecentWorkspaces(),
    loadBrowseDirs(state.browsePath || state.cwd || state.homeDir),
  ]);
}

function makeStatusPill(t) {
  const label = t.status === 'working'
    ? 'working'
    : t.status === 'error'
      ? 'error'
      : (t.status === 'done' && t.in_inbox ? 'done' : '');
  if (!label) return null;
  const pill = document.createElement('span');
  pill.className = `StatusPill is-${label} Mono`;
  pill.textContent = label;
  return pill;
}

function renderInboxTerminals(alive, q) {
  if (!els.inboxSection || !els.inboxTerminals) return;
  els.inboxTerminals.replaceChildren();
  const inbox = q ? filterTerminals(selectInboxTerminals(alive), q, state.homeDir) : selectInboxTerminals(alive);
  els.inboxSection.hidden = inbox.length === 0;
  if (!inbox.length) return;
  if (els.inboxSessionsHead) els.inboxSessionsHead.textContent = `inbox · done (${inbox.length})`;

  for (const t of inbox) {
    const li = document.createElement('li');
    li.className = 'ListRow' + (t.term_id === state.termId ? ' is-active' : '');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ListBtn';
    const title = document.createElement('span');
    title.className = 'ListBtn-title';
    title.textContent = terminalDisplayTitle(t);
    const sub = document.createElement('span');
    sub.className = 'ListBtn-sub';
    sub.textContent = t.status_message || shortPath(t.cwd);
    btn.append(title, sub);
    btn.addEventListener('click', () => {
      closeDrawer();
      connectTerminalStream(t.term_id);
    });

    const pill = makeStatusPill(t);
    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'KillBtn';
    clearBtn.setAttribute('aria-label', `Clear ${terminalDisplayTitle(t)} from Inbox`);
    clearBtn.title = 'Clear from Inbox (keeps session open)';
    clearBtn.textContent = '×';
    clearBtn.addEventListener('click', async () => {
      try {
        await api(`/api/terminals/${encodeURIComponent(t.term_id)}/dismiss`, { method: 'POST' });
        t.in_inbox = false;
        renderRail();
        renderActiveTerminals(state.localTerminals);
      } catch (err) {
        showToast(err.message || 'failed to dismiss');
      }
    });

    if (pill) li.append(btn, pill, clearBtn);
    else li.append(btn, clearBtn);
    els.inboxTerminals.appendChild(li);
  }
}

function renderActiveTerminals(terminals) {
  els.activeTerminals.replaceChildren();
  const q = (els.drawerSearch?.value || '').trim().toLowerCase();
  const alive = terminals.filter((t) => t.alive);
  renderInboxTerminals(alive, q);
  if (els.drawerTitle) els.drawerTitle.textContent = `sessions // ${alive.length}`;
  if (els.activeSessionsHead) els.activeSessionsHead.textContent = `active sessions (${alive.length})`;

  const unpinnedIdle = alive.filter((t) => t.term_id !== state.termId && !state.webPinned.has(t.term_id));
  if (els.btnCloseIdle) {
    els.btnCloseIdle.hidden = unpinnedIdle.length < 2;
    els.btnCloseIdle.textContent = `close ${unpinnedIdle.length} others`;
  }

  const filtered = filterTerminals(alive, q, state.homeDir);
  const viewState = resolveListViewState({ count: filtered.length });

  if (viewState !== 'ready') {
    renderListState(els.activeTerminals, {
      viewState,
      emptyText: q ? 'no matching sessions' : 'no active sessions',
    });
    return;
  }
  els.activeTerminals.dataset.viewState = 'ready';

  for (const t of filtered) {
    const li = document.createElement('li');
    li.className = 'ListRow' + (t.term_id === state.termId ? ' is-active' : '');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ListBtn';
    const title = document.createElement('span');
    title.className = 'ListBtn-title';
    title.textContent = terminalDisplayTitle(t);
    const sub = document.createElement('span');
    sub.className = 'ListBtn-sub';
    sub.textContent = shortPath(t.cwd);
    btn.append(title, sub);
    btn.addEventListener('click', () => {
      closeDrawer();
      connectTerminalStream(t.term_id);
    });

    const pin = document.createElement('button');
    pin.type = 'button';
    const pinned = state.webPinned.has(t.term_id);
    pin.className = 'PinBtn' + (pinned ? ' is-pinned' : '');
    pin.setAttribute('aria-label', pinned ? 'Unpin from rail' : 'Pin to rail');
    pin.textContent = pinned ? '■' : '□';
    pin.addEventListener('click', () => {
      if (state.webPinned.has(t.term_id)) state.webPinned.delete(t.term_id);
      else state.webPinned.add(t.term_id);
      saveWebPinned(state.webPinned);
      renderRail();
      renderActiveTerminals(state.localTerminals);
    });

    const kill = document.createElement('button');
    kill.type = 'button';
    kill.className = 'KillBtn';
    kill.setAttribute('aria-label', `Close ${t.cwd}`);
    kill.textContent = '×';
    kill.addEventListener('click', async () => {
      try {
        await api(`/api/terminals/${encodeURIComponent(t.term_id)}`, { method: 'DELETE' });
        if (t.term_id === state.termId) {
          if (state.es) {
            state.es.close();
            state.es = null;
          }
          inputQueue.clear(t.term_id);
          resizeScheduler.reset();
          state.termId = null;
          state.lastSeq = 0;
          state.term?.reset();
        }
        await refreshDrawer();
      } catch (err) {
        showToast(err.message || 'failed to close session');
      }
    });
    const pill = makeStatusPill(t);
    if (pill) li.append(btn, pill, pin, kill);
    else li.append(btn, pin, kill);
    els.activeTerminals.appendChild(li);
  }
}

els.drawerSearch?.addEventListener('input', () => renderActiveTerminals(state.localTerminals));
els.btnCloseIdle?.addEventListener('click', async () => {
  const targets = state.localTerminals.filter((t) => t.alive && t.term_id !== state.termId && !state.webPinned.has(t.term_id));
  await Promise.allSettled(targets.map((t) => api(`/api/terminals/${encodeURIComponent(t.term_id)}`, { method: 'DELETE' })));
  showToast(`closed ${targets.length} sessions`);
  await refreshDrawer();
});

function renderRecentWorkspaces(workspaces) {
  const list = workspaces || [];
  const viewState = resolveListViewState({ count: list.length });
  if (viewState !== 'ready') {
    renderListState(els.recentWorkspaces, {
      viewState,
      emptyText: 'no recent workspaces',
    });
    return;
  }
  els.recentWorkspaces.dataset.viewState = 'ready';
  els.recentWorkspaces.replaceChildren();
  for (const ws of list) {
    const li = document.createElement('li');
    li.className = 'ListRow';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ListBtn';
    const title = document.createElement('span');
    title.className = 'ListBtn-title';
    title.textContent = ws.name;
    const sub = document.createElement('span');
    sub.className = 'ListBtn-sub';
    sub.textContent = shortPath(ws.path);
    btn.append(title, sub);
    btn.addEventListener('click', () => openOrCreateTerminalIn(ws.path));
    li.appendChild(btn);
    els.recentWorkspaces.appendChild(li);
  }
}

let browseReqId = 0;
async function loadBrowseDirs(dirPath) {
  const reqId = ++browseReqId;
  renderListState(els.browseDirs, {
    viewState: resolveListViewState({ loading: true }),
    loadingText: 'loading folders…',
  });
  const qs = dirPath ? `?path=${encodeURIComponent(dirPath)}` : '';
  let data;
  try {
    data = await api(`/api/workspaces/browse${qs}`);
  } catch (err) {
    if (reqId !== browseReqId || err.message === 'Unauthorized') return;
    renderListState(els.browseDirs, {
      viewState: resolveListViewState({ error: err }),
      errorText: err.message || 'failed to browse folder',
      onRetry: () => loadBrowseDirs(dirPath),
    });
    return;
  }
  if (reqId !== browseReqId) return;
  state.browsePath = data.path;
  els.browsePath.textContent = shortPath(data.path);
  els.openPathInput.value = data.path;
  els.browseUp.hidden = !data.parent;
  els.browseUp.dataset.parent = data.parent || '';
  const dirs = data.dirs || [];
  const viewState = resolveListViewState({ count: dirs.length });
  if (viewState !== 'ready') {
    renderListState(els.browseDirs, {
      viewState,
      emptyText: 'no subfolders',
    });
    return;
  }
  els.browseDirs.dataset.viewState = 'ready';
  els.browseDirs.replaceChildren();
  for (const d of dirs) {
    const li = document.createElement('li');
    li.className = 'ListRow';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ListBtn';
    const title = document.createElement('span');
    title.className = 'ListBtn-title';
    title.textContent = `▸ ${d.name}/`;
    btn.appendChild(title);
    btn.addEventListener('click', () => loadBrowseDirs(d.path));
    li.appendChild(btn);
    els.browseDirs.appendChild(li);
  }
}

function triggerFileDownload(url, name) {
  if (!url) return;
  const a = document.createElement('a');
  a.href = url;
  a.download = name || '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function mintScopedPreviewUrl(relPath) {
  if (!state.termId || !relPath) return null;
  const data = await api(`/api/terminals/${encodeURIComponent(state.termId)}/preview-link`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: relPath, scope: 'file' }),
  });
  return data?.url ? new URL(data.url, window.location.origin).toString() : null;
}

function hasAndroidExternalBrowser() {
  return Boolean(window.AndroidQuartz && typeof window.AndroidQuartz.openExternal === 'function');
}

function openExternalPreview(file) {
  if (!file || !file.preview_url) return;
  if (hasAndroidExternalBrowser()) {
    void mintScopedPreviewUrl(file.rel_path)
      .then((absUrl) => {
        if (absUrl) {
          window.AndroidQuartz.openExternal(absUrl);
        } else {
          openPreview(file);
        }
      })
      .catch(() => openPreview(file));
    return;
  }
  if (!window.AndroidQuartz) {
    const win = window.open(file.preview_url, '_blank', 'noopener,noreferrer');
    if (win) return;
  }
  openPreview(file);
}

function openOrDownloadArtifact(artifact) {
  if (!artifact) return;
  if (artifact.preview_url) {
    openExternalPreview(artifact);
  } else if (artifact.download_url) {
    triggerFileDownload(artifact.download_url, artifact.name);
  }
}

function setFilesTab(tab) {
  const next = tab === 'artifacts' ? 'artifacts' : 'files';
  state.filesTab = next;
  const isArtifacts = next === 'artifacts';
  els.filesTabArtifacts?.classList.toggle('is-active', isArtifacts);
  els.filesTabArtifacts?.setAttribute('aria-selected', String(isArtifacts));
  els.filesTabFiles?.classList.toggle('is-active', !isArtifacts);
  els.filesTabFiles?.setAttribute('aria-selected', String(!isArtifacts));
  if (els.filesPanelArtifacts) els.filesPanelArtifacts.hidden = !isArtifacts;
  if (els.filesPanelFiles) els.filesPanelFiles.hidden = isArtifacts;
}

function formatFileMeta(item) {
  const parts = [];
  if (item.size > 0) parts.push(formatArtifactSize(item.size));
  const mime = String(item.mime_type || '');
  if (item.is_html || mime === 'text/html') parts.push('html');
  else if (item.is_svg || mime === 'image/svg+xml') parts.push('svg');
  else if (item.is_image || mime.startsWith('image/')) parts.push('image');
  else if (mime && mime !== 'application/octet-stream' && mime !== 'inode/directory') {
    parts.push(mime.split('/').at(-1));
  }
  return parts.join(' · ');
}

function buildFlatRow(item, { isArtifact = false, onOpen }) {
  const li = document.createElement('li');
  li.className = 'FlatRow';

  const mainBtn = document.createElement('button');
  mainBtn.type = 'button';
  mainBtn.className = 'FlatRow-main';
  mainBtn.addEventListener('click', onOpen);

  const glyph = document.createElement('span');
  glyph.className = 'FlatRow-glyph' + (isArtifact || item.preview_url ? ' is-accent' : '');
  glyph.textContent = item.is_dir ? '▸' : (item.preview_url ? '◫' : '·');

  const textWrap = document.createElement('span');
  textWrap.className = 'FlatRow-text';
  const name = document.createElement('span');
  name.className = 'FlatRow-name';
  name.textContent = item.name + (item.is_dir ? '/' : '');
  name.title = item.rel_path || item.name;
  textWrap.appendChild(name);

  if (!item.is_dir) {
    const metaText = formatFileMeta(item);
    if (metaText) {
      const meta = document.createElement('span');
      meta.className = 'FlatRow-meta';
      meta.textContent = metaText;
      textWrap.appendChild(meta);
    }
  }

  mainBtn.append(glyph, textWrap);
  li.appendChild(mainBtn);

  if (!item.is_dir && item.download_url) {
    const dl = document.createElement('a');
    dl.className = 'FlatRow-action Mono';
    dl.href = item.download_url;
    dl.download = item.name;
    dl.setAttribute('aria-label', `Download ${item.name}`);
    dl.title = 'Download';
    dl.textContent = '↓';
    li.appendChild(dl);
  }
  return li;
}

function renderArtifacts() {
  const items = state.artifacts || [];
  if (els.filesArtifactsCount) {
    els.filesArtifactsCount.hidden = items.length === 0;
    els.filesArtifactsCount.textContent = items.length > 0 ? String(items.length) : '';
  }
  if (!els.filesArtifactsList) return;
  if (items.length === 0) {
    renderListState(els.filesArtifactsList, {
      viewState: resolveListViewState({ count: 0 }),
      emptyText: 'no artifacts yet in this session',
    });
    return;
  }
  els.filesArtifactsList.dataset.viewState = 'ready';
  els.filesArtifactsList.replaceChildren();
  for (const art of items) {
    els.filesArtifactsList.appendChild(
      buildFlatRow(art, {
        isArtifact: true,
        onOpen: () => {
          els.filesDialog.close();
          openOrDownloadArtifact(art);
        },
      }),
    );
  }
}

async function loadArtifacts(termId) {
  if (!termId) return;
  try {
    const data = await api(`/api/terminals/${encodeURIComponent(termId)}/artifacts`);
    if (termId !== state.termId) return;
    state.artifacts = Array.isArray(data.artifacts) ? data.artifacts : [];
    renderArtifacts();
  } catch {
    // Keep current artifact state if endpoint fails during transient reconnect.
  }
}

let currentPreviewFile = null;

function openPreview(file) {
  currentPreviewFile = file;
  els.previewTitle.textContent = file.name;
  els.previewFrame.src = file.preview_url;
  els.previewDownload.href = file.download_url || file.preview_url;
  els.previewDownload.download = file.name;
  els.previewNewtab.href = file.preview_url;
  els.previewDialog.showModal();
}

function renderFileList() {
  const query = (els.filesFilter?.value || '').trim().toLowerCase();
  const entries = query
    ? state.currentFileEntries.filter((e) => e.name.toLowerCase().includes(query))
    : state.currentFileEntries;
  const viewState = resolveListViewState({ count: entries.length });
  if (viewState !== 'ready') {
    renderListState(els.filesList, {
      viewState,
      emptyText: query ? 'no matching files' : 'folder is empty',
    });
    return;
  }
  els.filesList.dataset.viewState = 'ready';
  els.filesList.replaceChildren();
  for (const entry of entries) {
    els.filesList.appendChild(
      buildFlatRow(entry, {
        onOpen: () => {
          if (entry.is_dir) {
            void loadFiles(entry.rel_path);
            return;
          }
          if (entry.preview_url) {
            els.filesDialog.close();
            openOrDownloadArtifact(entry);
          } else if (entry.download_url) {
            triggerFileDownload(entry.download_url, entry.name);
          }
        },
      }),
    );
  }
}

let filesReqId = 0;
async function loadFiles(subpath = '') {
  const reqId = ++filesReqId;
  if (!state.termId) {
    renderListState(els.filesList, {
      viewState: resolveListViewState({ count: 0 }),
      emptyText: 'no active terminal',
    });
    return;
  }
  renderListState(els.filesList, {
    viewState: resolveListViewState({ loading: true }),
    loadingText: 'loading files…',
  });
  if (els.filesRefresh) els.filesRefresh.disabled = true;
  const qs = subpath ? `?path=${encodeURIComponent(subpath)}` : '';
  try {
    const data = await api(`/api/terminals/${encodeURIComponent(state.termId)}/files${qs}`);
    if (reqId !== filesReqId) return;
    state.currentFilesPath = data.path || '';
    state.currentFileEntries = data.entries || [];
    els.filesCwdLabel.textContent = '/' + (data.path || '');
    els.filesUp.hidden = data.parent === null;
    els.filesUp.dataset.parent = data.parent || '';
    if (els.filesFilter) els.filesFilter.value = '';
    renderFileList();
  } catch (err) {
    if (reqId !== filesReqId || err.message === 'Unauthorized') return;
    renderListState(els.filesList, {
      viewState: resolveListViewState({ error: err }),
      errorText: err.message || 'failed to load files',
      onRetry: () => loadFiles(subpath),
    });
  } finally {
    if (reqId === filesReqId && els.filesRefresh) els.filesRefresh.disabled = false;
  }
}

for (const btn of document.querySelectorAll('[data-theme-choice]')) {
  btn.addEventListener('click', () => applyThemeChoice(btn.dataset.themeChoice));
}

darkMql.addEventListener('change', () => {
  if (storedThemeChoice() === 'system') applyThemeChoice('system', { persist: false });
});

window.addEventListener('storage', (ev) => {
  if (ev.key === 'color-scheme') applyThemeChoice(storedThemeChoice(), { persist: false });
  if (ev.key === 'quartz_accent') applyAccentChoice(storedAccentChoice(), { persist: false });
});

applyThemeChoice(storedThemeChoice(), { persist: false });
applyAccentChoice(storedAccentChoice(), { persist: false });

els.openPathForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const target = els.openPathInput.value.trim();
  if (!target) return;
  try { await openOrCreateTerminalIn(target); } catch (err) { showToast(err.message); }
});

els.browseUp.addEventListener('click', () => loadBrowseDirs(els.browseUp.dataset.parent || ''));
els.browseOpenHere.addEventListener('click', async () => {
  if (!state.browsePath) return;
  try { await openOrCreateTerminalIn(state.browsePath, { forceNew: true }); } catch (err) { showToast(err.message); }
});

function uploadFilesWithProgress(files) {
  if (!state.termId || !files?.length) return Promise.resolve();
  const fd = new FormData();
  let totalBytes = 0;
  for (const f of files) {
    fd.append('files', f, f.name || 'upload.bin');
    totalBytes += f.size || 0;
  }
  const url = `/api/terminals/${encodeURIComponent(state.termId)}/upload?inject=1`;
  showToast('uploading…');
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url, true);
    xhr.withCredentials = true;
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && totalBytes > 1024 * 1024) {
        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
        showToast(`uploading ${pct}%…`);
      }
    };
    xhr.onload = () => {
      try {
        const data = JSON.parse(xhr.responseText || '{}');
        if (xhr.status >= 200 && xhr.status < 300) {
          showToast(`inserted ${(data.files || []).length} @file mention(s)`);
        } else {
          showToast(data.error || `upload failed (${xhr.status})`);
        }
      } catch {
        showToast(xhr.status >= 200 && xhr.status < 300 ? 'uploaded' : `upload failed (${xhr.status})`);
      }
      resolve();
    };
    xhr.onerror = () => {
      showToast('upload failed (network error)');
      resolve();
    };
    xhr.send(fd);
  });
}

els.btnAttach.addEventListener('click', () => els.fileInput.click());
els.fileInput.addEventListener('change', async () => {
  try {
    await uploadFilesWithProgress(els.fileInput.files);
  } finally {
    els.fileInput.value = '';
  }
});

// Drag-and-drop file upload onto the terminal workspace.
let dropDepth = 0;
const dropTarget = document.body;
dropTarget.addEventListener('dragenter', (ev) => {
  if (!ev.dataTransfer?.types?.includes('Files')) return;
  ev.preventDefault();
  dropDepth += 1;
  dropTarget.classList.add('drop-active');
});
dropTarget.addEventListener('dragover', (ev) => {
  if (!ev.dataTransfer?.types?.includes('Files')) return;
  ev.preventDefault();
  ev.dataTransfer.dropEffect = 'copy';
});
dropTarget.addEventListener('dragleave', () => {
  dropDepth = Math.max(0, dropDepth - 1);
  if (dropDepth === 0) dropTarget.classList.remove('drop-active');
});
dropTarget.addEventListener('drop', async (ev) => {
  if (!ev.dataTransfer?.files?.length) return;
  ev.preventDefault();
  dropDepth = 0;
  dropTarget.classList.remove('drop-active');
  await uploadFilesWithProgress(ev.dataTransfer.files);
});

els.btnFiles.addEventListener('click', async () => {
  renderArtifacts();
  setFilesTab(state.artifacts.length > 0 ? 'artifacts' : 'files');
  els.filesDialog.showModal();
  await loadFiles('');
});
els.filesTabArtifacts?.addEventListener('click', () => setFilesTab('artifacts'));
els.filesTabFiles?.addEventListener('click', () => setFilesTab('files'));
els.filesUp.addEventListener('click', () => loadFiles(els.filesUp.dataset.parent || ''));
els.filesRefresh.addEventListener('click', () => loadFiles(state.currentFilesPath));
els.filesFilter?.addEventListener('input', () => renderFileList());
els.previewDialog?.addEventListener('close', () => {
  els.previewFrame.src = 'about:blank';
  currentPreviewFile = null;
});
els.previewNewtab?.addEventListener('click', (ev) => {
  if (!hasAndroidExternalBrowser() || !currentPreviewFile?.rel_path) return;
  ev.preventDefault();
  void mintScopedPreviewUrl(currentPreviewFile.rel_path)
    .then((absUrl) => {
      if (absUrl) window.AndroidQuartz.openExternal(absUrl);
      else showToast('could not create browser link');
    })
    .catch(() => showToast('could not create browser link'));
});
els.btnJumpBottom.addEventListener('click', () => {
  state.term?.scrollToBottom();
  updateJumpBottomVisibility();
});

els.authForm.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  els.authError.hidden = true;
  const token = els.authTokenInput.value.trim();
  const res = await fetch('/api/auth/login', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) {
    els.authError.textContent = 'invalid token';
    els.authError.hidden = false;
    return;
  }
  els.authDialog.close();
  els.authTokenInput.value = '';
  await boot();
});

window.QuartzBridge = {
  openTerminal: connectTerminalStream,
  createTerminalIn(cwd) { return createTerminalIn(cwd); },
  getCurrentTerminalId() { return state.termId; },
  sendInput(data, applyMods = false, termId = null) {
    if (!data) return;
    sendInput(applyMods ? applyArmedModifiers(data) : data, termId || state.termId);
  },
  setModifiers(ctrl, alt) {
    state.ctrlArmed = Boolean(ctrl);
    state.altArmed = Boolean(alt);
  },
  focusTerminal() {
    state.term?.focus();
  },
  getTheme() {
    return resolvedThemeName(storedThemeChoice());
  },
  getThemeChoice() {
    return storedThemeChoice();
  },
  setTheme(choice) {
    if (choice === 'system' || choice === 'dark' || choice === 'light') {
      applyThemeChoice(choice, { persist: true });
    }
  },
  setAccent(choice) {
    if (typeof choice === 'string') {
      applyAccentChoice(choice.trim().toLowerCase(), { persist: true });
    }
  },
  setFontSize(size) {
    if (!isValidFontSize(size)) return;
    const n = Number(size);
    state.fontSize = n;
    try { localStorage.setItem('quartz_term_font', String(n)); } catch {}
    if (state.term) {
      state.term.options.fontSize = n;
      scheduleResize();
    }
  },
  setAndroidHeader(_machineName, totalSessions) {
    if (els.railTotal && typeof totalSessions === 'number' && !Array.isArray(state.androidRailSessions)) {
      els.railTotal.textContent = String(totalSessions);
    }
  },
  setRailSessions(sessionsList) {
    if (Array.isArray(sessionsList)) {
      state.androidRailSessions = sessionsList;
      renderRail();
    }
  },
};

const apkSettingsBtn = document.getElementById('btn-apk-settings');
if (apkSettingsBtn && window.AndroidQuartz && typeof window.AndroidQuartz.openSettings === 'function') {
  apkSettingsBtn.hidden = false;
  apkSettingsBtn.addEventListener('click', () => {
    closeDrawer();
    window.AndroidQuartz.openSettings();
  });
}

async function boot() {
  try {
    const info = await api('/api/info');
    state.defaultCwd = info.default_cwd;
    state.homeDir = info.home || '';
    initXterm();
    connectNotificationStream();

    const params = new URLSearchParams(window.location.search);
    const requestedTerm = params.get('term') || safeGetStorage('quartz_last_term');
    const list = await api('/api/terminals');
    state.localTerminals = list.terminals || [];
    const alive = state.localTerminals.filter((t) => t.alive);
    renderRail();
    const match = alive.find((t) => t.term_id === requestedTerm) || alive[0];
    if (match) {
      connectTerminalStream(match.term_id);
    } else {
      await openOrCreateTerminalIn(info.default_cwd);
    }
  } catch (err) {
    if (err.message !== 'Unauthorized') {
      setConnStatus('disconnected');
      showToast(err.message);
    }
  }
}

boot();
