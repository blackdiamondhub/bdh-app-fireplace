"""Fireplace state and commands.

The worker (and the page, when the worker is late) polls the Napoleon cloud
into a snapshot; the page and the homepage read that snapshot. Every write is
remembered for ``PENDING_S`` seconds so a poll that still carries the old
value (the cloud lags a few seconds) doesn't snap the UI back. A poll showing
any *other* value is a change made outside the app, and it wins at once.
"""
from __future__ import annotations

import asyncio
import dataclasses
import itertools
import logging
import threading
import time

from . import cloud
from .cloud import AppError

APP = cloud.APP
log = logging.getLogger(__name__)

#: How long a write overrides what the cloud reports.
PENDING_S = 12.0
#: Poll this often while someone has the page open...
FAST_POLL = 12.0
#: ...and this often otherwise (the homepage status still needs to know).
SLOW_POLL = 300.0
#: The page counts as open this long after its last state request.
VIEWER_WINDOW = 120.0

# The thermostat's range, as in the Napoleon app: set_temperature 1..10 is
# 18..27 °C (raw + 17, recorded live; pynapoleon >= 0.0.7 converts) and 0 is
# the thermostat off. Flame 1..5 / colours 0..4 as in hass-napoleon.
MIN_T, MAX_T, STEP_T = 18, 27, 1
FLAME_SPEED = (1, 5)
FLAME_COLOUR = (0, 4)
#: pynapoleon accepts ember_bed_brightness 0..4.
EMBER_MAX = 4
HEATER_VALUES = (0, 1, 2)
#: The heater's manual levels. Each is one Ayla property, and the fireplace
#: turns the others off itself (recorded live): Fan only heater=1, Low
#: eco_mode=1, High heater=2, Boost boost_mode=1. Low is *not* heater=1; that's
#: Fan only. The thermostat (set_temperature > 0) is the other way to run it.
HEAT_LEVELS = ("fan", "low", "high", "boost")
HEAT_MODES = ("off",) + HEAT_LEVELS
#: The heat value while the thermostat runs: ``thermo:<°C>`` (one pending
#: field for the whole heater, so a write to one property and a lagging read of
#: another can't disagree).
THERMO = "thermo:"
#: The ``heater`` action's 0 / 1 / 2 (the assistant's and the old page's Off / Low / High).
HEATER_HEAT = {0: "off", 1: "low", 2: "high"}
FAVOURITES = (
    ("partytime", "Party Time"),
    ("campfirewarmth", "Campfire"),
    ("summerday", "Summer Day"),
    ("glowingsunset", "Sunset"),
)
FAVOURITE_IDS = tuple(f for f, _ in FAVOURITES)

FLAGS = {
    "ember_cycle": ("ember_bed_cycling", "set_ember_bed_cycling"),
    "top_cycle": ("top_light_cycling", "set_top_light_cycling"),
}
LEVELS = {
    "flame_speed": ("flame_speed", "set_flame_speed", FLAME_SPEED),
    "orange": ("orange_flame", "set_orange_flame", FLAME_COLOUR),
    "yellow": ("yellow_flame", "set_yellow_flame", FLAME_COLOUR),
}
ACTIONS = ("power", "heat", "heater", "eco", "boost", "temp", "ember_bri", "ember_rgb", "top_on", "top_rgb",
           "favourite", "look", *LEVELS, *FLAGS)

#: A saved look: the flame and lights, never the heater. Model key -> FireplaceState field.
LOOK_FIELDS = {
    "flame_speed": "flame_speed",
    "orange": "orange_flame",
    "yellow": "yellow_flame",
    # Cycling first: a colour is only kept once cycling is off.
    "ember_cycle": "ember_bed_cycling",
    "ember_rgb": "ember_bed_rgb",
    "ember_bri": "ember_bed_brightness",
    "top_cycle": "top_light_cycling",
    "top_rgb": "top_light_rgb",
}
LOOK_SETTERS = {k: "set_" + f for k, f in LOOK_FIELDS.items()}
LOOKS_KEY = "looks"  # app_state: [{"id", "name", "look": {...}}]
#: Guests' presets live apart from the house's and go after GUEST_LOOK_DAYS.
GUEST_LOOKS_KEY = "guest_looks"  # app_state: [{"id", "name", "look", "saved": unix seconds}]
GUEST_LOOK_DAYS = 14
MAX_LOOKS = 8
MAX_LOOK_NAME = 24
#: Wall clock for guest preset expiry (cloud.clock is monotonic).
wall = time.time

