import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyModifiersToInput,
  buildRailItems,
  buildStreamUrl,
  createInputQueue,
  createResizeScheduler,
  decodeB64Bytes,
  describeConnectionState,
  filterTerminals,
  formatArtifactSize,
  formatSyncAge,
  isValidFontSize,
  mergeArtifact,
  parseArtifactLink,
  resolveListViewState,
  selectInboxTerminals,
  sessionCode,
  shortPath,
  terminalDisplayTitle,
  toCtrlChar,
  updateMruOrder,
} from '../../src/quartz/server/static/terminal_protocol.js';

test('sessionCode generates stable 2-letter codes', () => {
  assert.equal(sessionCode('/home/user/quartz-agent'), 'QA');
  assert.equal(sessionCode('/home/user/unharness_explore/'), 'UE');
  assert.equal(sessionCode('/home/user/quartz'), 'QU');
  assert.equal(sessionCode('~'), 'HM');
  assert.equal(sessionCode(''), 'HM');
});

test('shortPath abbreviates home directory prefix', () => {
  assert.equal(shortPath('/home/dw', '/home/dw'), '~');
  assert.equal(shortPath('/home/dw/repo', '/home/dw'), '~/repo');
  assert.equal(shortPath('/home/dw2/repo', '/home/dw'), '/home/dw2/repo');
  assert.equal(shortPath('', '/home/dw'), '');
});

test('decodeB64Bytes decodes UTF-8 payloads accurately', () => {
  const bytes = decodeB64Bytes(Buffer.from('hello quartz', 'utf8').toString('base64'));
  assert.equal(new TextDecoder().decode(bytes), 'hello quartz');
});

test('toCtrlChar and applyModifiersToInput map Ctrl/Alt sequences', () => {
  assert.equal(toCtrlChar('c'), '\x03');
  assert.equal(toCtrlChar('C'), '\x03');
  assert.equal(toCtrlChar(' '), '\x00');
  assert.equal(toCtrlChar('-'), '\x1f');
  assert.equal(toCtrlChar('?'), '\x7f');

  assert.equal(applyModifiersToInput('c', true, false), '\x03');
  assert.equal(applyModifiersToInput('x', false, true), '\x1bx');
  assert.equal(applyModifiersToInput('a', true, true), '\x1b\x01');
  assert.equal(applyModifiersToInput('abc', true, false), '\x01bc');
  assert.equal(applyModifiersToInput('abc', false, false), 'abc');
});

test('updateMruOrder deduplicates and caps history', () => {
  assert.deepEqual(updateMruOrder(['a', 'b', 'c'], 'b'), ['b', 'a', 'c']);
  assert.deepEqual(updateMruOrder(['a', 'b'], 'c', 2), ['c', 'a']);
  assert.deepEqual(updateMruOrder(['a'], ''), ['a']);
});

test('buildRailItems prioritizes Active > Pinned > MRU and caps at 5 slots', () => {
  const terminals = [
    { term_id: 't1', cwd: '/home/u/one', alive: true },
    { term_id: 't2', cwd: '/home/u/two', alive: true, title: 'Fix Auth' },
    { term_id: 't3', cwd: '/home/u/three', alive: true },
    { term_id: 't4', cwd: '/home/u/four', alive: true },
    { term_id: 't5', cwd: '/home/u/five', alive: true },
    { term_id: 't6', cwd: '/home/u/six', alive: true },
    { term_id: 'dead', cwd: '/home/u/dead', alive: false },
  ];
  const { items, totalCount } = buildRailItems(terminals, {
    activeTermId: 't4',
    pinnedIds: new Set(['t2']),
    mruOrder: ['t6', 't5'],
    homeDir: '/home/u',
  });
  assert.equal(totalCount, 6);
  assert.equal(items.length, 5);
  assert.deepEqual(items.map((i) => i.termId), ['t4', 't2', 't6', 't5', 't1']);
  assert.equal(items[0].active, true);
  assert.equal(items[1].pinned, true);
  assert.equal(items[1].label, 'Fix Auth');
  assert.equal(items[1].code, 'FA');
});

test('filterTerminals matches cwd, shortPath, and title', () => {
  const terms = [
    { term_id: 't1', cwd: '/home/u/alpha', alive: true, title: 'Refactor DB' },
    { term_id: 't2', cwd: '/home/u/beta', alive: true },
    { term_id: 't3', cwd: '/home/u/dead', alive: false },
  ];
  assert.equal(filterTerminals(terms, '', '/home/u').length, 2);
  assert.deepEqual(filterTerminals(terms, 'refactor', '/home/u').map((t) => t.term_id), ['t1']);
  assert.deepEqual(filterTerminals(terms, '~/beta', '/home/u').map((t) => t.term_id), ['t2']);
});

