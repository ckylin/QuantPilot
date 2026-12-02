/**
 * 数据状态页回归测试。零依赖：node --test tests/data-status.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '..');
const read = (name) => fs.readFileSync(path.join(ROOT, name), 'utf8');

test('API client exposes data status endpoints', () => {
  const api = read('js/api.js');
  assert.match(api, /dataStatus:\s*function/);
  assert.match(api, /dataUpdate:\s*function/);
  assert.match(api, /lastDataUpdate:\s*function/);
});

test('page shell has data status page and tab', () => {
  const html = read('index.html');
  assert.match(html, /id="page-data"/);
  assert.match(html, /data-page="data"/);
  assert.match(html, /id="btn-data-update"/);
  assert.match(html, /id="data-fresh-pill"/);
});

test('app renders data status and handles offline mode', () => {
  const app = read('js/app.js');
  assert.match(app, /function renderDataStatus/);
  assert.match(app, /QPApi\.dataStatus\(\)/);
  assert.match(app, /page === 'data'\) renderDataStatus/);
  assert.match(app, /离线模式无法更新数据/);
});
