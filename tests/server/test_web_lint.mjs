import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT_DIR = path.resolve(__dirname, '../..');
const STATIC_DIR = path.join(ROOT_DIR, 'src/quartz/server/static');
const SERVER_TESTS_DIR = path.join(ROOT_DIR, 'tests/server');

function listJsFiles(dir) {
  return fs
    .readdirSync(dir, { withFileTypes: true })
    .filter((entry) => entry.isFile() && (entry.name.endsWith('.js') || entry.name.endsWith('.mjs')))
    .map((entry) => path.join(dir, entry.name))
    .sort();
}

function validateCssSyntax(cssSource, filePath) {
  const stack = [];
  const openers = { '{': '}', '(': ')', '[': ']' };
  const closers = new Set(['}', ')', ']']);

  let line = 1;
  let i = 0;
  while (i < cssSource.length) {
    const ch = cssSource[i];
    const next = cssSource[i + 1];

    if (ch === '\n') {
      line += 1;
      i += 1;
      continue;
    }

    // Block comment /* ... */
    if (ch === '/' && next === '*') {
      const startLine = line;
      i += 2;
      let closed = false;
      while (i < cssSource.length) {
        if (cssSource[i] === '\n') line += 1;
        if (cssSource[i] === '*' && cssSource[i + 1] === '/') {
          i += 2;
          closed = true;
          break;
        }
        i += 1;
      }
      assert.ok(closed, `${filePath}:${startLine}: unclosed CSS comment`);
      continue;
    }

    // Quoted string '...' or "..."
    if (ch === '"' || ch === "'") {
      const quote = ch;
      const startLine = line;
      i += 1;
      let closed = false;
      while (i < cssSource.length) {
        const cur = cssSource[i];
        if (cur === '\\') {
          i += 2;
          continue;
        }
        if (cur === '\n') {
          assert.fail(`${filePath}:${startLine}: unescaped newline inside CSS string`);
        }
        if (cur === quote) {
          i += 1;
          closed = true;
          break;
        }
        i += 1;
      }
      assert.ok(closed, `${filePath}:${startLine}: unclosed CSS string`);
      continue;
    }

    if (Object.prototype.hasOwnProperty.call(openers, ch)) {
      stack.push({ expected: openers[ch], line });
    } else if (closers.has(ch)) {
      const top = stack.pop();
      assert.ok(top, `${filePath}:${line}: unexpected closing '${ch}'`);
      assert.equal(
        ch,
        top.expected,
        `${filePath}:${line}: mismatched '${ch}' (expected '${top.expected}' opened at line ${top.line})`,
      );
    }
    i += 1;
  }

  assert.equal(
    stack.length,
    0,
    stack.length > 0
      ? `${filePath}:${stack.at(-1).line}: unclosed '${stack.at(-1).expected === '}' ? '{' : stack.at(-1).expected === ')' ? '(' : '['}'`
      : '',
  );
}

test('all server static and test JS/MJS files pass node --check', () => {
  const files = [...listJsFiles(STATIC_DIR), ...listJsFiles(SERVER_TESTS_DIR)];
  assert.ok(files.length >= 4, `Expected at least 4 JS/MJS files, found ${files.length}`);
  for (const file of files) {
    execFileSync(process.execPath, ['--check', file], { stdio: 'pipe' });
  }
});

test('app.css has balanced braces, parentheses, brackets, comments, and strings', () => {
  const cssPath = path.join(STATIC_DIR, 'app.css');
  const css = fs.readFileSync(cssPath, 'utf8');
  assert.ok(css.trim().length > 0, 'app.css should not be empty');
  validateCssSyntax(css, cssPath);
});

test('manifest.webmanifest is valid JSON', () => {
  const manifestPath = path.join(STATIC_DIR, 'manifest.webmanifest');
  const parsed = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  assert.equal(typeof parsed.name, 'string');
});