test('buildStreamUrl encodes termId and optional after_seq cursor', () => {
  assert.equal(buildStreamUrl('term-1'), '/api/terminals/term-1/stream');
  assert.equal(buildStreamUrl('term-1', 0), '/api/terminals/term-1/stream?after_seq=0');
  assert.equal(buildStreamUrl('term/1', 42), '/api/terminals/term%2F1/stream?after_seq=42');
});

test('isValidFontSize and terminalDisplayTitle handle edge cases', () => {
  assert.equal(isValidFontSize(14), true);
  assert.equal(isValidFontSize('9'), true);
  assert.equal(isValidFontSize(24), true);
  assert.equal(isValidFontSize(8), false);
  assert.equal(isValidFontSize(25), false);
  assert.equal(isValidFontSize('abc'), false);

  assert.equal(terminalDisplayTitle({ cwd: '/home/u/repo', title: 'Custom' }), 'Custom');
  assert.equal(terminalDisplayTitle({ cwd: '/home/u/repo' }), 'repo');
});

test('selectInboxTerminals returns only alive in_inbox sessions sorted newest first', () => {
  const terms = [
    { term_id: 't1', cwd: '/a', alive: true, status: 'done', in_inbox: true, status_updated_at: 100 },
    { term_id: 't2', cwd: '/b', alive: true, status: 'working', in_inbox: false, status_updated_at: 300 },
    { term_id: 't3', cwd: '/c', alive: true, status: 'error', in_inbox: true, status_updated_at: 250 },
    { term_id: 't4', cwd: '/d', alive: false, status: 'done', in_inbox: true, status_updated_at: 400 },
  ];
  assert.deepEqual(selectInboxTerminals(terms).map((t) => t.term_id), ['t3', 't1']);
});

test('createResizeScheduler debounces rapid resizes and sends final size promptly', async () => {
  const sent = [];
  let pendingFn = null;
  let clearedCount = 0;

  const scheduler = createResizeScheduler({
    delayMs: 160,
    sendResize: async (termId, cols, rows) => {
      sent.push({ termId, cols, rows });
    },
    setTimer: (fn) => {
      pendingFn = fn;
      return { id: Math.random() };
    },
    clearTimer: () => {
      clearedCount += 1;
      pendingFn = null;
    },
  });

  // Burst of rapid mobile keyboard / window resizes
  scheduler.schedule('term-1', 80, 24);
  scheduler.schedule('term-1', 76, 20);
  scheduler.schedule('term-1', 72, 16);
  scheduler.schedule('term-1', 70, 14);

  assert.equal(sent.length, 0);
  assert.equal(clearedCount, 3);
  assert.equal(typeof pendingFn, 'function');

  // Debounce fires once with the final dimensions
  const fire = pendingFn;
  pendingFn = null;
  fire();
  await Promise.resolve();
  assert.deepEqual(sent, [{ termId: 'term-1', cols: 70, rows: 14 }]);

  // Duplicate dimensions are deduplicated
  scheduler.schedule('term-1', 70, 14);
  assert.equal(pendingFn, null);
  assert.equal(sent.length, 1);
});

test('createResizeScheduler flushes latest size after an in-flight resize completes', async () => {
  const sent = [];
  let resolveFirst;
  const firstDone = new Promise((r) => { resolveFirst = r; });

  const scheduler = createResizeScheduler({
    delayMs: 10,
    sendResize: async (termId, cols, rows) => {
      sent.push({ termId, cols, rows });
      if (sent.length === 1) await firstDone;
    },
    setTimer: (fn) => {
      queueMicrotask(fn);
      return 1;
    },
    clearTimer: () => {},
  });

  // Immediate resize starts first POST
  scheduler.schedule('term-1', 80, 24, { immediate: true });
  assert.deepEqual(sent, [{ termId: 'term-1', cols: 80, rows: 24 }]);

  // Another resize arrives while first POST is still in flight
  scheduler.schedule('term-1', 64, 18, { immediate: true });
  assert.equal(sent.length, 1);

  resolveFirst();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(sent, [
    { termId: 'term-1', cols: 80, rows: 24 },
    { termId: 'term-1', cols: 64, rows: 18 },
  ]);
});

test('formatSyncAge formats sub-minute, minute, hour, and day staleness ages', () => {
  assert.equal(formatSyncAge(0), 'just now');
  assert.equal(formatSyncAge(-500), 'just now');
  assert.equal(formatSyncAge(4999), 'just now');
  assert.equal(formatSyncAge(12_000), '12s ago');
  assert.equal(formatSyncAge(245_000), '4m ago');
  assert.equal(formatSyncAge(7_200_000), '2h ago');
  assert.equal(formatSyncAge(172_800_000), '2d ago');
  assert.equal(formatSyncAge(null), '');
  assert.equal(formatSyncAge(undefined), '');
  assert.equal(formatSyncAge(Number.NaN), '');
});

