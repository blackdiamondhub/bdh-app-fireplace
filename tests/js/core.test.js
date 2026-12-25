// Card logic (fireplace-core.js) and the renderer mapping. Run: node --test tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../../fireplace/static/fireplace/fireplace-core.js');
const { targetsFromModel } = require('../../fireplace/static/fireplace/flames.js');

// The server sends the heater mode (`heat`) and the fields it derives. A test may give either.
function model(over) {
  over = Object.assign({}, over || {});
  let heat = over.heat;
  if (heat === undefined) {
    if (over.boost) heat = 'boost';
    else if (over.eco) heat = 'low';
    else if ('heater' in over) heat = { 0: 'off', 1: 'low', 2: 'high' }[over.heater];
    else if ('eco' in over || 'boost' in over) heat = 'off';
    else heat = 'low';
  }
  delete over.heater; delete over.eco; delete over.boost;
  return Object.assign({
    available: true, power: true, setpoint: 21, minT: 18, maxT: 23, stepT: 1,
    flame_speed: 3, orange: 2, yellow: 2, ember_on: true, ember_bri: 4, ember_max: 4, ember_rgb: [255, 90, 30],
    top_on: false, top_rgb: [0, 0, 0], favourite: null, ember_cycle: false, top_cycle: false,
  }, { heat }, core.heatFields(heat), over);
}

// A CardState with a fake clock/timers and a recording send().
function harness(serverModel, opts) {
  const h = { now: 1000, timers: [], sent: [], errors: [], changes: 0, fail: null, open: [] };
  h.card = new core.CardState((action, value) => {
    h.sent.push([action, value]);
    if (opts && opts.defer) return new Promise((resolve, reject) => h.open.push({ action, value, resolve, reject }));
    if (h.fail) return Promise.reject(new Error(h.fail));
    return Promise.resolve(opts && opts.reply ? { model: opts.reply(action, value) } : null);
  }, {
    now: () => h.now,
    setTimeout: (fn, ms) => { const t = { fn, at: h.now + ms }; h.timers.push(t); return t; },
    clearTimeout: (t) => { h.timers = h.timers.filter((x) => x !== t); },
    onChange: () => h.changes++,
    onError: (m) => h.errors.push(m),
  });
  h.card.setServer(model(serverModel));
  h.advance = (ms) => {
    h.now += ms;
    const due = h.timers.filter((t) => t.at <= h.now);
    h.timers = h.timers.filter((t) => t.at > h.now);
    due.forEach((t) => t.fn());
  };
  h.flush = () => new Promise((r) => setImmediate(r));
  return h;
}

test('hex <-> rgb', () => {
  assert.deepEqual(core.hexToRgb('#3a7bff'), [0x3a, 0x7b, 0xff]);
  assert.deepEqual(core.hexToRgb('FFFFFF'), [255, 255, 255]);
  assert.deepEqual(core.hexToRgb('nope'), [255, 90, 30]);
  assert.equal(core.rgbToHex([255, 90, 30]), '#ff5a1e');
  assert.equal(core.rgbToHex([300, -4, 7.6]), '#ff0008');
  for (const hex of core.SWATCHES) assert.equal(core.rgbToHex(core.hexToRgb(hex)), hex);
});

test('the renderer gets ember brightness on its 0..5 scale', () => {
  assert.equal(core.rendererModel(model({ ember_bri: 4 })).ember_bri, 5);
  assert.equal(core.rendererModel(model({ ember_bri: 2 })).ember_bri, 2.5);
  assert.equal(core.rendererModel(model({ ember_bri: 0 })).ember_bri, 0);
  // Full ember brightness on the device is full brightness in the renderer.
  const full = targetsFromModel(core.rendererModel(model({ ember_bri: 4 })));
  const five = targetsFromModel(model({ ember_bri: 5 }));
  assert.equal(full.emberBri, 1);
  assert.equal(full.emberBri, five.emberBri);
  assert.equal(targetsFromModel(core.rendererModel(model({ ember_bri: 2 }))).emberBri, 0.5);
  const off = targetsFromModel(core.rendererModel(model({ power: false, ember_on: false, ember_bri: 0 })));
  assert.equal(off.on, 0);
});

