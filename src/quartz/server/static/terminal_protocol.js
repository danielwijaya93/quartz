export const XTERM_THEMES = {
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

export function sessionCode(cwd, fallback = 'QZ') {
  const base = (cwd || '').replace(/\/+$/, '').split('/').at(-1) || '';
  if (!base || base === '~') return 'HM';
  const parts = base.split(/[-_.\s]+/).filter(Boolean);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return base.slice(0, 2).toUpperCase() || fallback;
}

export function shortPath(p, homeDir = '') {
  if (!p) return '';
  if (homeDir && p === homeDir) return '~';
  if (homeDir && p.startsWith(homeDir + '/')) return '~' + p.slice(homeDir.length);
  return p;
}

export function decodeB64Bytes(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

export function toCtrlChar(ch) {
  if (!ch) return ch;
  const code = ch.charCodeAt(0);
  if (code >= 0x61 && code <= 0x7a) return String.fromCharCode(code - 0x60);
  if (code >= 0x40 && code <= 0x5f) return String.fromCharCode(code - 0x40);
  if (ch === ' ') return '\x00';
  if (ch === '-') return '\x1f';
  if (ch === '?') return '\x7f';
  return ch;
}

export function applyModifiersToInput(data, ctrlArmed, altArmed) {
  if (!data || (!ctrlArmed && !altArmed)) return data;
  let head = data[0];
  const rest = data.slice(1);
  if (ctrlArmed) head = toCtrlChar(head);
  if (altArmed) head = '\x1b' + head;
  return head + rest;
}

export function updateMruOrder(mruOrder, termId, maxItems = 64) {
  if (!termId) return mruOrder;
  return [termId, ...mruOrder.filter((id) => id !== termId)].slice(0, maxItems);
}

export function buildRailItems(
  terminals,
  { activeTermId = null, pinnedIds = new Set(), mruOrder = [], homeDir = '', maxSlots = 5 } = {},
) {
  const alive = (terminals || []).filter((t) => t.alive);
  const rank = (t) => {
    const mruIdx = mruOrder.indexOf(t.term_id);
    const mruScore = mruIdx >= 0 ? (100 - mruIdx) : 0;
    return (t.term_id === activeTermId ? 4000 : 0)
      + (pinnedIds.has(t.term_id) ? 2000 : 0)
      + mruScore;
  };
  const items = [...alive]
    .sort((a, b) => rank(b) - rank(a))
    .slice(0, maxSlots)
    .map((t) => {
      const label = t.title || shortPath(t.cwd, homeDir);
      return {
        termId: t.term_id,
        machineId: null,
        code: sessionCode(label),
        label,
        active: t.term_id === activeTermId,
        pinned: pinnedIds.has(t.term_id),
        status: t.status || 'idle',
        inInbox: Boolean(t.in_inbox),
      };
    });
  return { items, totalCount: alive.length };
}

export function filterTerminals(terminals, query, homeDir = '') {
  const alive = (terminals || []).filter((t) => t.alive);
  const q = (query || '').trim().toLowerCase();
  if (!q) return alive;
  return alive.filter(
    (t) =>
      shortPath(t.cwd, homeDir).toLowerCase().includes(q)
      || (t.cwd || '').toLowerCase().includes(q)
      || (t.title || '').toLowerCase().includes(q),
  );
}

export function buildStreamUrl(termId, afterSeq = null) {
  const qs = afterSeq !== null && afterSeq !== undefined
    ? `?after_seq=${encodeURIComponent(String(afterSeq))}`
    : '';
  return `/api/terminals/${encodeURIComponent(termId)}/stream${qs}`;
}

export function isValidFontSize(size) {
  const n = Number(size);
  return Number.isFinite(n) && n >= 9 && n <= 24;
}

export function selectInboxTerminals(terminals) {
  return (terminals || [])
    .filter((t) => t.alive && Boolean(t.in_inbox))
    .sort((a, b) => Number(b.status_updated_at || 0) - Number(a.status_updated_at || 0));
}

export function terminalDisplayTitle(term) {
  return term.title || (term.cwd.split('/').at(-1) || term.cwd);
}

export function createResizeScheduler({
  delayMs = 150,
  sendResize,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
} = {}) {
  let timer = null;
  let pending = null;
  let inFlight = false;
  let lastSent = { termId: null, cols: 0, rows: 0 };

  async function flush() {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    if (inFlight || !pending) return;

    const target = pending;
    pending = null;

    if (
      !target.force
      && lastSent.termId === target.termId
      && lastSent.cols === target.cols
      && lastSent.rows === target.rows
    ) {
      return;
    }

    inFlight = true;
    try {
      await sendResize(target.termId, target.cols, target.rows);
      lastSent = { termId: target.termId, cols: target.cols, rows: target.rows };
    } catch {
      if (
        lastSent.termId === target.termId
        && lastSent.cols === target.cols
        && lastSent.rows === target.rows
      ) {
        lastSent = { termId: null, cols: 0, rows: 0 };
      }
    } finally {
      inFlight = false;
      if (pending && timer === null) {
        void flush();
      }
    }
  }

  function schedule(termId, cols, rows, { force = false, immediate = false } = {}) {
    if (!termId || !cols || !rows) return;
    if (
      !force
      && !pending
      && lastSent.termId === termId
      && lastSent.cols === cols
      && lastSent.rows === rows
    ) {
      return;
    }
    pending = {
      termId,
      cols,
      rows,
      force: force || Boolean(pending && pending.termId === termId && pending.force),
    };
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    if (immediate) {
      void flush();
      return;
    }
    timer = setTimer(() => {
      timer = null;
      void flush();
    }, delayMs);
  }

  function cancel() {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    pending = null;
  }

  function reset() {
    cancel();
    lastSent = { termId: null, cols: 0, rows: 0 };
  }

  return { schedule, flush, cancel, reset };
}

export function createInputQueue({ sendChunk, onError } = {}) {
  const queue = [];
  let draining = false;

  async function drain() {
    if (draining) return;
    draining = true;
    try {
      while (queue.length > 0) {
        const item = queue.shift();
        try {
          await sendChunk(item.termId, item.data);
        } catch (err) {
          if (typeof onError === 'function') onError(err, item);
        }
      }
    } finally {
      draining = false;
    }
  }

  function enqueue(termId, data) {
    if (!termId || !data) return;
    const tail = queue.length > 0 ? queue[queue.length - 1] : null;
    if (tail && tail.termId === termId) {
      tail.data += data;
    } else {
      queue.push({ termId, data });
    }
    void drain();
  }

  function pendingCount() {
    return queue.length;
  }

  function clear(termId = null) {
    if (!termId) {
      queue.length = 0;
      return;
    }
    for (let i = queue.length - 1; i >= 0; i -= 1) {
      if (queue[i].termId === termId) queue.splice(i, 1);
    }
  }

  return { enqueue, pendingCount, clear };
}

export function formatSyncAge(ageMs) {
  if (ageMs === null || ageMs === undefined) return '';
  const n = Number(ageMs);
  if (!Number.isFinite(n)) return '';
  const secs = Math.max(0, Math.floor(n / 1000));
  if (secs < 5) return 'just now';
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

export function describeConnectionState(
  status,
  lastSyncMs = null,
  nowMs = Date.now(),
  { staleAfterMs = 15000 } = {},
) {
  const normalized = status === 'live' || status === 'reconnecting' || status === 'disconnected'
    ? status
    : 'connecting';
  const hasSync = typeof lastSyncMs === 'number' && Number.isFinite(lastSyncMs) && lastSyncMs > 0;
  const ageMs = hasSync ? Math.max(0, nowMs - lastSyncMs) : null;
  const ageText = hasSync ? formatSyncAge(ageMs) : '';

  if (normalized === 'live') {
    const stale = hasSync && ageMs >= staleAfterMs;
    return {
      state: 'live',
      label: stale && ageText ? `Live · Last synced ${ageText}` : 'Live',
      stale,
      canRetry: false,
    };
  }

  if (normalized === 'reconnecting') {
    return {
      state: 'reconnecting',
      label: ageText ? `Reconnecting · Last synced ${ageText}` : 'Reconnecting',
      stale: true,
      canRetry: true,
    };
  }

  if (normalized === 'disconnected') {
    return {
      state: 'disconnected',
      label: ageText ? `Offline · Last synced ${ageText}` : 'Offline',
      stale: true,
      canRetry: true,
    };
  }

  return {
    state: 'connecting',
    label: 'Connecting',
    stale: false,
    canRetry: false,
  };
}

export function resolveListViewState({ loading = false, error = null, count = 0 } = {}) {
  if (loading) return 'loading';
  if (error) return 'error';
  if (!count || count <= 0) return 'empty';
  return 'ready';
}

export function formatArtifactSize(bytes) {
  const n = Math.max(0, Number(bytes) || 0);
  if (n < 1024) return `${Math.floor(n)} B`;
  if (n < 1024 * 1024) {
    const kb = n / 1024;
    return kb >= 10 ? `${Math.round(kb)} KB` : `${kb.toFixed(1)} KB`;
  }
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function mergeArtifact(list, artifact, maxItems = 50) {
  if (!artifact || !artifact.rel_path) return Array.isArray(list) ? list : [];
  const existing = Array.isArray(list) ? list : [];
  const filtered = existing.filter((item) => item && item.rel_path !== artifact.rel_path);
  return [artifact, ...filtered].slice(0, maxItems);
}

function _encodeRelPathSegments(relPath) {
  return String(relPath || '')
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/');
}

export function parseArtifactLink(uri, termId) {
  if (typeof uri !== 'string' || !termId) return null;
  const trimmed = uri.trim();
  if (!trimmed) return null;

  let action = null;
  let encodedRel = '';
  if (trimmed.startsWith('quartz-preview:')) {
    action = 'preview';
    encodedRel = trimmed.slice('quartz-preview:'.length);
  } else if (trimmed.startsWith('quartz-download:')) {
    action = 'download';
    encodedRel = trimmed.slice('quartz-download:'.length);
  } else {
    return null;
  }

  let relPath = encodedRel;
  try {
    relPath = decodeURIComponent(encodedRel);
  } catch {
    relPath = encodedRel;
  }
  relPath = relPath.replace(/^\/+/, '');
  if (!relPath || relPath.includes('..') || relPath.includes('\0')) return null;

  const parts = relPath.split('/').filter(Boolean);
  if (parts.length === 0) return null;
  const name = parts.at(-1);
  const tid = encodeURIComponent(termId);
  const downloadUrl = `/api/terminals/${tid}/files/download?path=${encodeURIComponent(relPath)}`;
  const previewUrl = action === 'preview'
    ? `/api/terminals/${tid}/preview/${_encodeRelPathSegments(relPath)}`
    : null;
  return {
    action,
    name,
    rel_path: relPath,
    download_url: downloadUrl,
    preview_url: previewUrl,
  };
}
