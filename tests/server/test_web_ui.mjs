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
