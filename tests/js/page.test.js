// The page script (fireplace.js) in a stub DOM with a fetch the test answers. Run: node --test tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const core = require('../../fireplace/static/fireplace/fireplace-core.js');

const SRC = fs.readFileSync(path.join(__dirname, '../../fireplace/static/fireplace/fireplace.js'), 'utf8');

function element(extra) {
  const kids = {};
  return Object.assign({
    hidden: false, textContent: '', innerHTML: '', dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    querySelector: (sel) => (kids[sel] = kids[sel] || element()),
    querySelectorAll: () => [],
    addEventListener() {}, setAttribute() {}, removeAttribute() {},
  }, extra || {});
}

// Loads the page; every GET waits in `page.gets` until the test answers it.
function page() {
  const els = { fp: element({ dataset: { stateUrl: '/state', actUrl: '/act', looksUrl: '/looks', assets: '/a/', csrf: 'x' } }) };
  const listeners = {};
  const p = { gets: [], els };
  const document = {
    hidden: false,
    getElementById: (id) => (els[id] = els[id] || element()),
    addEventListener: (type, fn) => { listeners[type] = fn; },
  };
  const sandbox = {
    document, console, FireplaceCore: core,
    location: { search: '' },
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    fetch: () => new Promise((resolve) => p.gets.push(resolve)),
  };
  sandbox.window = sandbox;
  vm.runInContext(SRC, vm.createContext(sandbox));
  p.poll = () => listeners.visibilitychange(); // the page comes back into view: it polls
  p.answer = async (i, body) => {
    p.gets[i]({ ok: true, status: 200, json: async () => body });
    for (let n = 0; n < 5; n++) await new Promise((r) => setImmediate(r));
  };
  p.emptyText = () => els['fp-empty'].querySelector('p').textContent;
  return p;
}

test('an older GET answered late does not replace the page', async () => {
  const p = page(); // GET 0 goes out
  p.poll(); // GET 1 goes out
  assert.equal(p.gets.length, 2);
  await p.answer(1, { configured: true, fireplaces: [], error: null, looks: [] });
  assert.equal(p.emptyText(), 'No fireplaces on this Napoleon account.');
  await p.answer(0, { configured: false, fireplaces: [], error: 'old', looks: [] });
  assert.equal(p.emptyText(), 'No fireplaces on this Napoleon account.');
  assert.equal(p.els['fp-banner'].textContent, '');
});

test('GETs answered in order both show', async () => {
  const p = page();
  p.poll();
  await p.answer(0, { configured: false, fireplaces: [], error: null, looks: [] });
  assert.match(p.emptyText(), /isn't set up yet/);
  await p.answer(1, { configured: true, fireplaces: [], error: null, looks: [] });
  assert.equal(p.emptyText(), 'No fireplaces on this Napoleon account.');
});
