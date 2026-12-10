const XTERM_THEMES = {
  dark: {
    background: '#0c0e11',
    foreground: '#e4e7ec',
    cursor: '#2dd4bf',
    selectionBackground: '#264f78',
    black: '#111419',
    red: '#f87171',
    green: '#34d399',
    yellow: '#eab308',
    blue: '#60a5fa',
    magenta: '#c084fc',
    cyan: '#2dd4bf',
    white: '#e4e7ec',
    brightBlack: '#6b7280',
  },
  light: {
    background: '#f7f7f5',
    foreground: '#141619',
    cursor: '#0a7e8c',
    selectionBackground: '#bfdbfe',
    black: '#141619',
    red: '#c62828',
    green: '#157a3c',
    yellow: '#a16207',
    blue: '#2563eb',
    magenta: '#9333ea',
    cyan: '#0a7e8c',
    white: '#eeefe9',
    brightBlack: '#555b65',
  },
};

const darkMql = window.matchMedia('(prefers-color-scheme: dark)');

function storedThemeChoice() {
  try {
    const v = localStorage.getItem('color-scheme');
    if (v === 'light' || v === 'dark') return v;
  } catch {}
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
    try {
      if (choice === 'system') localStorage.removeItem('color-scheme');
      else localStorage.setItem('color-scheme', choice);
    } catch {}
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

function sessionCode(cwd, fallback = 'QZ') {
  const base = (cwd || '').replace(/\/+$/, '').split('/').at(-1) || '';
  if (!base || base === '~') return 'HM';
  const parts = base.split(/[-_.\s]+/).filter(Boolean);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return base.slice(0, 2).toUpperCase() || fallback;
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
  fontSize: Number(localStorage.getItem('quartz_term_font') || (window.innerWidth < 640 ? 12 : 14)),
  currentFilesPath: '',
  currentFileEntries: [],
  ctrlArmed: false,
  altArmed: false,
  localTerminals: [],
  androidRailSessions: null,
  webPinned: loadWebPinned(),
  mruOrder: [],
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
  btnJumpBottom: document.getElementById('btn-jump-bottom'),
  fileInput: document.getElementById('term-file-input'),
  btnAttach: document.getElementById('btn-term-attach'),
  btnFiles: document.getElementById('btn-term-files'),
  drawer: document.getElementById('drawer'),
  drawerTitle: document.getElementById('drawer-title'),
  drawerSearch: document.getElementById('drawer-search'),
  drawerClose: document.getElementById('drawer-close'),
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
  filesUp: document.getElementById('files-up'),
  filesCwdLabel: document.getElementById('files-cwd-label'),
  filesRefresh: document.getElementById('files-refresh'),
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
  if (!p) return '';
  if (state.homeDir && p === state.homeDir) return '~';
  if (state.homeDir && p.startsWith(state.homeDir + '/')) return '~' + p.slice(state.homeDir.length);
  return p;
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

function decodeB64Bytes(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function touchMru(termId) {
  if (!termId) return;
  state.mruOrder = [termId, ...state.mruOrder.filter((id) => id !== termId)].slice(0, 64);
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
    const alive = state.localTerminals.filter((t) => t.alive);
    totalCount = alive.length;
    const rank = (t) => {
      const mruIdx = state.mruOrder.indexOf(t.term_id);
      const mruScore = mruIdx >= 0 ? (100 - mruIdx) : 0;
      return (t.term_id === state.termId ? 4000 : 0)
        + (state.webPinned.has(t.term_id) ? 2000 : 0)
        + mruScore;
    };
    items = [...alive]
      .sort((a, b) => rank(b) - rank(a))
      .slice(0, 5)
      .map((t) => ({
        termId: t.term_id,
        machineId: null,
        code: sessionCode(t.title || shortPath(t.cwd)),
        label: t.title || shortPath(t.cwd),
        active: t.term_id === state.termId,
        pinned: state.webPinned.has(t.term_id),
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
    pip.className = 'RailSlot-pip';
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
if (localStorage.getItem('quartz_rail_collapsed') === '1') {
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

function toCtrlChar(ch) {
  if (!ch) return ch;
  const code = ch.charCodeAt(0);
  if (code >= 0x61 && code <= 0x7a) return String.fromCharCode(code - 0x60);
  if (code >= 0x40 && code <= 0x5f) return String.fromCharCode(code - 0x40);
  if (ch === ' ') return '\x00';
  if (ch === '-') return '\x1f';
  if (ch === '?') return '\x7f';
  return ch;
}

function applyArmedModifiers(data) {
  if (!data || (!state.ctrlArmed && !state.altArmed)) return data;
  const useCtrl = state.ctrlArmed;
  const useAlt = state.altArmed;
  state.ctrlArmed = false;
  state.altArmed = false;
  notifyAndroidModifiers();

  let head = data[0];
  const rest = data.slice(1);
  if (useCtrl) head = toCtrlChar(head);
  if (useAlt) head = '\x1b' + head;
  return head + rest;
}

async function sendInput(data) {
  if (!state.termId || !data) return;
  try {
    await api(`/api/terminals/${encodeURIComponent(state.termId)}/input`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ data }),
    });
  } catch (err) {
    showToast(err.message);
  }
}

async function syncResize() {
  if (!state.term || !state.fitAddon) return;
  state.fitAddon.fit();
  if (!state.termId) return;
  try {
    await api(`/api/terminals/${encodeURIComponent(state.termId)}/resize`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cols: state.term.cols, rows: state.term.rows }),
    });
  } catch {}
}

function updateJumpBottomVisibility() {
  if (!state.term) return;
  const buf = state.term.buffer.active;
  const scrolledUp = buf.baseY - buf.viewportY > 2;
  els.btnJumpBottom.hidden = !scrolledUp;
}

let resizeTimer = null;
function scheduleResize() {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => syncResize(), 160);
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
  setTimeout(() => syncResize(), 150);
  window.addEventListener('resize', scheduleResize);
}

function connectTerminalStream(termId, { force = false, afterSeq = null } = {}) {
  if (!force && termId === state.termId && state.es && state.es.readyState !== EventSource.CLOSED) {
    state.term?.focus();
    state.term?.scrollToBottom();
    return;
  }
  const switchingTerm = termId !== state.termId;
  if (switchingTerm) {
    state.lastSeq = 0;
  }
  if (state.es) {
    state.es.close();
    state.es = null;
  }
  state.termId = termId;
  touchMru(termId);
  localStorage.setItem('quartz_last_term', termId);
  renderRail();

  if (window.AndroidQuartz && typeof window.AndroidQuartz.onActiveTerminalChanged === 'function') {
    window.AndroidQuartz.onActiveTerminalChanged(termId);
  }
  const qs = afterSeq !== null ? `?after_seq=${encodeURIComponent(String(afterSeq))}` : '';
  const es = new EventSource(`/api/terminals/${encodeURIComponent(termId)}/stream${qs}`);
  state.es = es;

  es.addEventListener('connected', (ev) => {
    const data = JSON.parse(ev.data);
    state.cwd = data.cwd || state.cwd;
    if (typeof data.seq === 'number') state.lastSeq = data.seq;
    if (state.term) {
      const isDelta = data.replay_mode === 'delta';
      if (!isDelta) {
        state.term.reset();
      }
      if (data.replay_b64) {
        state.term.write(decodeB64Bytes(data.replay_b64), () => {
          state.term?.scrollToBottom();
          syncResize();
        });
        return;
      }
    }
    syncResize();
  });

  es.addEventListener('output', (ev) => {
    const data = JSON.parse(ev.data);
    if (typeof data.seq === 'number') state.lastSeq = data.seq;
    if (data.b64 && state.term) state.term.write(decodeB64Bytes(data.b64));
  });

  es.addEventListener('exit', (ev) => {
    const data = JSON.parse(ev.data);
    showToast(`quartz exited (${data.exit_code ?? 0})`);
    if (window.AndroidQuartz && typeof window.AndroidQuartz.onTerminalExited === 'function') {
      window.AndroidQuartz.onTerminalExited(termId);
    }
    refreshLocalTerminals();
  });
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && state.termId) {
    if (!state.es || state.es.readyState === EventSource.CLOSED) {
      connectTerminalStream(state.termId, { force: true, afterSeq: state.lastSeq });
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

async function refreshDrawer() {
  try {
    const [termData, recentData] = await Promise.all([
      api('/api/terminals'),
      api('/api/workspaces/recent'),
    ]);
    state.localTerminals = termData.terminals || [];
    renderRail();
    renderActiveTerminals(state.localTerminals);
    renderRecentWorkspaces(recentData.workspaces || []);
    await loadBrowseDirs(state.browsePath || state.cwd || state.homeDir);
  } catch (err) {
    if (err.message !== 'Unauthorized') showToast(err.message);
  }
}

function renderActiveTerminals(terminals) {
  els.activeTerminals.replaceChildren();
  const q = (els.drawerSearch?.value || '').trim().toLowerCase();
  const alive = terminals.filter((t) => t.alive);
  if (els.drawerTitle) els.drawerTitle.textContent = `sessions // ${alive.length}`;
  if (els.activeSessionsHead) els.activeSessionsHead.textContent = `active sessions (${alive.length})`;

  const unpinnedIdle = alive.filter((t) => t.term_id !== state.termId && !state.webPinned.has(t.term_id));
  if (els.btnCloseIdle) {
    els.btnCloseIdle.hidden = unpinnedIdle.length < 2;
    els.btnCloseIdle.textContent = `close ${unpinnedIdle.length} others`;
  }

  const filtered = q
    ? alive.filter((t) => shortPath(t.cwd).toLowerCase().includes(q) || t.cwd.toLowerCase().includes(q))
    : alive;

  if (!filtered.length) {
    const li = document.createElement('li');
    li.className = 'ListRow Muted Mono';
    li.textContent = q ? 'no matching sessions' : 'none';
    els.activeTerminals.appendChild(li);
    return;
  }

  for (const t of filtered) {
    const li = document.createElement('li');
    li.className = 'ListRow' + (t.term_id === state.termId ? ' is-active' : '');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ListBtn';
    const title = document.createElement('span');
    title.className = 'ListBtn-title';
    title.textContent = t.title || (t.cwd.split('/').at(-1) || t.cwd);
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
      await api(`/api/terminals/${encodeURIComponent(t.term_id)}`, { method: 'DELETE' });
      if (t.term_id === state.termId) {
        state.termId = null;
        state.term?.reset();
      }
      await refreshDrawer();
    });
    li.append(btn, pin, kill);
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
  els.recentWorkspaces.replaceChildren();
  for (const ws of workspaces) {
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

async function loadBrowseDirs(dirPath) {
  const qs = dirPath ? `?path=${encodeURIComponent(dirPath)}` : '';
  const data = await api(`/api/workspaces/browse${qs}`);
  state.browsePath = data.path;
  els.browsePath.textContent = shortPath(data.path);
  els.openPathInput.value = data.path;
  els.browseUp.hidden = !data.parent;
  els.browseUp.dataset.parent = data.parent || '';
  els.browseDirs.replaceChildren();
  for (const d of data.dirs || []) {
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

function openPreview(file) {
  els.previewTitle.textContent = file.name;
  els.previewFrame.src = file.preview_url;
  els.previewDownload.href = file.download_url || file.preview_url;
  els.previewDownload.download = file.name;
  els.previewNewtab.href = file.preview_url;
  els.previewDialog.showModal();
}

function renderFileList() {
  const query = (els.filesFilter?.value || '').trim().toLowerCase();
  els.filesList.replaceChildren();
  const entries = query
    ? state.currentFileEntries.filter((e) => e.name.toLowerCase().includes(query))
    : state.currentFileEntries;
  for (const entry of entries) {
    const li = document.createElement('li');
    li.className = 'FileRow';
    const name = document.createElement('span');
    name.className = 'FileRow-name';
    name.textContent = (entry.is_dir ? '▸ ' : '  ') + entry.name + (entry.is_dir ? '/' : '');
    li.appendChild(name);
    if (entry.is_dir) {
      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'ChipBtn Mono';
      openBtn.textContent = 'open';
      openBtn.addEventListener('click', () => loadFiles(entry.rel_path));
      li.appendChild(openBtn);
    } else {
      if (entry.preview_url) {
        const prevBtn = document.createElement('button');
        prevBtn.type = 'button';
        prevBtn.className = 'ChipBtn Mono';
        prevBtn.textContent = 'preview';
        prevBtn.addEventListener('click', () => {
          els.filesDialog.close();
          openPreview(entry);
        });
        li.appendChild(prevBtn);
      }
      if (entry.download_url) {
        const dl = document.createElement('a');
        dl.className = 'ChipBtn Mono';
        dl.href = entry.download_url;
        dl.download = entry.name;
        dl.textContent = 'download';
        li.appendChild(dl);
      }
    }
    els.filesList.appendChild(li);
  }
}

async function loadFiles(subpath = '') {
  if (!state.termId) return;
  const qs = subpath ? `?path=${encodeURIComponent(subpath)}` : '';
  const data = await api(`/api/terminals/${encodeURIComponent(state.termId)}/files${qs}`);
  state.currentFilesPath = data.path || '';
  state.currentFileEntries = data.entries || [];
  els.filesCwdLabel.textContent = '/' + (data.path || '');
  els.filesUp.hidden = data.parent === null;
  els.filesUp.dataset.parent = data.parent || '';
  if (els.filesFilter) els.filesFilter.value = '';
  renderFileList();
}

for (const btn of document.querySelectorAll('[data-theme-choice]')) {
  btn.addEventListener('click', () => applyThemeChoice(btn.dataset.themeChoice));
}

darkMql.addEventListener('change', () => {
  if (storedThemeChoice() === 'system') applyThemeChoice('system', { persist: false });
});

window.addEventListener('storage', (ev) => {
  if (ev.key === 'color-scheme') applyThemeChoice(storedThemeChoice(), { persist: false });
});

applyThemeChoice(storedThemeChoice(), { persist: false });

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

els.btnAttach.addEventListener('click', () => els.fileInput.click());
els.fileInput.addEventListener('change', async () => {
  if (!state.termId || !els.fileInput.files?.length) return;
  const fd = new FormData();
  for (const f of els.fileInput.files) fd.append('files', f, f.name || 'upload.bin');
  try {
    showToast('uploading…');
    const data = await api(`/api/terminals/${encodeURIComponent(state.termId)}/upload?inject=1`, {
      method: 'POST',
      body: fd,
    });
    showToast(`inserted ${(data.files || []).length} @file mention(s)`);
  } catch (err) {
    showToast(err.message);
  } finally {
    els.fileInput.value = '';
  }
});

els.btnFiles.addEventListener('click', async () => {
  els.filesDialog.showModal();
  try { await loadFiles(''); } catch (err) { showToast(err.message); }
});
els.filesUp.addEventListener('click', () => loadFiles(els.filesUp.dataset.parent || ''));
els.filesRefresh.addEventListener('click', () => loadFiles(state.currentFilesPath));
els.filesFilter?.addEventListener('input', () => renderFileList());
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
  sendInput(data, applyMods = false) {
    if (!data) return;
    sendInput(applyMods ? applyArmedModifiers(data) : data);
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
  setFontSize(size) {
    const n = Number(size);
    if (!Number.isFinite(n) || n < 9 || n > 24) return;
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
    const requestedTerm = params.get('term') || localStorage.getItem('quartz_last_term');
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
    if (err.message !== 'Unauthorized') showToast(err.message);
  }
}

boot();