test('status line', () => {
  assert.equal(core.statusText(model({ available: false })), 'Unavailable');
  assert.equal(core.statusText(model({ power: false })), 'Off');
  assert.equal(core.statusText(model()), '<b>On</b> · Flame 3/5 · Heat <b>Low</b> · 21°C');
  assert.equal(core.statusText(model({ heater: 2, setpoint: null })), '<b>On</b> · Flame 3/5 · Heat <b>High</b> · –°C');
  assert.equal(core.statusText(model({ heater: 0 })), '<b>On</b> · Flame 3/5 · Heater off');
  assert.equal(core.statusText(model({ heater: 0, heat: 'fan' })), '<b>On</b> · Flame 3/5 · <b>Fan only</b>');
  assert.equal(core.statusText(model({ heater: 0, heat: 'boost' })), '<b>On</b> · Flame 3/5 · Heat <b>Boost</b> · 21°C');
});

test('model: off fireplace shows the heater off', () => {
  const h = harness({ power: false, heater: 2 });
  assert.equal(h.card.model().heater, 0);
});

test('power toggles optimistically and closes the open panel', async () => {
  const h = harness();
  h.card.panel = 'flame';
  h.card.act('power');
  assert.equal(h.card.model().power, false);
  assert.equal(h.card.panel, null);
  assert.deepEqual(h.sent, [['power', false]]);
  await h.flush(); // acknowledged
  // A stale poll still saying "on" doesn't flip it back...
  h.card.setServer(model({ power: true }));
  assert.equal(h.card.model().power, false);
  // ...until the pending window runs out.
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().power, true);
});

test('pending clears as soon as the server agrees', async () => {
  const h = harness();
  h.card.act('eco', true);
  await h.flush(); // acknowledged
  h.card.setServer(model({ eco: true }));
  assert.equal(h.card.model().eco, true);
  // Changed elsewhere afterwards: the new server value shows right away.
  h.card.setServer(model({ eco: false }));
  assert.equal(h.card.model().eco, false);
});

test('temp sends an absolute, clamped setpoint after a debounce', () => {
  const h = harness({ setpoint: 21 });
  h.card.act('temp', 1);
  h.card.act('temp', 1);
  h.card.act('temp', 1); // 24 is past maxT
  assert.equal(h.card.model().setpoint, 23);
  assert.deepEqual(h.sent, []);
  h.advance(700);
  assert.deepEqual(h.sent, [['temp', 23]]);
  h.card.act('temp', -1);
  h.advance(700);
  assert.deepEqual(h.sent.at(-1), ['temp', 22]);
  const low = harness({ setpoint: null });
  low.card.act('temp', -1);
  low.advance(700);
  assert.deepEqual(low.sent, [['temp', 18]]);
});

test('sliders are debounced and only the last value is sent', () => {
  const h = harness();
  [1, 2, 4, 5].forEach((v) => h.card.act('flame_speed', v));
  h.card.act('orange', 0);
  assert.equal(h.card.model().flame_speed, 5);
  h.advance(399);
  assert.deepEqual(h.sent, []);
  h.advance(1);
  assert.deepEqual(h.sent, [['flame_speed', 5], ['orange', 0]]);
});

test('ember brightness lights the ember bed and powers on', () => {
  const h = harness({ power: false, ember_on: false, ember_bri: 0 });
  h.card.act('ember_bri', 3);
  const m = h.card.model();
  assert.deepEqual([m.power, m.ember_on, m.ember_bri], [true, true, 3]);
  h.advance(400);
  assert.deepEqual(h.sent, [['ember_bri', 3]]);
});

test('top colour turns the top light on', () => {
  const h = harness();
  h.card.act('top_rgb', [0, 200, 255]);
  assert.equal(h.card.model().top_on, true);
  assert.deepEqual(h.card.model().top_rgb, [0, 200, 255]);
  h.advance(400);
  assert.deepEqual(h.sent, [['top_rgb', [0, 200, 255]]]);
});

test('a preset on an off fireplace shows it on right away', () => {
  const h = harness({ power: false });
  h.card.act('favourite', 'partytime');
  assert.deepEqual([h.card.model().power, h.card.model().favourite], [true, 'partytime']);
  assert.deepEqual(h.sent, [['favourite', 'partytime']]);
});

test('heater on powers on; immediate actions are sent at once', () => {
  const h = harness({ power: false, heater: 0 });
  h.card.act('heater', 2);
  assert.deepEqual([h.card.model().power, h.card.model().heater], [true, 2]);
  h.card.act('top_on', true);
  h.card.act('boost', true);
  assert.deepEqual(h.sent, [['heater', 2], ['top_on', true], ['boost', true]]);
});

test('a failed action rolls back and reports the error', async () => {
  const h = harness({ heater: 0 }); // heater off, so Eco is a change
  h.fail = 'Turn the fireplace on first';
  h.card.act('eco', true);
  assert.equal(h.card.model().eco, true);
  await h.flush();
  assert.equal(h.card.model().eco, false);
  assert.deepEqual(h.errors, ['Turn the fireplace on first']);
});