OFF_MESSAGE = "Turn the fireplace on first"


class Invalid(AppError):
    """A bad request (unknown action, value out of range)."""


class NotFound(AppError):
    """No fireplace with that id on the account."""


class IsOff(AppError):
    """The fireplace is off; it ignores this write until it's on."""


@dataclasses.dataclass
class Entry:
    dsn: str
    name: str
    online: bool
    state: object  # pynapoleon FireplaceState
    seq: int = 0  # when the read behind ``state`` started (see _next_seq)


@dataclasses.dataclass
class _Pending:
    """One field's newest write, laid over what the cloud reports."""

    value: object
    until: float
    stale: frozenset  # values a lagging read may still show: before this write, or older writes
    after: int | None = None  # reads that start at or after this seq saw the write; None = in flight
    # ``heat`` only: per heater property, the values it may show while the fireplace is still
    # switching (from before the write, or the write's own). See _switching.
    allowed: dict | None = None


_lock = threading.RLock()
_poll_lock = threading.Lock()
_entries: dict[str, Entry] = {}
_polled_at: float | None = None  # last attempt, ok or not
_error: str | None = None
# dsn -> field -> the newest write to that field
_pending: dict[str, dict[str, _Pending]] = {}
_last_viewer: float | None = None
# dsn -> the newest write's "done" event. Writes to one fireplace reach the cloud in the order
# they were issued: each waits for the one before it (see act), so a slow Low can't land after
# the Off that was planned on top of it and turn heat back on.
_write_tail: dict[str, threading.Event] = {}
# Orders writes and reads: a snapshot only replaces one whose read started earlier.
_seq = itertools.count(1)


def _next_seq() -> int:
    with _lock:
        return next(_seq)


# Owned by the cloud loop thread: pynapoleon Fireplace objects by dsn.
_fps: dict[str, object] = {}
_fps_gen = -1
_not_fireplaces: set[str] = set()


def reset() -> None:
    global _polled_at, _error, _last_viewer, _fps_gen
    with _lock:
        _entries.clear()
        _pending.clear()
        _write_tail.clear()
        _polled_at = _error = _last_viewer = None
    _fps.clear()
    _not_fireplaces.clear()
    _fps_gen = -1


# ── viewers / cadence ──

def note_viewer() -> None:
    """The page asked for state: poll fast for the next ``VIEWER_WINDOW`` seconds."""
    global _last_viewer
    idle = not viewer_active()
    _last_viewer = cloud.clock()
    if idle:
        from . import worker
        worker.poke()


def viewer_active() -> bool:
    return _last_viewer is not None and cloud.clock() - _last_viewer < VIEWER_WINDOW


def poll_interval() -> float:
    return FAST_POLL if viewer_active() else SLOW_POLL


def age() -> float | None:
    return None if _polled_at is None else cloud.clock() - _polled_at


# ── polling ──

def _ayla_errors():
    try:
        from ayla_iot_unofficial.exc import AylaAuthExpiringError, AylaNotAuthedError
    except ImportError:  # pragma: no cover
        return ()
    return (AylaAuthExpiringError, AylaNotAuthedError)


async def _connection(client) -> dict[str, str] | None:
    """``{dsn: "Online"|"Offline"...}`` from the Ayla device list (None if unavailable).

    pynapoleon 0.0.4's ``Fireplace.is_online`` is always None, but the device
    list it reads carries each device's ``connection_status``.
    """
    try:
        ayla = client.ayla_api
        lister = ayla.async_list_devices
    except AttributeError:
        return None
    try:
        devices = await lister()
    except _ayla_errors():
        await ayla.async_refresh_auth()
        devices = await lister()
    return {d.get("dsn"): d.get("connection_status") for d in devices if isinstance(d, dict)}


async def _relist(client) -> None:
    global _fps_gen
    fps = await client.fireplaces()
    _fps.clear()
    for fp in fps:
        _fps[fp.dsn] = fp
    _fps_gen = cloud.generation()


async def _fireplace(client, dsn):
    if _fps_gen != cloud.generation() or dsn not in _fps:
        await _relist(client)
    try:
        return _fps[dsn]
    except KeyError:
        raise NotFound("That fireplace isn't on the Napoleon account") from None


