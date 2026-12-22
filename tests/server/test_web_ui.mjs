import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const STATIC_DIR = path.resolve(__dirname, '../../src/quartz/server/static');

const html = fs.readFileSync(path.join(STATIC_DIR, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(STATIC_DIR, 'app.css'), 'utf8');
const terminalJs = fs.readFileSync(path.join(STATIC_DIR, 'terminal.js'), 'utf8');

function extractHtmlIds(source) {
  const ids = new Set();
  for (const match of source.matchAll(/\bid="([^"]+)"/g)) {
    ids.add(match[1]);
  }
  return ids;
}

test('index.html defines all DOM element IDs referenced by terminal.js els map', () => {
  const htmlIds = extractHtmlIds(html);
  const elsBlock = terminalJs.match(/const els = \{([\s\S]*?)\n\};/);
  assert.ok(elsBlock, 'Expected `const els = { ... };` block in terminal.js');

  const referencedIds = [...elsBlock[1].matchAll(/document\.getElementById\('([^']+)'\)/g)].map((m) => m[1]);
  assert.ok(referencedIds.length >= 20, `Expected at least 20 DOM IDs, found ${referencedIds.length}`);

  const missing = referencedIds.filter((id) => !htmlIds.has(id));
  assert.deepEqual(missing, [], `Missing DOM IDs in index.html: ${missing.join(', ')}`);
});

test('index.html includes responsive mobile viewport, dialogs, and accessibility landmarks', () => {
  assert.match(html, /<meta\s+name="viewport"\s+content="[^"]*width=device-width[^"]*viewport-fit=cover[^"]*">/);
  assert.match(html, /<meta\s+name="color-scheme"\s+content="light dark">/);
  assert.match(html, /<link\s+rel="manifest"\s+href="\/static\/manifest\.webmanifest">/);

  // Core layout landmarks
  assert.match(html, /<aside\s+id="rail"[^>]*aria-label=/);
  assert.match(html, /<main\s+id="terminal-mount"\s+class="TerminalMount">/);

  // Drawer + modal dialogs
  assert.match(html, /<dialog\s+class="Drawer"\s+id="drawer"[^>]*aria-label=/);
  assert.match(html, /<div\s+class="Drawer-scroller">/);
  assert.match(html, /<nav\s+class="Drawer-sheet">/);
  assert.match(html, /<dialog\s+id="files-dialog"[^>]*closedby="any"[^>]*aria-labelledby=/);
  assert.match(html, /<dialog\s+id="preview-dialog"[^>]*closedby="any"[^>]*aria-labelledby=/);
  assert.match(html, /<dialog\s+id="auth-dialog"[^>]*closedby="none"[^>]*aria-labelledby=/);

  // Accessible status toast
  assert.match(html, /<div\s+id="toast"[^>]*role="status"[^>]*aria-live="polite"[^>]*hidden>/);
});

test('app.css defines mobile viewport, safe-area, collapsible rail, drawer, and dark/light theming', () => {
  assert.match(css, /\.TermShell\s*\{[\s\S]*?height:\s*100dvh;/);
  assert.match(css, /\.Rail\.is-collapsed\s*\{[\s\S]*?width:\s*0;/);
  assert.match(css, /\.Drawer\s*\{[\s\S]*?--drawer-width:\s*min\([^;]+dvw[^;]*\);/);
  assert.match(css, /env\(safe-area-inset-top\)/);
  assert.match(css, /env\(safe-area-inset-bottom\)/);
  assert.match(css, /@media\s*\(prefers-color-scheme:\s*dark\)/);
  assert.match(css, /@supports\s*\(color:\s*light-dark\(white,\s*black\)\)/);
  assert.match(css, /dialog\.ModalDialog\[open\]\s*\{[\s\S]*?display:\s*flex;/);
});

test('terminal.js wires responsive resize listeners through debounced scheduler', () => {
  assert.match(terminalJs, /createResizeScheduler\(/);
  assert.match(terminalJs, /window\.addEventListener\('resize',\s*scheduleResize\)/);
  assert.match(terminalJs, /window\.visualViewport\.addEventListener\('resize',\s*scheduleResize\)/);
  assert.match(terminalJs, /new ResizeObserver\(\(\)\s*=>\s*scheduleResize\(\)\)/);
});

test('terminal.js serializes input through createInputQueue and forwards optional termId', () => {
  assert.match(terminalJs, /import\s*\{[\s\S]*\bcreateInputQueue\b[\s\S]*\}\s*from\s*'\.\/terminal_protocol\.js'/);
  assert.match(terminalJs, /createInputQueue\(/);
  assert.match(terminalJs, /function sendInput\(data,\s*termId\s*=\s*state\.termId\)/);
  assert.match(terminalJs, /inputQueue\.enqueue\(targetId,\s*data\)/);
  assert.match(terminalJs, /sendInput\(data,\s*applyMods\s*=\s*false,\s*termId\s*=\s*null\)/);
});

test('index.html, app.css, and terminal.js wire SSE connection indicator and 4-state UI with retry hooks', () => {
  // SSE connection indicator markup & retry trigger
  assert.match(html, /<div\s+id="conn-status"[^>]*class="ConnStatus[^"]*"[^>]*data-conn-state="connecting"/);
  assert.match(html, /<span\s+id="conn-status-label"[^>]*>Connecting<\/span>/);
  assert.match(html, /<button\s+id="btn-conn-retry"[^>]*class="ConnStatus-retry[^"]*"[^>]*hidden>/);

  // Explicit 4-state view hooks on drawer & file browser lists
  assert.match(html, /<ul\s+id="active-terminals"[^>]*data-view-state="loading"/);
  assert.match(html, /<ul\s+id="recent-workspaces"[^>]*data-view-state="loading"/);
  assert.match(html, /<ul\s+id="browse-dirs"[^>]*data-view-state="loading"/);
  assert.match(html, /<ul\s+id="files-list"[^>]*data-view-state="loading"/);

  // CSS hooks for connection states and 4-state list rows + retry button
  assert.match(css, /\.ConnStatus\[data-conn-state="live"\]/);
  assert.match(css, /\.ConnStatus\[data-conn-state="reconnecting"\]/);
  assert.match(css, /\.ConnStatus\[data-conn-state="disconnected"\]/);
  assert.match(css, /\.ConnStatus-retry\s*\{/);
  assert.match(css, /\.StateRow\.is-loading\s*\{/);
  assert.match(css, /\.StateRow\.is-empty\s*\{/);
  assert.match(css, /\.StateRow\.is-error\s*\{/);
  assert.match(css, /\.RetryBtn\s*\{/);

  // terminal.js wires describeConnectionState, resolveListViewState, retry, and offline/online events
  assert.match(terminalJs, /describeConnectionState\(/);
  assert.match(terminalJs, /resolveListViewState\(/);
  assert.match(terminalJs, /els\.btnConnRetry\?\.addEventListener\('click',\s*reconnectActiveTerminal\)/);
  assert.match(terminalJs, /window\.addEventListener\('offline'/);
  assert.match(terminalJs, /window\.addEventListener\('online'/);
  assert.match(terminalJs, /className\s*=\s*'ChipBtn RetryBtn Mono'/);
});

test('index.html, app.css, and terminal.js wire tabbed flat files/artifacts dialog and OSC 8 link handler', () => {
  assert.doesNotMatch(html, /id="artifact-pill"/);
  assert.doesNotMatch(html, /id="artifact-menu"/);
  assert.match(html, /<button\s+id="files-tab-artifacts"[^>]*role="tab"/);
  assert.match(html, /<button\s+id="files-tab-files"[^>]*role="tab"/);
  assert.match(html, /<div\s+id="files-panel-artifacts"[^>]*role="tabpanel"/);
  assert.match(html, /<div\s+id="files-panel-files"[^>]*role="tabpanel"/);
  assert.match(css, /\.FilesTabs\s*\{/);
  assert.match(css, /\.FlatList\s*\{/);
  assert.match(css, /\.FlatRow-main\s*\{/);
  assert.match(css, /\.ConnStatus-bar\s*\{/);
  assert.match(terminalJs, /linkHandler:\s*\{/);
  assert.match(terminalJs, /parseArtifactLink\(/);
  assert.match(terminalJs, /es\.addEventListener\('artifact'/);
  assert.match(terminalJs, /\/artifacts/);
  assert.match(terminalJs, /setFilesTab\(/);
  assert.match(terminalJs, /mintScopedPreviewUrl\(/);
  assert.match(terminalJs, /openExternal/);
  assert.match(css, /@media\s*\(max-width:\s*720px\)\s*\{[\s\S]*?dialog\.PreviewDialog\s*\{[\s\S]*?height:\s*100dvh;/);
  assert.match(css, /\.PreviewFrame\s*\{[\s\S]*?background:\s*var\(--bg\);/);
});