test("the server's reply replaces the model", async () => {
  const h = harness({}, { reply: () => model({ flame_speed: 1, orange: 4 }) });
  h.card.act('eco', true);
  await h.flush();
  assert.equal(h.card.server.orange, 4);
});

test('unknown actions do nothing', () => {
  const h = harness();
  h.card.act('explode', 1);
  assert.deepEqual(h.sent, []);
  assert.equal(h.changes, 0);
});

const COZY = { id: 'a1b2', name: 'Cozy', look: {
  flame_speed: 5, orange: 4, yellow: 1, ember_cycle: false, ember_rgb: [0, 200, 255], ember_bri: 2,
  top_cycle: false, top_rgb: [255, 0, 128] } };

test('a saved preset shows at once, powers on and sends only its id', () => {
  const h = harness({ power: false, heater: 2, ember_on: false, ember_bri: 0 });
  h.card.act('look', COZY);
  const m = h.card.model();
  assert.deepEqual([m.power, m.flame_speed, m.orange, m.ember_bri, m.ember_on, m.top_on, m.top_rgb],
    [true, 5, 4, 2, true, true, [255, 0, 128]]);
  assert.equal(m.heater, 2); // a preset never touches the heater
  assert.deepEqual(h.sent, [['look', 'a1b2']]);
  assert.ok(core.lookMatches(m, COZY.look));
});

test('which saved preset is showing', () => {
  const showing = model({ flame_speed: 5, orange: 4, yellow: 1, ember_rgb: [0, 200, 255], ember_bri: 2,
    top_on: true, top_rgb: [255, 0, 128], heater: 2, setpoint: 19 });
  assert.ok(core.lookMatches(showing, COZY.look));
  assert.ok(!core.lookMatches(Object.assign({}, showing, { power: false }), COZY.look));
  assert.ok(!core.lookMatches(Object.assign({}, showing, { yellow: 2 }), COZY.look));
  assert.ok(!core.lookMatches(Object.assign({}, showing, { top_on: false }), COZY.look));
  // A dark top light is "off" whatever colour the fireplace remembers.
  const dark = Object.assign({}, COZY.look, { top_rgb: [0, 0, 0] });
  assert.ok(core.lookMatches(Object.assign({}, showing, { top_on: false, top_rgb: [9, 9, 9] }), dark));
  assert.ok(!core.lookMatches(showing, dark));
  // A cycling ember bed's colour keeps changing, so it doesn't count.
  const cycling = Object.assign({}, COZY.look, { ember_cycle: true });
  assert.ok(core.lookMatches(Object.assign({}, showing, { ember_cycle: true, ember_rgb: [1, 2, 3] }), cycling));
});
// Bug class (bdh-app-fireplace#10): a change made outside BDH (the Napoleon app, the remote) must
// show on the next poll; a pending optimistic value may only hide a server value from *before* it.
const OUTSIDE = [
  // [action, value, key, before, outside change]
  ['heater', 1, 'heater', 0, 2],
  ['heater', 0, 'heater', 1, 2],
  ['temp', 1, 'setpoint', 21, 19],
  ['flame_speed', 5, 'flame_speed', 3, 1],
  ['orange', 4, 'orange', 2, 0],
  ['yellow', 4, 'yellow', 2, 1],
  ['ember_bri', 1, 'ember_bri', 4, 3],
  ['ember_rgb', [1, 2, 3], 'ember_rgb', [255, 90, 30], [9, 9, 9]],
  ['top_rgb', [4, 5, 6], 'top_rgb', [0, 0, 0], [7, 7, 7]],
  ['eco', true, 'heat', 'off', 'high'],
  ['boost', true, 'heat', 'off', 'fan'],
  ['ember_cycle', true, 'ember_cycle', false, null],
  ['top_cycle', true, 'top_cycle', false, null],
  ['favourite', 'summerday', 'favourite', null, 'partytime'],
];

for (const [action, value, key, before, outside] of OUTSIDE) {
  test(`pending ${key} hides a lagging poll but not a newer outside change`, async () => {
    const h = harness({ [key]: before });
    h.card.act(action, value);
    const shown = h.card.model()[key];
    assert.notDeepEqual(shown, before);
    // The server still shows the value from before the write: the write is in flight.
    h.card.setServer(model({ [key]: before }));
    assert.deepEqual(h.card.model()[key], shown);
    // Changed in the Napoleon app before the write landed: that wins on the next poll.
    h.card.setServer(model({ [key]: outside }));
    assert.deepEqual(h.card.model()[key], outside);
    // ...and stays, even if a later poll goes back to the old value.
    h.card.setServer(model({ [key]: before }));
    assert.deepEqual(h.card.model()[key], before);
  });
}