def _online(fp, conn) -> bool:
    if getattr(fp, "is_online", None) is not None:
        return bool(fp.is_online)
    if conn is None:
        return True
    status = conn.get(fp.dsn)
    return status is None or str(status).lower() == "online"


async def _poll(client) -> list[Entry]:
    conn = await _connection(client)
    listed = set(conn or ())
    known = set(_fps) | _not_fireplaces
    if _fps_gen != cloud.generation() or not _fps or (conn is not None and listed - known):
        # fireplaces() lists the account and reads every fireplace.
        await _relist(client)
        if conn is not None:
            _not_fireplaces.clear()
            _not_fireplaces.update(listed - set(_fps))
    else:
        for dsn in list(_fps):
            if conn is not None and dsn not in listed:
                del _fps[dsn]  # removed from the account
                continue
            await _fps[dsn].refresh()
    return [Entry(fp.dsn, fp.name, _online(fp, conn), fp.state) for fp in _fps.values()]


def poll() -> None:
    """Read every fireplace from the cloud into the snapshot."""
    global _polled_at, _error
    with _poll_lock:
        start = _next_seq()
        try:
            entries = cloud.call(_poll)
        except cloud.AuthFailed:
            _set_error(cloud.AUTH_MESSAGE)
            raise
        except cloud.CloudError as exc:
            _set_error(str(exc))
            raise
        with _lock:
            # An action may have read the cloud after this poll started (its
            # write and refresh overlap the poll); keep that newer snapshot.
            fresh = {e.dsn: e for e in entries}
            for dsn in [d for d, e in _entries.items() if d not in fresh and e.seq < start]:
                del _entries[dsn]
            for dsn, e in fresh.items():
                old = _entries.get(dsn)
                if old is None or old.seq < start:
                    e.seq = start
                    _entries[dsn] = e
            _polled_at = cloud.clock()
            _error = None


def _set_error(msg: str) -> None:
    global _polled_at, _error
    with _lock:
        _polled_at = cloud.clock()
        _error = msg


def ensure_fresh(max_age: float) -> None:
    """Poll if the snapshot is older than ``max_age`` (errors land in the snapshot)."""
    a = age()
    if a is not None and a < max_age:
        return
    try:
        poll()
    except (cloud.CloudError, cloud.NotConfigured):
        pass


# ── state shaping ──

def _effective(entry: Entry):
    """The polled state with unexpired pending writes laid over it.

    A pending write only hides a read that still shows a value from *before*
    it: the value before the write, or an earlier write's (the cloud lags a few
    seconds, and an older write can land late). Any other value is a newer
    change made outside this app (the Napoleon app, the remote) and wins at
    once, while the write is in flight too. The write's own value ends it only
    once it has landed and been read back; until then it keeps the field, so a
    late echo of an earlier write can't show. Limit: an outside change *back*
    to one of those older values (say Off, just after Low here) looks like lag
    and stays hidden until the write expires (``PENDING_S`` after it landed).

    The heater mode is several properties, and the fireplace switches them
    one at a time: thermostat to Low can read as Off (set_temperature cleared,
    eco_mode not yet set) or as both. A read where every heater property still
    has its value from before the write or the write's own is the fireplace
    switching, not an outside change, and is hidden while the write is in
    flight. Limit: an outside Off made then looks the same; it shows from the
    first read after the write landed (the reply's own read on). The other side
    of that: the reply's own read can catch the fireplace still cancelling the
    old mode and show Off (or the old mode) for a moment, until the next poll.
    That is accepted rather than hiding outside changes for longer.
    """
    now = cloud.clock()
    state = entry.state
    pend = _pending.get(entry.dsn)
    if not pend:
        return state
    over = {}
    for field, rec in list(pend.items()):
        polled = _get(state, field)
        landed = rec.after is not None and entry.seq >= rec.after
        if now > rec.until:
            del pend[field]
        elif polled == rec.value:
            if landed:
                del pend[field]
        elif polled in rec.stale or (not landed and _switching(state, rec)):
            over.update(_put(field, rec.value))
        else:
            del pend[field]  # changed outside this app: that wins
    return dataclasses.replace(state, **over) if over else state