test('describeConnectionState returns state, label, stale, and canRetry for all 4 SSE states', () => {
  const now = 1_000_000;

  assert.deepEqual(describeConnectionState('connecting', null, now), {
    state: 'connecting',
    label: '',
    stale: false,
    canRetry: false,
  });

  assert.deepEqual(describeConnectionState('live', now - 2_000, now), {
    state: 'live',
    label: '',
    stale: false,
    canRetry: false,
  });

  // Idle live SSE connection must not report stale even after long silence
  assert.deepEqual(describeConnectionState('live', now - 120_000, now), {
    state: 'live',
    label: '',
    stale: false,
    canRetry: false,
  });

  assert.deepEqual(describeConnectionState('reconnecting', now - 12_000, now), {
    state: 'reconnecting',
    label: 'reconnecting',
    stale: true,
    canRetry: true,
  });

  assert.deepEqual(describeConnectionState('disconnected', now - 240_000, now), {
    state: 'disconnected',
    label: 'offline · 4m ago',
    stale: true,
    canRetry: true,
  });

  assert.deepEqual(describeConnectionState('disconnected', null, now), {
    state: 'disconnected',
    label: 'offline',
    stale: true,
    canRetry: true,
  });
});

test('resolveListViewState selects loading > error > empty > ready', () => {
  assert.equal(resolveListViewState({ loading: true, error: new Error('x'), count: 5 }), 'loading');
  assert.equal(resolveListViewState({ loading: false, error: 'network error', count: 5 }), 'error');
  assert.equal(resolveListViewState({ loading: false, error: null, count: 0 }), 'empty');
  assert.equal(resolveListViewState({ loading: false, error: null, count: 3 }), 'ready');
});

test('createInputQueue strictly serializes in-flight sends in FIFO order', async () => {
  const started = [];
  const resolvers = [];
  let inFlight = 0;
  let maxInFlight = 0;

  const queue = createInputQueue({
    sendChunk: (termId, data) => new Promise((resolve) => {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      started.push({ termId, data });
      resolvers.push(() => {
        inFlight -= 1;
        resolve();
      });
    }),
  });

  queue.enqueue('t1', 'a');
  queue.enqueue('t2', 'b');
  queue.enqueue('t1', 'c');

  assert.deepEqual(started, [{ termId: 't1', data: 'a' }]);
  assert.equal(queue.pendingCount(), 2);

  resolvers.shift()();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(started, [
    { termId: 't1', data: 'a' },
    { termId: 't2', data: 'b' },
  ]);
  assert.equal(queue.pendingCount(), 1);

  resolvers.shift()();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(started, [
    { termId: 't1', data: 'a' },
    { termId: 't2', data: 'b' },
    { termId: 't1', data: 'c' },
  ]);
  assert.equal(queue.pendingCount(), 0);

  resolvers.shift()();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(maxInFlight, 1);
});

test('createInputQueue coalesces queued chunks for same termId without mutating in-flight item', async () => {
  const sent = [];
  let resolveFirst;
  const firstDone = new Promise((r) => { resolveFirst = r; });

  const queue = createInputQueue({
    sendChunk: async (termId, data) => {
      sent.push({ termId, data });
      if (sent.length === 1) await firstDone;
    },
  });

  queue.enqueue('t1', 'ls');
  queue.enqueue('t1', ' -');
  queue.enqueue('t1', 'la');
  queue.enqueue('t1', '\r');

  assert.deepEqual(sent, [{ termId: 't1', data: 'ls' }]);
  assert.equal(queue.pendingCount(), 1);

  resolveFirst();
  await new Promise((r) => setTimeout(r, 0));

  assert.deepEqual(sent, [
    { termId: 't1', data: 'ls' },
    { termId: 't1', data: ' -la\r' },
  ]);
  assert.equal(queue.pendingCount(), 0);
});

test('createInputQueue does not coalesce across different termIds and preserves order', async () => {
  const sent = [];
  let resolveFirst;
  const firstDone = new Promise((r) => { resolveFirst = r; });

  const queue = createInputQueue({
    sendChunk: async (termId, data) => {
      sent.push({ termId, data });
      if (sent.length === 1) await firstDone;
    },
  });

  queue.enqueue('t1', 'first');
  queue.enqueue('t1', '-a');
  queue.enqueue('t2', 'second');
  queue.enqueue('t2', '-b');
  queue.enqueue('t1', 'third');

  assert.deepEqual(sent, [{ termId: 't1', data: 'first' }]);
  assert.equal(queue.pendingCount(), 3);

  resolveFirst();
  await new Promise((r) => setTimeout(r, 0));

  assert.deepEqual(sent, [
    { termId: 't1', data: 'first' },
    { termId: 't1', data: '-a' },
    { termId: 't2', data: 'second-b' },
    { termId: 't1', data: 'third' },
  ]);
});