test('rapid heater Low then High: a poll still showing Low or Off keeps High', () => {
  const h = harness({ heater: 0 });
  h.card.act('heater', 1);
  h.card.act('heater', 2);
  for (const lag of [0, 1]) {
    h.card.setServer(model({ heater: lag }));
    assert.equal(h.card.model().heater, 2);
  }
  h.card.setServer(model({ heater: 2 }));
  assert.equal(h.card.model().heater, 2);
});

test('the heater turned on in the Napoleon app shows on the next poll', () => {
  const h = harness({ heater: 0 });
  assert.equal(h.card.model().heater, 0);
  h.card.setServer(model({ heater: 1 }));
  assert.equal(h.card.model().heater, 1);
});

// Overlapping requests (review of #10): replies and polls can come back in any order; only the
// newest intent and the newest snapshot count, and a failure rolls back only its own action.
function deferred(serverModel) {
  const h = harness(serverModel, { defer: true });
  h.reply = (i, over) => { h.open[i].resolve({ model: model(over) }); return h.flush(); };
  h.reject = (i, msg) => { h.open[i].reject(new Error(msg)); return h.flush(); };
  return h;
}

test('an older Low failing does not clear a pending High', async () => {
  const h = deferred({ heater: 0 });
  h.card.act('heater', 1);
  h.card.act('heater', 2);
  await h.reject(0, 'Low failed');
  assert.equal(h.card.model().heater, 2);
  assert.deepEqual(h.errors, ['Low failed']);
  await h.reply(1, { heater: 2 });
  assert.equal(h.card.model().heater, 2);
});

test('a failure rolls back only its own action', async () => {
  const h = deferred({ heater: 0, flame_speed: 3 });
  h.card.act('flame_speed', 5);
  h.advance(400);
  h.card.act('heater', 2);
  await h.reject(1, 'High failed');
  assert.deepEqual([h.card.model().heater, h.card.model().flame_speed], [0, 5]);
});

test('a failed High brings back the Low still in flight, not Off', async () => {
  const h = deferred({ heater: 0 });
  h.card.act('eco', true);
  h.card.act('heater', 2);
  await h.reject(1, 'High failed');
  assert.deepEqual([h.card.model().heat, h.card.model().eco], ['low', true]);
});

// Review of 1.2.0b8: Fan only and Boost aren't Off. Each mode set elsewhere shows as itself,
// also while a Low of ours is pending, and the Off button lights only when the heat is off.
for (const outside of ['fan', 'boost', 'high']) {
  test(`pending Low does not hide ${outside} set in the Napoleon app`, async () => {
    const h = deferred({ heater: 0 });
    h.card.act('heater', 1);
    assert.equal(h.card.model().heat, 'low');
    h.card.setServer(model({ heat: 'off' })); // lagging
    assert.equal(h.card.model().heat, 'low');
    h.card.setServer(model({ heat: outside }));
    const m = h.card.model();
    assert.equal(m.heat, outside);
    assert.notEqual(core.heaterButton(m), 0);
    await h.reply(0, { heat: outside });
    assert.equal(h.card.model().heat, outside);
  });
}

test('the Off button lights only when the heat is off', () => {
  assert.equal(core.heaterButton(model({ heat: 'off' })), 0);
  assert.equal(core.heaterButton(model({ heat: 'low' })), 1);
  assert.equal(core.heaterButton(model({ heat: 'high' })), 2);
  assert.equal(core.heaterButton(model({ heat: 'fan' })), null);
  assert.equal(core.heaterButton(model({ heat: 'boost' })), null);
  const h = harness({ heat: 'boost' });
  assert.equal(core.heaterButton(h.card.model()), null);
  assert.equal(core.heaterButton(harness({ heat: 'fan', power: false }).card.model()), 0);
});

test('Eco off while Boost is showing leaves Boost', () => {
  const h = harness({ heat: 'boost' });
  h.card.act('eco', false);
  assert.equal(h.card.model().heat, 'boost');
  h.card.act('boost', false);
  assert.equal(h.card.model().heat, 'off');
});

test('a late Low reply does not overwrite an acknowledged High', async () => {
  const h = deferred({ heater: 0 });
  h.card.act('heater', 1);
  h.card.act('heater', 2);
  await h.reply(1, { heater: 2 });
  await h.reply(0, { heater: 1 }); // Low's reply, read before High landed
  assert.equal(h.card.model().heater, 2);
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().heater, 2);
});

