// Card logic (fireplace-core.js) and the renderer mapping. Run: node --test tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../../fireplace/static/fireplace/fireplace-core.js');
const { targetsFromModel } = require('../../fireplace/static/fireplace/flames.js');

function model(over) {
  return Object.assign({
    available: true, power: true, heat: 'low', minT: 18, maxT: 27, stepT: 1,
    flame_speed: 3, orange: 2, yellow: 2, ember_on: true, ember_bri: 4, ember_max: 4, ember_rgb: [255, 90, 30],
    top_on: false, top_rgb: [0, 0, 0], favourite: null, ember_cycle: false, top_cycle: false,
  }, over || {});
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

// What the card shows for a server model (mode, level and setpoint come from `heat`).
const shown = (over) => harness(over).card.model();

test('status line', () => {
  assert.equal(core.statusText(shown({ available: false })), 'Unavailable');
  assert.equal(core.statusText(shown({ power: false })), 'Off');
  assert.equal(core.statusText(shown()), '<b>On</b> · Flame 3/5 · Heater <b>Low</b>');
  assert.equal(core.statusText(shown({ heat: 'high' })), '<b>On</b> · Flame 3/5 · Heater <b>High</b>');
  assert.equal(core.statusText(shown({ heat: 'boost' })), '<b>On</b> · Flame 3/5 · Heater <b>Boost</b>');
  assert.equal(core.statusText(shown({ heat: 'fan' })), '<b>On</b> · Flame 3/5 · <b>Fan only</b>');
  assert.equal(core.statusText(shown({ heat: 'off' })), '<b>On</b> · Flame 3/5 · Heater off');
  assert.equal(core.statusText(shown({ heat: 'thermo:21' })), '<b>On</b> · Flame 3/5 · <b>Thermostat</b> 21°C');
  assert.equal(core.statusText(shown({ heat: 'thermo:21' }), 'imperial'), '<b>On</b> · Flame 3/5 · <b>Thermostat</b> 70°F');
});

test('the heat value splits into mode, level and setpoint', () => {
  const parts = (heat) => { const m = shown({ heat }); return [m.mode, m.level, m.setpoint]; };
  assert.deepEqual(parts('off'), ['off', null, null]);
  for (const l of ['fan', 'low', 'high', 'boost']) assert.deepEqual(parts(l), ['manual', l, null]);
  assert.deepEqual(parts('thermo:18'), ['thermo', null, 18]);
  assert.deepEqual(parts('thermo:27'), ['thermo', null, 27]);
  assert.deepEqual(parts(undefined), ['off', null, null]);
});

test('°F follows the hub: the thermostat range is 64-81 °F', () => {
  assert.deepEqual([18, 21, 27].map((c) => core.tempText(c, 'imperial')), ['64°F', '70°F', '81°F']);
  assert.deepEqual([18, 27].map((c) => core.tempText(c, 'metric')), ['18°C', '27°C']);
  assert.equal(core.tempText(null, 'metric'), '–');
});

test('model: off fireplace shows the heater off', () => {
  const h = harness({ power: false, heat: 'high' });
  assert.equal(h.card.model().heat, 'off');
  assert.equal(h.card.model().mode, 'off');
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
  const h = harness({ heat: 'off' });
  h.card.act('heat', 'low');
  await h.flush(); // acknowledged
  h.card.setServer(model({ heat: 'low' }));
  assert.equal(h.card.model().heat, 'low');
  // Changed elsewhere afterwards: the new server value shows right away.
  h.card.setServer(model({ heat: 'off' }));
  assert.equal(h.card.model().heat, 'off');
});

test('each level and the thermostat send one heat/temp action and show at once', () => {
  for (const level of ['fan', 'low', 'high', 'boost', 'off']) {
    const h = harness({ heat: level === 'off' ? 'high' : 'off' });
    h.card.act('heat', level);
    assert.deepEqual(h.sent, [['heat', level]]);
    assert.equal(h.card.model().heat, level);
  }
  const t = harness({ heat: 'off' });
  t.card.act('heat', 'thermo');
  assert.deepEqual(t.sent, [['temp', 18]]); // the default target, sent at once
  assert.deepEqual([t.card.model().mode, t.card.model().setpoint], ['thermo', 18]);
});

test('the Manual chip goes back to the last level; Thermostat to the last target', () => {
  const h = harness({ heat: 'off' });
  h.card.act('heat', 'manual');
  assert.deepEqual(h.sent, [['heat', 'low']]); // Low by default
  const b = harness({ heat: 'boost' });
  b.card.model(); // Boost showing
  b.card.setServer(model({ heat: 'thermo:24' }));
  b.card.model();
  b.card.act('heat', 'manual');
  assert.deepEqual(b.sent, [['heat', 'boost']]);
  b.card.act('heat', 'thermo');
  assert.deepEqual(b.sent.at(-1), ['temp', 24]);
  // Tapping the chip that's already on does nothing.
  const same = harness({ heat: 'thermo:20' });
  same.card.act('heat', 'thermo');
  same.card.act('heat', 'manual');
  same.card.act('heat', 'manual');
  assert.deepEqual(same.sent, [['heat', 'low']]);
});

test('thermostat ± is debounced: several taps are one write 0.7 s after the last', () => {
  const h = harness({ heat: 'thermo:21' });
  h.card.act('temp', 1);
  h.advance(500);
  h.card.act('temp', 1);
  h.advance(500);
  h.card.act('temp', 1);
  assert.equal(h.card.model().setpoint, 24);
  assert.deepEqual(h.sent, []);
  h.advance(699);
  assert.deepEqual(h.sent, []);
  h.advance(1);
  assert.deepEqual(h.sent, [['temp', 24]]);
  h.card.act('temp', -1);
  h.advance(700);
  assert.deepEqual(h.sent.at(-1), ['temp', 23]);
});

test('thermostat stops at 18 and 27', () => {
  const top = harness({ heat: 'thermo:26' });
  top.card.act('temp', 1);
  top.card.act('temp', 1);
  assert.equal(top.card.model().setpoint, 27);
  top.advance(700);
  assert.deepEqual(top.sent, [['temp', 27]]);
  const bottom = harness({ heat: 'thermo:18' });
  bottom.card.act('temp', -1);
  bottom.advance(700);
  assert.deepEqual(bottom.sent, []);
  assert.equal(bottom.card.model().setpoint, 18);
});

test('flame Off during a ± pause: the queued target is dropped, so heat stays off', () => {
  // Review of 1.3.0b1: + then flame Off within 0.7 s sent power=false, then the target,
  // and the server powered the fireplace back on for it.
  const h = harness({ heat: 'thermo:21' });
  h.card.act('temp', 1);
  assert.equal(h.card.model().setpoint, 22);
  h.advance(300);
  h.card.act('power');
  h.advance(2000);
  assert.deepEqual(h.sent, [['power', false]]);
  const m = h.card.model();
  assert.deepEqual([m.power, m.heat], [false, 'off']);
  // A queued slider or colour would light it again too.
  const g = harness();
  g.card.act('ember_bri', 2);
  g.card.act('top_rgb', [0, 200, 255]);
  g.card.act('power');
  g.advance(2000);
  assert.deepEqual(g.sent, [['power', false]]);
  // The fireplace was off and + lit it here only: Off goes back to off, nothing else is sent.
  const off = harness({ power: false, heat: 'off' });
  off.card.act('temp', 1);
  assert.equal(off.card.model().power, true);
  off.card.act('power');
  off.advance(2000);
  assert.deepEqual(off.sent, [['power', false]]);
  assert.equal(off.card.model().power, false);
});

test('a level tapped during a ± pause wins: the debounced target is not sent', () => {
  const h = harness({ heat: 'thermo:21' });
  h.card.act('temp', 1);
  h.card.act('heat', 'high');
  h.advance(1000);
  assert.deepEqual(h.sent, [['heat', 'high']]);
  assert.equal(h.card.model().heat, 'high');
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
  const h = harness({ power: false, heat: 'off' });
  h.card.act('heat', 'high');
  assert.deepEqual([h.card.model().power, h.card.model().heat], [true, 'high']);
  h.card.act('top_on', true);
  h.card.act('heat', 'boost');
  assert.deepEqual(h.sent, [['heat', 'high'], ['top_on', true], ['heat', 'boost']]);
});

test('a failed action rolls back and reports the error', async () => {
  const h = harness();
  h.fail = 'Turn the fireplace on first';
  h.card.act('heat', 'high');
  assert.equal(h.card.model().heat, 'high');
  await h.flush();
  assert.equal(h.card.model().heat, 'low');
  assert.deepEqual(h.errors, ['Turn the fireplace on first']);
});

test("the server's reply replaces the model", async () => {
  const h = harness({}, { reply: () => model({ flame_speed: 1, orange: 4 }) });
  h.card.act('heat', 'high');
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
  const h = harness({ power: false, heat: 'high', ember_on: false, ember_bri: 0 });
  h.card.act('look', COZY);
  const m = h.card.model();
  assert.deepEqual([m.power, m.flame_speed, m.orange, m.ember_bri, m.ember_on, m.top_on, m.top_rgb],
    [true, 5, 4, 2, true, true, [255, 0, 128]]);
  assert.equal(m.heat, 'high'); // a preset never touches the heater
  assert.deepEqual(h.sent, [['look', 'a1b2']]);
  assert.ok(core.lookMatches(m, COZY.look));
});

test('which saved preset is showing', () => {
  const showing = model({ flame_speed: 5, orange: 4, yellow: 1, ember_rgb: [0, 200, 255], ember_bri: 2,
    top_on: true, top_rgb: [255, 0, 128], heat: 'thermo:19' });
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
  ['heat', 'low', 'heat', 'off', 'high'],
  ['heat', 'off', 'heat', 'low', 'high'],
  ['heat', 'boost', 'heat', 'high', 'fan'],
  ['heat', 'fan', 'heat', 'thermo:20', 'boost'],
  ['heat', 'thermo', 'heat', 'off', 'thermo:22'],
  ['temp', 1, 'heat', 'thermo:21', 'thermo:19'],
  ['temp', -1, 'heat', 'thermo:21', 'low'],
  ['flame_speed', 5, 'flame_speed', 3, 1],
  ['orange', 4, 'orange', 2, 0],
  ['yellow', 4, 'yellow', 2, 1],
  ['ember_bri', 1, 'ember_bri', 4, 3],
  ['ember_rgb', [1, 2, 3], 'ember_rgb', [255, 90, 30], [9, 9, 9]],
  ['top_rgb', [4, 5, 6], 'top_rgb', [0, 0, 0], [7, 7, 7]],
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
  const h = harness({ heat: 'off' });
  h.card.act('heat', 'low');
  h.card.act('heat', 'high');
  for (const lag of ['off', 'low']) {
    h.card.setServer(model({ heat: lag }));
    assert.equal(h.card.model().heat, 'high');
  }
  h.card.setServer(model({ heat: 'high' }));
  assert.equal(h.card.model().heat, 'high');
});

test('the heater turned on in the Napoleon app shows on the next poll', () => {
  const h = harness({ heat: 'off' });
  assert.equal(h.card.model().heat, 'off');
  h.card.setServer(model({ heat: 'low' }));
  assert.equal(h.card.model().heat, 'low');
});

// Overlapping requests (review of #10): replies and polls can come back in any order; only the
// newest intent and the newest snapshot count, and a failure rolls back only its own action.
function deferred(serverModel) {
  const h = harness(serverModel, { defer: true });
  h.reply = (i, over) => { h.open[i].resolve({ model: model(over) }); return h.flush(); };
  h.reject = (i, msg) => { h.open[i].reject(new Error(msg)); return h.flush(); };
  return h;
}

test('a failed High after a ± still in its pause goes back to what was sent, not the cancelled target', async () => {
  const h = deferred({ heat: 'thermo:20' });
  h.card.act('temp', 1);
  assert.equal(h.card.model().heat, 'thermo:21');
  h.card.act('heat', 'high'); // within 0.7 s: the 21 is never sent
  assert.deepEqual(h.sent, [['heat', 'high']]);
  await h.reject(0, 'High failed');
  assert.equal(h.card.model().heat, 'thermo:20');
  h.advance(1000);
  assert.deepEqual(h.sent, [['heat', 'high']]);
});

test('a failed High brings back the Low still in flight, not Off (1.2.0b8)', async () => {
  const h = deferred({ heat: 'off' });
  h.card.act('heat', 'low');
  h.card.act('heat', 'high');
  await h.reject(1, 'High failed');
  assert.equal(h.card.model().heat, 'low');
  await h.reject(0, 'Low failed too');
  assert.equal(h.card.model().heat, 'off');
});

test('an older Low failing does not clear a pending High', async () => {
  const h = deferred({ heat: 'off' });
  h.card.act('heat', 'low');
  h.card.act('heat', 'high');
  await h.reject(0, 'Low failed');
  assert.equal(h.card.model().heat, 'high');
  assert.deepEqual(h.errors, ['Low failed']);
  await h.reply(1, { heat: 'high' });
  assert.equal(h.card.model().heat, 'high');
});

test('a failure rolls back only its own action', async () => {
  const h = deferred({ heat: 'off', top_on: false });
  h.card.act('top_on', true);
  h.card.act('heat', 'high');
  await h.reject(1, 'High failed');
  assert.deepEqual([h.card.model().heat, h.card.model().top_on], ['off', true]);
});

test('a late Low reply does not overwrite an acknowledged High', async () => {
  const h = deferred({ heat: 'off' });
  h.card.act('heat', 'low');
  h.card.act('heat', 'high');
  await h.reply(1, { heat: 'high' });
  await h.reply(0, { heat: 'low' }); // Low's reply, read before High landed
  assert.equal(h.card.model().heat, 'high');
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().heat, 'high');
});