#: The properties the heater mode is read from.
HEAT_PROPS = ("heater", "eco_mode", "boost_mode", "thermostat_on", "setpoint_c")


def _heat_props(state) -> dict:
    """The heater properties of ``state``, normalised for comparing."""
    thermo = bool(getattr(state, "thermostat_on", None))
    return {"heater": int(state.heater or 0), "eco_mode": bool(state.eco_mode),
            "boost_mode": bool(state.boost_mode), "thermostat_on": thermo,
            "setpoint_c": state.setpoint_c if thermo else None}


def _allowed(before_state, new, prev: "_Pending | None") -> dict:
    """Per heater property: its value before a write to ``heat`` (and before earlier pending
    writes), and the value the write sets."""
    before = _heat_props(before_state)
    after = _heat_props(dataclasses.replace(before_state, **_put("heat", new)))
    allowed = {p: {before[p], after[p]} for p in HEAT_PROPS}
    if prev is not None and prev.allowed:
        for p in HEAT_PROPS:
            allowed[p] |= prev.allowed[p]
    return allowed


def _switching(state, rec: _Pending) -> bool:
    """Is ``state`` the fireplace part-way through the pending heat change (each property
    either not changed yet or already changed), rather than a mode set elsewhere?"""
    if not rec.allowed:
        return False
    props = _heat_props(state)
    return all(props[p] in rec.allowed[p] for p in HEAT_PROPS)


def heat_of(state) -> str:
    """The heater's mode from what the fireplace reports: ``off``, a level, or ``thermo:<°C>``.

    The fireplace keeps one mode on and turns the others off, but for a moment
    after a change two can be set. Then the thermostat wins, then Boost, Low
    (eco), High (heater=2) and Fan only (heater=1).
    """
    if getattr(state, "thermostat_on", None) and state.setpoint_c is not None:
        return f"{THERMO}{state.setpoint_c}"
    if state.boost_mode:
        return "boost"
    if state.eco_mode:
        return "low"
    if state.heater == 2:
        return "high"
    if state.heater == 1:
        return "fan"
    return "off"


def thermo_c(heat) -> int | None:
    """The thermostat's °C in a heat value, else None."""
    return int(heat[len(THERMO):]) if isinstance(heat, str) and heat.startswith(THERMO) else None


def _get(state, field):
    """A state field, or ``heat`` (the mode, from several fields)."""
    return heat_of(state) if field == "heat" else getattr(state, field, None)


def _put(field, value) -> dict:
    """FireplaceState fields that make ``_get(state, field) == value``."""
    if field != "heat":
        return {field: value}
    c = thermo_c(value)
    return {"heater": {"fan": 1, "high": 2}.get(value, 0), "eco_mode": value == "low",
            "boost_mode": value == "boost", "thermostat_on": c is not None, "setpoint_c": c}


def _rgb(v):
    return list(v) if v else None


def model(state, online: bool = True) -> dict:
    """The card's ``_model()`` shape for one fireplace."""
    power = bool(state.power)
    bri = state.ember_bed_brightness or 0
    top = _rgb(state.top_light_rgb)
    fav = state.current_favourite if state.current_favourite in FAVOURITE_IDS else None
    heat = heat_of(state) if power else "off"
    setpoint = thermo_c(heat)
    return {
        "available": bool(online) and state.power is not None,
        "power": power,
        # The heater as one value (the page's pending field): off, fan, low, high, boost or
        # thermo:<°C>. mode/level/setpoint split it up.
        "heat": heat,
        "mode": "off" if heat == "off" else "thermo" if setpoint is not None else "manual",
        "level": heat if heat in HEAT_LEVELS else None,
        "setpoint": setpoint,
        "minT": MIN_T,
        "maxT": MAX_T,
        "stepT": STEP_T,
        "flame_speed": state.flame_speed if state.flame_speed is not None else 3,
        "orange": state.orange_flame if state.orange_flame is not None else 2,
        "yellow": state.yellow_flame if state.yellow_flame is not None else 2,
        "ember_on": power and bri > 0,
        "ember_bri": bri if power else 0,
        "ember_max": EMBER_MAX,
        "ember_rgb": _rgb(state.ember_bed_rgb),
        "top_on": bool(power and top and any(top)),
        "top_rgb": top,
        "favourite": fav,
        "favourites": [{"id": f, "name": n} for f, n in FAVOURITES],
        "ember_cycle": bool(state.ember_bed_cycling),
        "top_cycle": bool(state.top_light_cycling),
    }