test('Off, Low, Off: a delayed Low echo does not bring Low back', async () => {
  const h = deferred({ heater: 0 });
  h.card.act('heater', 1);
  h.card.act('heater', 0);
  h.card.setServer(model({ heater: 0 })); // a poll from before the writes
  assert.equal(h.card.model().heater, 0);
  await h.reply(0, { heater: 1 }); // Low's echo
  assert.equal(h.card.model().heater, 0);
  await h.reply(1, { heater: 0 });
  assert.equal(h.card.model().heater, 0);
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().heater, 0);

  // A GET sent after Off went out shows Off before Off's reply; that reply is then older and
  // dropped. The acknowledged Off must not end against the GET (it predates the reply): a
  // later read still echoing Low keeps Off.
  const g = deferred({ heater: 0 });
  g.card.act('heater', 1);
  g.card.act('heater', 0);
  g.card.setServer(model({ heater: 0 }));
  assert.equal(g.card.model().heater, 0);
  await g.reply(1, { heater: 0 });
  assert.equal(g.card.model().heater, 0);
  g.card.setServer(model({ heater: 1 }));
  assert.equal(g.card.model().heater, 0);
  await g.reply(0, { heater: 1 });
  assert.equal(g.card.model().heater, 0);
});

test('a poll that started before a newer snapshot is dropped', async () => {
  const h = deferred({ heater: 0 });
  const early = core.nextSeq(); // a poll goes out
  h.card.act('heater', 1);
  await h.reply(0, { heater: 1 });
  assert.equal(h.card.setServer(model({ heater: 0 }), early), false); // it comes back late
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().heater, 1);
});

test('+ past the writable ceiling does nothing; the recorded 24 °C still shows', () => {
  const h = harness({ setpoint: 24 });
  h.card.act('temp', 1);
  assert.equal(h.card.model().setpoint, 24);
  h.advance(700);
  assert.deepEqual(h.sent, []);
  assert.equal(h.changes, 0);
  h.card.act('temp', -1); // - still works, and goes down from what's shown
  assert.equal(h.card.model().setpoint, 23);
  h.advance(700);
  assert.deepEqual(h.sent, [['temp', 23]]);
  const top = harness({ setpoint: 23 });
  top.card.act('temp', 1);
  top.advance(700);
  assert.deepEqual(top.sent, []);
  const bottom = harness({ setpoint: 18 });
  bottom.card.act('temp', -1);
  bottom.advance(700);
  assert.deepEqual(bottom.sent, []);
});

test('pending values are timed on performance.now, not the wall clock', async () => {
  const realNow = Date.now;
  try {
    const card = new core.CardState(() => Promise.resolve(null), {});
    card.setServer(model({ heater: 0 }));
    card.act('heater', 1);
    Date.now = () => realNow() + 24 * 3600 * 1000; // the display's clock jumps a day ahead
    assert.equal(card.model().heater, 1);
    Date.now = () => realNow() - 24 * 3600 * 1000; // ...or back
    await new Promise((r) => setImmediate(r)); // acknowledged
    card.setServer(model({ heater: 0 }));
    assert.equal(card.model().heater, 1); // a lagging poll; the 12 s window isn't over
  } finally {
    Date.now = realNow;
  }
});

test('a reply reporting another value shows it', async () => {
  const h = deferred({ heater: 0 });
  h.card.act('heater', 1);
  await h.reply(0, { heater: 2 }); // High in the Napoleon app, just after our Low
  assert.equal(h.card.model().heater, 2);
});

test('a newer poll with a value nothing here wrote shows while the write is in flight', async () => {
  const h = deferred({ heater: 0 });
  h.card.act('heater', 1);
  h.card.setServer(model({ heater: 0 })); // lagging
  assert.equal(h.card.model().heater, 1);
  h.card.setServer(model({ heater: 2 })); // High in the Napoleon app, 44 s into a slow Low
  assert.equal(h.card.model().heater, 2);
  await h.reply(0, { heater: 2 });
  assert.equal(h.card.model().heater, 2);
});

test('the same pending changes after acknowledgement', async () => {
  for (const [action, value, key, before, outside] of OUTSIDE) {
    const h = harness({ [key]: before });
    h.card.act(action, value);
    const shown = h.card.model()[key];
    h.advance(700);
    await h.flush(); // acknowledged
    h.card.setServer(model({ [key]: before }));
    assert.deepEqual(h.card.model()[key], shown, key);
    h.card.setServer(model({ [key]: outside }));
    assert.deepEqual(h.card.model()[key], outside, key);
  }
});