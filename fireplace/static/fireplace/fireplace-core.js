/* Fireplace card logic, ported from hass-napoleon's napoleon-fireplace-card
 * (_model / _act / optimistic _pending / _debounced). No DOM here, so the node
 * tests can load it: node --test tests/js/*.test.js
 */
(function (root) {
  "use strict";

  const PENDING_MS = 12000;
  // A write can take this long on the hub (service's cloud.CALL_TIMEOUT) before it fails.
  const IN_FLIGHT_MS = 45000;
  const EMBER_MAX = 4; // pynapoleon's ember_bed_brightness is 0..4
  const PRESETS = [
    { option: "partytime", name: "Party Time", icon: "fa-champagne-glasses" },
    { option: "campfirewarmth", name: "Campfire", icon: "fa-campground" },
    { option: "summerday", name: "Summer Day", icon: "fa-sun" },
    { option: "glowingsunset", name: "Sunset", icon: "fa-cloud-sun" },
  ];
  const SWATCHES = ["#ff5a1e", "#ff2a00", "#ffb020", "#ffffff", "#3a7bff", "#00c8ff", "#b040ff", "#30e070"];
  const MEDIA = ["logs", "crystals"];
  // What a saved look holds: the flame and lights, never the heater (service.LOOK_FIELDS).
  const LOOK_KEYS = ["flame_speed", "orange", "yellow", "ember_cycle", "ember_rgb", "ember_bri", "top_cycle", "top_rgb"];

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const hexToRgb = (hex) => {
    const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hex || "");
    return m ? [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)] : [255, 90, 30];
  };
  const rgbToHex = (a) =>
    Array.isArray(a) && a.length === 3
      ? "#" + a.map((x) => clamp(Math.round(+x), 0, 255).toString(16).padStart(2, "0")).join("")
      : "#ff5a1e";
  const sameVal = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  const monotonicNow = () =>
    typeof performance !== "undefined" && performance.now ? performance.now() : Date.now();

  // Orders requests: snapshots, sends and replies on this page all take the next number.
  let lastSeq = 0;
  const nextSeq = () => ++lastSeq;

  // The renderer's ember brightness is on the card's 0..5 scale.
  function rendererModel(m) {
    return Object.assign({}, m, { ember_bri: ((m.ember_bri || 0) * 5) / (m.ember_max || EMBER_MAX) });
  }

  // °C on the hub's units: "metric" or "imperial" (bdh_sdk.units). Whole degrees.
  const toUnits = (c, units) => (units === "imperial" ? Math.round((c * 9) / 5 + 32) : c);
  const tempText = (c, units) => (c == null ? "–" : `${toUnits(c, units)}°${units === "imperial" ? "F" : "C"}`);

  // The heater's one value (service.heat_of): off, fan, low, high, boost or thermo:<°C>.
  const LEVELS = ["fan", "low", "high", "boost"];
  const THERMO = "thermo:";
  function heatParts(heat) {
    if (typeof heat === "string" && heat.startsWith(THERMO)) {
      return { mode: "thermo", level: null, setpoint: +heat.slice(THERMO.length) };
    }
    return LEVELS.includes(heat) ? { mode: "manual", level: heat, setpoint: null } : { mode: "off", level: null, setpoint: null };
  }

  function statusText(m, units) {
    if (!m.available) return "Unavailable";
    if (!m.power) return "Off";
    const LV = { fan: "<b>Fan only</b>", low: "Heater <b>Low</b>", high: "Heater <b>High</b>", boost: "Heater <b>Boost</b>" };
    const heat = m.mode === "thermo" ? `<b>Thermostat</b> ${tempText(m.setpoint, units)}`
      : m.mode === "manual" ? LV[m.level] : "Heater off";
    return `<b>On</b> · Flame ${m.flame_speed}/5 · ${heat}`;
  }

  class CardState {
    /**
     * @param {(action: string, value: any) => Promise<any>} send  POSTs one action; resolves with
     *   the server's shaped fireplace ({model}) or rejects with an Error.
     * @param {{onChange?: function, onError?: function, now?: function, setTimeout?: function,
     *          clearTimeout?: function}} opts  now: milliseconds on a monotonic clock (default performance.now)
     */
    constructor(send, opts) {
      this.send = send;
      // A monotonic clock: a wall-clock change on the display mustn't end or stretch a pending value.
      this.opts = Object.assign({ onChange() {}, onError() {}, now: monotonicNow }, opts || {});
      this._setTimeout = this.opts.setTimeout || ((f, ms) => setTimeout(f, ms));
      this._clearTimeout = this.opts.clearTimeout || ((t) => clearTimeout(t));
      this.server = null;
      this._snapSeq = 0; // when the request behind `server` started (nextSeq)
      this._pending = {};
      this._timers = {};
      this.panel = null;
      // What the Manual and Thermostat chips go back to: the last level / target seen.
      this.lastLevel = "low";
      this.lastSetpoint = null;
    }

    /** A snapshot from the server; `seq` is nextSeq() taken when its request started. A snapshot
     *  whose request started before the one already shown is older, and is dropped. */
    setServer(model, seq) {
      if (seq == null) seq = nextSeq();
      if (seq < this._snapSeq) return false;
      this._snapSeq = seq;
      this.server = model;
      return true;
    }

    model() {
      const m = Object.assign({}, this.server || { available: false, power: false });
      const now = this.opts.now();
      for (const [k, p] of Object.entries(this._pending)) {
        if (now > p.until) {
          delete this._pending[k];
          continue;
        }
        if (sameVal(m[k], p.value)) {
          // The write's own value ends it only in a snapshot that has it for sure: the
          // accepted reply, or one requested after the reply. Until then it keeps the field,
          // so a late echo of an earlier write (Low in Off, Low, Off) can't show.
          if (p.acked != null && this._snapSeq >= p.acked) delete this._pending[k];
          continue;
        }
        // A pending value only hides a server value from before it: the one it replaced, or an
        // earlier write's. Any other value is a newer change made elsewhere (the Napoleon app,
        // the remote) and wins at once, in flight or in the reply.
        // Limit: a change elsewhere *back to* a value from before the write (e.g. Off again)
        // looks like a lagging read, so it shows only when the pending value expires.
        if (p.stale.some((v) => sameVal(m[k], v))) m[k] = p.value;
        else delete this._pending[k];
      }
      if (!m.power) m.heat = "off";
      Object.assign(m, heatParts(m.heat));
      if (m.level) this.lastLevel = m.level;
      if (m.setpoint != null) this.lastSetpoint = m.setpoint;
      return m;
    }

    _optimistic(key, value) {
      let prev = this._pending[key];
      const stale = prev ? prev.stale.concat([prev.value]) : [];
      stale.push(this.server ? this.server[key] : undefined);
      // An intent replaced before it was sent (a ± target still in its pause, then a level)
      // is cancelled and never will be: it's no fallback if this one fails.
      while (prev && prev.req == null) prev = prev.prev;
      this._pending[key] = {
        value,
        until: this.opts.now() + PENDING_MS,
        stale: stale.filter((v) => !sameVal(v, value)),
        req: null, // nextSeq() when sent
        acked: null, // set on the reply: snapshots from this seq on have the write
        prev, // the intent this one replaced; it comes back if this one fails while that's in flight
      };
    }

    _debounced(key, fn, ms = 400) {
      this._clearTimeout(this._timers[key]);
      this._timers[key] = this._setTimeout(fn, ms);
    }

    /** Send one action. `keys` are the pending fields it carries: their newest unsent values
     *  are tagged with this request, so its reply or failure touches only those. */
    _call(action, value, keys) {
      const seq = nextSeq();
      const mine = [];
      for (const k of keys) {
        const rec = this._pending[k];
        if (rec && rec.req == null) {
          rec.req = seq;
          rec.until = this.opts.now() + IN_FLIGHT_MS + PENDING_MS;
          mine.push([k, rec]);
        }
      }
      let p;
      try {
        p = Promise.resolve(this.send(action, value));
      } catch (e) {
        p = Promise.reject(e);
      }
      return p.then(
        (fp) => {
          // `acked`: the first snapshot that surely has the write. The reply if it's shown;
          // if a newer snapshot already replaced it, the next one requested from now on.
          const shown = !!(fp && fp.model) && this.setServer(fp.model, seq);
          const acked = shown ? seq : nextSeq();
          const until = this.opts.now() + PENDING_MS;
          for (const [, rec] of mine) Object.assign(rec, { acked, until });
          this.opts.onChange();
        },
        (err) => {
          // Roll back only this request's values; a newer intent for the same field stays.
          // If it replaced an earlier intent that is still in flight (Low, then High that
          // failed), the earlier one shows again.
          const now = this.opts.now();
          for (const [k, rec] of mine) {
            rec.failed = true;
            if (this._pending[k] !== rec) continue;
            let back = rec.prev;
            while (back && (back.failed || now > back.until)) back = back.prev;
            if (back) this._pending[k] = back;
            else delete this._pending[k];
          }
          this.opts.onChange();
          this.opts.onError(err && err.message ? err.message : String(err));
        },
      );
    }

    act(action, value) {
      const m = this.model();
      switch (action) {
        case "power":
          if (m.power) {
            // Flame off: drop every change still waiting for its pause (a ± target, a slider,
            // a colour) and what it shows. Sent after the Off, the server would light the
            // fireplace again for it (a thermostat target turns heat on, so power on).
            for (const t of Object.values(this._timers)) this._clearTimeout(t);
            this._timers = {};
            for (const [k, p] of Object.entries(this._pending)) if (p.req == null) delete this._pending[k];
          }
          this._optimistic("power", !m.power);
          if (m.power && this.panel !== "heat") this.panel = null; // Heat stays open: it says how to get heat back
          this._call("power", !m.power, ["power"]);
          break;
        case "heat": {
          // value: off, a level (fan/low/high/boost), "manual" (the last level) or "thermo"
          // (the thermostat at its last target). One property is written; the fireplace turns
          // the other modes off itself.
          let v = value;
          if (v === "manual") v = this.lastLevel || "low";
          if (v === "thermo") return this.act("temp", 0);
          if (v !== "off" && !LEVELS.includes(v)) return;
          this._clearTimeout(this._timers.temp); // a pending ± would undo this
          if (sameVal(m.heat, v)) return;
          this._optimistic("heat", v);
          if (v !== "off" && !m.power) this._optimistic("power", true);
          this._call("heat", v, ["heat", "power"]);
          break;
        }
        case "temp": {
          // value: -1 / +1 a step, or 0 for the thermostat at its last target. Sent after a
          // 0.7 s pause, so a run of taps is one write.
          const cur = m.setpoint != null ? m.setpoint : this.lastSetpoint != null ? this.lastSetpoint : m.minT;
          if (value === 0 && m.mode === "thermo") return;
          // The fireplace can report a target past what can be chosen here: keep showing it, and
          // don't let + turn it down.
          if (value > 0 && cur >= m.maxT) return;
          if (value < 0 && m.setpoint != null && cur <= m.minT) return;
          const next = clamp(cur + Math.sign(value) * m.stepT, m.minT, m.maxT);
          this._optimistic("heat", THERMO + next);
          if (!m.power) this._optimistic("power", true);
          const send = () => this._call("temp", next, ["heat", "power"]);
          if (value === 0) send(); // the Thermostat chip: at once
          else this._debounced("temp", send, 700);
          break;
        }
        case "flame_speed":
        case "orange":
        case "yellow":
          this._optimistic(action, value);
          this._debounced(action, () => this._call(action, value, [action]));
          break;
        case "ember_bri":
          this._optimistic("ember_bri", value);
          this._optimistic("ember_on", value > 0);
          if (value > 0 && !m.power) this._optimistic("power", true);
          this._debounced("ember", () => this._call("ember_bri", value, ["ember_bri", "ember_on", "power"]));
          break;
        case "ember_rgb":
          this._optimistic("ember_rgb", value);
          this._debounced("ember_rgb", () => this._call("ember_rgb", value, ["ember_rgb"]));
          break;
        case "top_on":
          this._optimistic("top_on", value);
          if (value && !m.power) this._optimistic("power", true);
          this._call("top_on", value, ["top_on", "power"]);
          break;
        case "top_rgb":
          this._optimistic("top_rgb", value);
          this._optimistic("top_on", true);
          this._debounced("top_rgb", () => this._call("top_rgb", value, ["top_rgb", "top_on"]));
          break;
        case "ember_cycle":
        case "top_cycle":
          this._optimistic(action, value);
          this._call(action, value, [action]);
          break;
        case "favourite":
          // The server powers the fireplace on first if needed.
          this._optimistic("favourite", value);
          if (!m.power) this._optimistic("power", true);
          this._call("favourite", value, ["favourite", "power"]);
          break;
        case "look": {
          // value is a saved look {id, name, look}; the server sets whatever differs.
          const l = value.look;
          for (const k of LOOK_KEYS) if (l[k] != null) this._optimistic(k, l[k]);
          this._optimistic("ember_on", l.ember_bri > 0);
          this._optimistic("top_on", !!(l.top_rgb && l.top_rgb.some((c) => c > 0)));
          if (!m.power) this._optimistic("power", true);
          this._call("look", value.id, LOOK_KEYS.concat(["ember_on", "top_on", "power"]));
          break;
        }
        default:
          return;
      }
      this.opts.onChange();
    }
  }

  // Is the fireplace showing this saved look right now? (A dark top light is off whatever its colour.)
  function lookMatches(m, look) {
    if (!m.power || !look) return false;
    const dark = (rgb) => !rgb || !rgb.some((c) => c > 0);
    return LOOK_KEYS.every((k) => {
      if (look[k] == null) return true;
      if (k === "top_rgb") return dark(look.top_rgb) ? !m.top_on : !!m.top_on && sameVal(m.top_rgb, look.top_rgb);
      // A cycling light's colour keeps changing, so it doesn't count.
      if (k === "ember_rgb" && (look.ember_cycle || !look.ember_bri)) return true;
      return sameVal(m[k], look[k]);
    });
  }

  const api = { CardState, PENDING_MS, IN_FLIGHT_MS, nextSeq, EMBER_MAX, PRESETS, SWATCHES, MEDIA, LOOK_KEYS, LEVELS, clamp, hexToRgb, rgbToHex,
    sameVal, rendererModel, statusText, lookMatches, heatParts, toUnits, tempText };
  root.FireplaceCore = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