test('Off, Low, Off: a delayed Low echo does not bring Low back', async () => {
  const h = deferred({ heat: 'off' });
  h.card.act('heat', 'low');
  h.card.act('heat', 'off');
  h.card.setServer(model({ heat: 'off' })); // a poll from before the writes
  assert.equal(h.card.model().heat, 'off');
  await h.reply(0, { heat: 'low' }); // Low's echo
  assert.equal(h.card.model().heat, 'off');
  await h.reply(1, { heat: 'off' });
  assert.equal(h.card.model().heat, 'off');
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().heat, 'off');

  // A GET sent after Off went out shows Off before Off's reply; that reply is then older and
  // dropped. The acknowledged Off must not end against the GET (it predates the reply): a
  // later read still echoing Low keeps Off.
  const g = deferred({ heat: 'off' });
  g.card.act('heat', 'low');
  g.card.act('heat', 'off');
  g.card.setServer(model({ heat: 'off' }));
  assert.equal(g.card.model().heat, 'off');
  await g.reply(1, { heat: 'off' });
  assert.equal(g.card.model().heat, 'off');
  g.card.setServer(model({ heat: 'low' }));
  assert.equal(g.card.model().heat, 'off');
  await g.reply(0, { heat: 'low' });
  assert.equal(g.card.model().heat, 'off');
});