def _shape(entry: Entry) -> dict:
    return {"id": entry.dsn, "name": entry.name, "online": entry.online,
            "model": model(_effective(entry), entry.online)}


def fireplaces() -> list[dict]:
    """The snapshot, shaped for the page (no cloud call)."""
    with _lock:
        return [_shape(e) for e in _entries.values()]


def units() -> str:
    """The hub's units, ``metric`` or ``imperial`` (metric if the hub can't say)."""
    try:
        from bdh_sdk import units as hub_units

        return hub_units.system()
    except Exception:  # noqa: BLE001 - an older SDK or no hub: show °C
        return "metric"


def state(max_age: float = FAST_POLL, guest: bool = False) -> dict:
    """``{configured, error, fireplaces, looks, units}``, polling first if the snapshot is stale."""
    if not cloud.configured():
        return {"configured": False, "error": None, "fireplaces": [], "looks": [], "guest": guest,
                "units": units()}
    ensure_fresh(max_age)
    with _lock:
        err = _error
    return {"configured": True, "error": err, "fireplaces": fireplaces(), "looks": looks(guest), "guest": guest,
            "units": units()}


# ── commands ──

def _int(value, lo, hi, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise Invalid(f"{what} must be a whole number")
    value = int(value)
    if not lo <= value <= hi:
        raise Invalid(f"{what} must be {lo}..{hi}")
    return value


def _bool(value, what):
    if not isinstance(value, bool):
        raise Invalid(f"{what} must be true or false")
    return value


def _rgb_value(value, what):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise Invalid(f"{what} must be [r, g, b]")
    return tuple(_int(c, 0, 255, what) for c in value)


def validate(action, value):
    """Check ``value`` for ``action``; returns the normalised value."""
    if action not in ACTIONS:
        raise Invalid(f"Unknown action {action!r}")
    if action in ("power", "top_on", "eco", "boost") or action in FLAGS:
        return _bool(value, action)
    if action == "heater":
        return _int(value, 0, 2, "heater")
    if action == "heat":
        if value not in HEAT_MODES:
            raise Invalid("heat must be one of " + ", ".join(HEAT_MODES))
        return value
    if action == "temp":
        return _int(value, MIN_T, MAX_T, "Target temperature")
    if action in LEVELS:
        return _int(value, *LEVELS[action][2], action)
    if action == "ember_bri":
        return _int(value, 0, EMBER_MAX, "Ember brightness")
    if action in ("ember_rgb", "top_rgb"):
        return _rgb_value(value, action)
    if action == "favourite":
        if value not in FAVOURITE_IDS:
            raise Invalid("Unknown preset")
        return value
    if action == "look":
        found = next((s["look"] for s in looks(True) if s["id"] == value), None) if isinstance(value, str) else None
        if found is None:
            raise Invalid("That preset was deleted")
        return found
    raise Invalid(f"Unknown action {action!r}")  # pragma: no cover


# ── saved looks (your own presets) ──

def _clean_look(look) -> dict:
    """A stored look, checked field by field; raises Invalid."""
    if not isinstance(look, dict):
        raise Invalid("Bad preset")
    out = {
        "flame_speed": _int(look.get("flame_speed"), *FLAME_SPEED, "flame_speed"),
        "orange": _int(look.get("orange"), *FLAME_COLOUR, "orange"),
        "yellow": _int(look.get("yellow"), *FLAME_COLOUR, "yellow"),
        "ember_cycle": _bool(look.get("ember_cycle"), "ember_cycle"),
        "ember_rgb": None if look.get("ember_rgb") is None else list(_rgb_value(look["ember_rgb"], "ember_rgb")),
        "ember_bri": _int(look.get("ember_bri"), 0, EMBER_MAX, "ember_bri"),
        "top_cycle": _bool(look.get("top_cycle"), "top_cycle"),
        "top_rgb": list(_rgb_value(look.get("top_rgb"), "top_rgb")),
    }
    return out


def _stored(key) -> list[dict]:
    """One folder of saved looks, oldest first. Malformed entries are skipped;
    expired guest entries are skipped and dropped from storage."""
    from bdh_sdk.storage import app_state

    guest = key == GUEST_LOOKS_KEY
    cutoff = wall() - GUEST_LOOK_DAYS * 86400
    raw = app_state(APP).get(key) or []
    out = []
    expired = False
    for item in raw:
        try:
            entry = {"id": str(item["id"]), "name": str(item["name"]), "look": _clean_look(item["look"])}
            if guest:
                entry["saved"] = float(item["saved"])
                if entry["saved"] < cutoff:
                    expired = True
                    continue
        except (Invalid, KeyError, TypeError, ValueError):
            log.warning("Skipping a malformed saved look")
            continue
        out.append(entry)
    if expired:
        app_state(APP).set(key, out)
    return out


def prune_guest_looks() -> None:
    """Drop guest presets older than GUEST_LOOK_DAYS (reading the folder does it)."""
    _stored(GUEST_LOOKS_KEY)


def looks(guest: bool = False) -> list[dict]:
    """The presets a visitor sees, each with ``mine`` (they may replace or delete it).

    The house's presets come first; guests see them too, read-only, followed by
    the guest presets (which show when they go, as ``expires``)."""
    house = [{"id": s["id"], "name": s["name"], "look": s["look"], "mine": not guest} for s in _stored(LOOKS_KEY)]
    if not guest:
        return house
    ttl = GUEST_LOOK_DAYS * 86400
    return house + [{"id": s["id"], "name": s["name"], "look": s["look"], "mine": True,
                     "expires": int(s["saved"] + ttl)} for s in _stored(GUEST_LOOKS_KEY)]


def _look_of(state) -> dict:
    m = model(state)
    look = {k: m[k] for k in LOOK_FIELDS}
    look["top_rgb"] = m["top_rgb"] or [0, 0, 0]
    return _clean_look(look)


def save_look(dsn, name, guest: bool = False) -> list[dict]:
    """Save fireplace ``dsn``'s current flame and lights as ``name`` (same name: replaced).

    Guests save into their own folder, where presets go after GUEST_LOOK_DAYS;
    they can't reuse a house preset's name. Returns ``looks(guest)``."""
    import secrets as pysecrets

    from bdh_sdk.storage import app_state

    if not isinstance(name, str) or not name.strip():
        raise Invalid("Give the preset a name")
    name = " ".join(name.split())
    if len(name) > MAX_LOOK_NAME:
        raise Invalid(f"Keep the name to {MAX_LOOK_NAME} characters")
    if name.casefold() in {n.casefold() for _, n in FAVOURITES}:
        raise Invalid("That name is taken by a built-in preset")
    if not isinstance(dsn, str) or not dsn:
        raise Invalid("Missing fireplace id")
    entry = _entry(dsn)
    with _lock:
        state = _effective(entry)
    if not state.power:
        raise IsOff(OFF_MESSAGE)
    look = _look_of(state)
    key = GUEST_LOOKS_KEY if guest else LOOKS_KEY
    if guest and any(s["name"].casefold() == name.casefold() for s in _stored(LOOKS_KEY)):
        raise Invalid("That name is taken by a house preset")
    saved = _stored(key)
    same = next((s for s in saved if s["name"].casefold() == name.casefold()), None)
    if same:
        same.update(name=name, look=look)
        if guest:
            same["saved"] = wall()
    elif len(saved) >= MAX_LOOKS:
        raise Invalid(f"You can save up to {MAX_LOOKS} presets; delete one first")
    else:
        saved.append({"id": pysecrets.token_hex(4), "name": name, "look": look, **({"saved": wall()} if guest else {})})
    app_state(APP).set(key, saved)
    return looks(guest)


def delete_look(look_id, guest: bool = False) -> list[dict]:
    """Delete one of your presets (guests can only delete guest presets)."""
    from bdh_sdk.storage import app_state

    key = GUEST_LOOKS_KEY if guest else LOOKS_KEY
    saved = _stored(key)
    kept = [s for s in saved if s["id"] != look_id]
    if len(kept) == len(saved):
        raise NotFound("That preset was already deleted")
    app_state(APP).set(key, kept)
    return looks(guest)


def plan(state, action, value, reported=None) -> list[tuple[str, object, str, object]]:
    """The pynapoleon calls for ``action``: ``[(setter, arg, state_field, new_value)]``.

    Mirrors hass-napoleon: power is a master switch and the fireplace drops
    other writes while it's off, so "turn something on" actions power it on
    first and plain setting changes are refused until it's on. ``state`` is
    what the page shows (pending writes laid over the cloud); ``reported`` is
    what the cloud last read, which heater Off also clears.
    """
    on = bool(state.power)
    power_on = [] if on else [("set_power", True, "power", True)]

    def need_on():
        if not on:
            raise IsOff(OFF_MESSAGE)

    if action == "power":
        return [("set_power", value, "power", value)]
    if action in ("heat", "heater", "eco", "boost", "temp"):
        cur = heat_of(state) if on else "off"
        if action == "heat":
            want = value
        elif action == "heater":
            want = HEATER_HEAT[value]
        elif action == "temp":
            # A target temperature is the thermostat at that temperature.
            want = f"{THERMO}{value}"
        elif value:
            want = "low" if action == "eco" else "boost"
        else:
            # Turning Eco or Boost off is Off, but only when that's the mode showing.
            want = "off" if cur == ("low" if action == "eco" else "boost") else cur
        return _heat_steps(state, on, cur, want, reported)
    if action in LEVELS:
        need_on()
        field, setter, _ = LEVELS[action]
        return [(setter, value, field, value)]
    if action in FLAGS:
        need_on()
        field, setter = FLAGS[action]
        return [(setter, value, field, value)]
    if action == "ember_bri":
        if value == 0:
            if not on or not state.ember_bed_brightness:
                return []
            return [("set_ember_bed_brightness", 0, "ember_bed_brightness", 0)]
        return power_on + [("set_ember_bed_brightness", value, "ember_bed_brightness", value)]
    if action == "ember_rgb":
        steps = power_on + [("set_ember_bed_rgb", value, "ember_bed_rgb", value)]
        if not state.ember_bed_brightness:
            # Picking a colour for a dark ember bed lights it (like HA's light.turn_on).
            steps.append(("set_ember_bed_brightness", EMBER_MAX, "ember_bed_brightness", EMBER_MAX))
        return steps
    if action == "top_on":
        lit = bool(state.top_light_rgb and any(state.top_light_rgb))
        if not value:
            if not on or not lit:
                return []
            return [("set_top_light_rgb", (0, 0, 0), "top_light_rgb", (0, 0, 0))]
        if lit:
            return power_on
        return power_on + [("set_top_light_rgb", (255, 255, 255), "top_light_rgb", (255, 255, 255))]
    if action == "top_rgb":
        return power_on + [("set_top_light_rgb", value, "top_light_rgb", value)]
    if action == "favourite":
        return power_on + [("apply_favourite", value, "current_favourite", value)]
    if action == "look":
        # Only what differs, so a look that's already showing costs no cloud calls.
        steps = list(power_on)
        for key, field in LOOK_FIELDS.items():
            want = value[key]
            if want is None:
                continue
            have = getattr(state, field, None)
            if key.endswith("_rgb"):
                want, have = tuple(want), (tuple(have) if have is not None else None)
            if have != want:
                steps.append((LOOK_SETTERS[key], want, field, want))
        return steps
    raise Invalid(f"Unknown action {action!r}")  # pragma: no cover


#: How each manual level is written: one property; the fireplace turns the others off.
HEAT_WRITE = {
    "fan": ("set_heater", 1),
    "low": ("set_eco_mode", True),
    "high": ("set_heater", 2),
    "boost": ("set_boost_mode", True),
}
#: A step whose setter takes no argument.
NO_ARG = object()


def _heat_steps(state, on, cur, want, reported=None):
    """Steps to change the heater from mode ``cur`` to ``want`` (all recorded as field ``heat``).

    One property per change; the fireplace turns the other modes off itself
    (the thermostat clears heater, a level clears set_temperature)."""
    if want == cur:
        return []
    if want == "off":
        # Off is the active property back to 0 (each one that's set, if the
        # fireplace reports more than one for a moment). Which ones comes from
        # what the cloud reports, not only from what the page shows: with the
        # thermostat on and a Low still in flight, the page shows Low but the
        # thermostat is what's running. A pending mode is cleared too, in case
        # it landed and hasn't been read yet.
        sources = [s for s in (reported, state) if s is not None]

        def any_set(get):
            return any(get(s) for s in sources)
        steps = []
        if any_set(lambda s: getattr(s, "thermostat_on", None)):
            steps.append(("set_thermostat_off", NO_ARG, "heat", "off"))
        if any_set(lambda s: s.boost_mode):
            steps.append(("set_boost_mode", False, "heat", "off"))
        if any_set(lambda s: s.eco_mode):
            steps.append(("set_eco_mode", False, "heat", "off"))
        if any_set(lambda s: s.heater):
            steps.append(("set_heater", 0, "heat", "off"))
        return steps
    c = thermo_c(want)
    setter, arg = ("set_setpoint_c", c) if c is not None else HEAT_WRITE[want]
    power_on = [] if on else [("set_power", True, "power", True)]
    return power_on + [(setter, arg, "heat", want)]


def _entry(dsn) -> Entry:
    with _lock:
        entry = _entries.get(dsn)
    if entry is None:
        raise NotFound("That fireplace isn't on the Napoleon account")
    return entry


def act(dsn, action, value) -> dict:
    """Run one card action on fireplace ``dsn``; returns its shaped state."""
    value = validate(action, value)
    if not isinstance(dsn, str) or not dsn:
        raise Invalid("Missing fireplace id")
    if not cloud.configured():
        raise cloud.NotConfigured("Napoleon email and password aren't set")
    with _lock:
        known = dsn in _entries
    if not known:
        poll()  # a cloud failure is reported as such, not as "not found"
    entry = _entry(dsn)
    with _lock:
        entry = _entries.get(dsn) or entry
        steps = plan(_effective(entry), action, value, reported=entry.state)
        if not steps:
            return _shape(entry)
        # Record the write as it's issued, in issue order: a slower, older
        # request finishing late can't replace a newer one's record.
        pend = _pending.setdefault(dsn, {})
        mine: dict[str, _Pending] = {}
        in_flight = cloud.clock() + cloud.CALL_TIMEOUT + PENDING_S
        for _, _, field, new in steps:
            # Values a lagging read may still show: the one before this
            # write, and those of earlier writes to the field.
            stale = {_get(entry.state, field)}
            prev = pend.get(field)
            if prev is not None:
                stale |= prev.stale | {prev.value}
            stale.discard(new)
            allowed = _allowed(entry.state, new, prev) if field == "heat" else None
            pend[field] = mine[field] = _Pending(new, in_flight, frozenset(stale), allowed=allowed)
        # Take a place in this fireplace's write queue, in issue order (still under _lock).
        before = _write_tail.get(dsn)
        done = _write_tail[dsn] = threading.Event()

    async def run(client):
        # The place in the queue lasts until the writes have landed, or until the whole call
        # has ended (act's finally) - not one attempt: cloud.call runs this again after
        # signing in again, and that retry must still come before the next write.
        if before is not None and not before.is_set():
            # The write issued before this one hasn't reached the cloud yet; this one was
            # planned on top of it (Off clears a Low in flight), so it must land after it.
            # Bounded: a write that never ends times its own call out.
            await asyncio.to_thread(before.wait, cloud.CALL_TIMEOUT)
        fp = await _fireplace(client, dsn)
        for setter, arg, _, _ in steps:
            call = getattr(fp, setter)
            await (call() if arg is NO_ARG else call(arg))
        done.set()  # landed: the next write may go; the read below can overlap it
        read = _next_seq()  # this read starts after the writes landed
        try:
            return read, await fp.refresh()
        except Exception as exc:  # noqa: BLE001 - the write went through; pending covers it
            log.info("Refresh after write failed: %s", exc)
            return read, None

    try:
        read, new_state = cloud.call(run)
    except BaseException:
        with _lock:
            pend = _pending.get(dsn, {})
            for field, rec in mine.items():
                if pend.get(field) is rec:
                    del pend[field]
        raise
    finally:
        done.set()  # every attempt is over (failed, timed out and cancelled, or done)
    with _lock:
        until = cloud.clock() + PENDING_S
        for rec in mine.values():
            # Superseded records don't matter: a newer write owns the field
            # and already counts this value as stale.
            rec.until, rec.after = until, read
        entry = _entries.get(dsn) or entry
        _entries[dsn] = entry
        if new_state is not None and read > entry.seq:
            entry.state, entry.seq = new_state, read
        return _shape(entry)


def lit() -> list[dict]:
    return [f for f in fireplaces() if f["model"]["power"]]