test('createInputQueue recovers from rejected and synchronous throws and continues draining', async () => {
  const sent = [];
  const errors = [];

  const queue = createInputQueue({
    sendChunk: (termId, data) => {
      sent.push({ termId, data });
      if (data === 'sync-boom') throw new Error('sync fail');
      if (data === 'async-boom') return Promise.reject(new Error('async fail'));
      return Promise.resolve();
    },
    onError: (err, item) => errors.push({ message: err.message, item }),
  });

  queue.enqueue('t1', 'sync-boom');
  queue.enqueue('t2', 'async-boom');
  queue.enqueue('t1', 'ok');

  await new Promise((r) => setTimeout(r, 0));

  assert.deepEqual(sent, [
    { termId: 't1', data: 'sync-boom' },
    { termId: 't2', data: 'async-boom' },
    { termId: 't1', data: 'ok' },
  ]);
  assert.deepEqual(errors, [
    { message: 'sync fail', item: { termId: 't1', data: 'sync-boom' } },
    { message: 'async fail', item: { termId: 't2', data: 'async-boom' } },
  ]);
  assert.equal(queue.pendingCount(), 0);
});

test('createInputQueue ignores empty termId or empty data', async () => {
  const sent = [];
  const queue = createInputQueue({
    sendChunk: async (termId, data) => { sent.push({ termId, data }); },
  });

  queue.enqueue('', 'hello');
  queue.enqueue(null, 'hello');
  queue.enqueue('t1', '');
  queue.enqueue('t1', null);

  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(sent, []);
  assert.equal(queue.pendingCount(), 0);
});

test('formatArtifactSize formats bytes, KB, and MB concisely', () => {
  assert.equal(formatArtifactSize(0), '0 B');
  assert.equal(formatArtifactSize(500), '500 B');
  assert.equal(formatArtifactSize(1536), '1.5 KB');
  assert.equal(formatArtifactSize(42 * 1024), '42 KB');
  assert.equal(formatArtifactSize(2 * 1024 * 1024), '2.0 MB');
});

test('mergeArtifact deduplicates by rel_path, keeps newest first, and caps length', () => {
  const a1 = { rel_path: 'a.html', name: 'a.html', created_at: 1 };
  const b1 = { rel_path: 'b.svg', name: 'b.svg', created_at: 2 };
  const a2 = { rel_path: 'a.html', name: 'a.html', created_at: 3 };
  let list = mergeArtifact([], a1, 2);
  list = mergeArtifact(list, b1, 2);
  assert.deepEqual(list.map((x) => x.rel_path), ['b.svg', 'a.html']);
  list = mergeArtifact(list, a2, 2);
  assert.deepEqual(list, [a2, b1]);
  const c1 = { rel_path: 'c.png', name: 'c.png', created_at: 4 };
  list = mergeArtifact(list, c1, 2);
  assert.deepEqual(list.map((x) => x.rel_path), ['c.png', 'a.html']);
});

test('parseArtifactLink handles preview, download, spaces, and rejects traversal/other schemes', () => {
  const prev = parseArtifactLink('quartz-preview:reports/my%20chart.html', 'term-1');
  assert.deepEqual(prev, {
    action: 'preview',
    name: 'my chart.html',
    rel_path: 'reports/my chart.html',
    download_url: '/api/terminals/term-1/files/download?path=reports%2Fmy%20chart.html',
    preview_url: '/api/terminals/term-1/preview/reports/my%20chart.html',
  });

  const dl = parseArtifactLink('quartz-download:data.csv', 'term-1');
  assert.equal(dl.action, 'download');
  assert.equal(dl.preview_url, null);
  assert.equal(dl.download_url, '/api/terminals/term-1/files/download?path=data.csv');

  assert.equal(parseArtifactLink('quartz-preview:../secret.html', 'term-1'), null);
  assert.equal(parseArtifactLink('quartz-preview:a/../secret.html', 'term-1'), null);
  assert.equal(parseArtifactLink('quartz-preview:reports/report..v2.html', 'term-1').name, 'report..v2.html');
  assert.equal(parseArtifactLink('https://example.com', 'term-1'), null);
  assert.equal(parseArtifactLink('quartz-preview:a.html', ''), null);
});