test('a poll that started before a newer snapshot is dropped', async () => {
  const h = deferred({ heat: 'off' });
  const early = core.nextSeq(); // a poll goes out
  h.card.act('heat', 'low');
  await h.reply(0, { heat: 'low' });
  assert.equal(h.card.setServer(model({ heat: 'off' }), early), false); // it comes back late
  h.advance(core.PENDING_MS + 1);
  assert.equal(h.card.model().heat, 'low');
});

test('+ past the writable ceiling does nothing; a reported 28 °C still shows', () => {
  const h = harness({ heat: 'thermo:28' });
  h.card.act('temp', 1);
  assert.equal(h.card.model().setpoint, 28);
  h.advance(700);
  assert.deepEqual(h.sent, []);
  assert.equal(h.changes, 0);
  h.card.act('temp', -1); // - still works, and goes down from what's shown
  assert.equal(h.card.model().setpoint, 27);
  h.advance(700);
  assert.deepEqual(h.sent, [['temp', 27]]);
  const top = harness({ heat: 'thermo:27' });
  top.card.act('temp', 1);
  top.advance(700);
  assert.deepEqual(top.sent, []);
});
test('pending values are timed on performance.now, not the wall clock', async () => {
  const realNow = Date.now;
  try {
    const card = new core.CardState(() => Promise.resolve(null), {});
    card.setServer(model({ heat: 'off' }));
    card.act('heat', 'low');
    Date.now = () => realNow() + 24 * 3600 * 1000; // the display's clock jumps a day ahead
    assert.equal(card.model().heat, 'low');
    Date.now = () => realNow() - 24 * 3600 * 1000; // ...or back
    await new Promise((r) => setImmediate(r)); // acknowledged
    card.setServer(model({ heat: 'off' }));
    assert.equal(card.model().heat, 'low'); // a lagging poll; the 12 s window isn't over
  } finally {
    Date.now = realNow;
  }
});

test('a reply reporting another value shows it', async () => {
  const h = deferred({ heat: 'off' });
  h.card.act('heat', 'low');
  await h.reply(0, { heat: 'high' }); // High in the Napoleon app, just after our Low
  assert.equal(h.card.model().heat, 'high');
});

test('a newer poll with a value nothing here wrote shows while the write is in flight', async () => {
  const h = deferred({ heat: 'off' });
  h.card.act('heat', 'low');
  h.card.setServer(model({ heat: 'off' })); // lagging
  assert.equal(h.card.model().heat, 'low');
  h.card.setServer(model({ heat: 'high' })); // High in the Napoleon app, 44 s into a slow Low
  assert.equal(h.card.model().heat, 'high');
  await h.reply(0, { heat: 'high' });
  assert.equal(h.card.model().heat, 'high');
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