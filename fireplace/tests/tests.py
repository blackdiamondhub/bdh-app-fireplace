import asyncio
import dataclasses
import json
import pathlib
import re
import threading
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from pynapoleon import NapoleonAuthError
from pynapoleon.models import FireplaceState

from bdh_sdk import INFO, ON, WARN, secrets
from bdh_sdk import settings as sdk_settings
from bdh_sdk.testing import FakeBroker, assert_plugin_importable
from fireplace import assistant, cloud, homepage, service, worker

ROOT = pathlib.Path(__file__).resolve().parent.parent

LIVING = "AC000W000000001"
DEN = "AC000W000000002"

SETTERS = {
    "set_power": "power",
    "set_flame_speed": "flame_speed",
    "set_orange_flame": "orange_flame",
    "set_yellow_flame": "yellow_flame",
    "set_heater": "heater",
    "set_setpoint_c": "setpoint_c",
    "set_eco_mode": "eco_mode",
    "set_boost_mode": "boost_mode",
    "set_thermostat_off": "setpoint_c",
    "set_ember_bed_rgb": "ember_bed_rgb",
    "set_ember_bed_brightness": "ember_bed_brightness",
    "set_ember_bed_cycling": "ember_bed_cycling",
    "set_top_light_rgb": "top_light_rgb",
    "set_top_light_cycling": "top_light_cycling",
    "apply_favourite": "current_favourite",
}
#: Manual heater modes (Fan only / High heater=1/2, Low eco_mode, Boost boost_mode): exclusive.
HEAT_FIELDS = frozenset({"heater", "eco_mode", "boost_mode"})


def lit_state(**kw):
    base = dict(power=True, flame_speed=3, orange_flame=2, yellow_flame=2, heater=0, setpoint_c=None,
                eco_mode=False, boost_mode=False, ember_bed_rgb=(255, 90, 30), ember_bed_brightness=3,
                ember_bed_cycling=False, top_light_rgb=(0, 0, 0), top_light_cycling=False,
                current_favourite="campfirewarmth")
    base.update(kw)
    # pynapoleon >= 0.0.7: a setpoint is only reported while the thermostat runs.
    base.setdefault("thermostat_on", base["setpoint_c"] is not None)
    return FireplaceState(**base)


class FakeFireplace:
    """A pynapoleon Fireplace: ``cloud`` is what the Napoleon cloud reports."""

    is_online = None

    def __init__(self, dsn, name, **state):
        self.dsn, self.name = dsn, name
        self.cloud = lit_state(**state)
        self.state = dataclasses.replace(self.cloud)
        self.calls = []
        self.lag = False  # writes don't show up in reads yet
        self.refresh_error = None
        # async hook(event, value): after a write lands ("set_heater", 1) and after a read
        # ("refresh", the snapshot) but before it's returned. Lets tests overlap requests.
        self.hook = None

    async def refresh(self):
        if self.refresh_error:
            raise self.refresh_error
        snap = dataclasses.replace(self.cloud)
        if self.hook:
            await self.hook("refresh", snap)
        self.state = snap
        return snap

    def __getattr__(self, name):
        if name not in SETTERS:
            raise AttributeError(name)

        async def setter(*args):
            value = args[0] if args else None  # set_thermostat_off() takes none
            self.calls.append((name, value) if args else (name,))
            if not self.lag:
                setattr(self.cloud, SETTERS[name], value)
                field = SETTERS[name]
                # The fireplace keeps one heater mode: turning one on turns the others off
                # (the levels and the thermostat alike).
                if field == "setpoint_c":
                    self.cloud.thermostat_on = value is not None
                if (field in HEAT_FIELDS and value) or (field == "setpoint_c" and value is not None):
                    for other in HEAT_FIELDS - {field}:
                        setattr(self.cloud, other, 0 if other == "heater" else False)
                    if field != "setpoint_c":
                        self.cloud.setpoint_c, self.cloud.thermostat_on = None, False
            if self.hook:
                await self.hook(name, value)
        return setter


class FakeAyla:
    def __init__(self, client):
        self.client = client
        self.fail_auth = 0

    async def async_list_devices(self):
        if self.fail_auth:
            self.fail_auth -= 1
            raise NapoleonAuthError("token refresh failed")
        return [{"dsn": fp.dsn, "connection_status": self.client.status.get(fp.dsn, "Online")}
                for fp in self.client.fps]

    async def async_refresh_auth(self):
        pass


class FakeClient:
    def __init__(self, fps):
        self.fps = fps
        self.status = {}
        self.lists = 0
        self.closed = False
        self.ayla_api = FakeAyla(self)

    async def fireplaces(self):
        self.lists += 1
        for fp in self.fps:
            await fp.refresh()
        return list(self.fps)

    async def close(self):
        self.closed = True


class Fresh:
    """Signed-in fake account with two fireplaces: the Living Room is on, the Den is off."""

    def setUp(self):
        self.broker = FakeBroker(install=True, app_id="fireplace").start()
        self.addCleanup(self.broker.stop)
        self.broker.settings[("fireplace", "napoleon_email")] = "me@example.com"
        self.broker.secrets[("fireplace", "napoleon_password")] = "pw"
        self.living = FakeFireplace(LIVING, "Living Room")
        self.den = FakeFireplace(DEN, "Den", power=False, top_light_rgb=(255, 255, 255))
        self.client = FakeClient([self.living, self.den])
        self.logins = []
        self.bad_password = False
        self.now = 10_000.0

        async def factory(email, password, europe):
            self.logins.append((email, europe))
            if self.bad_password:
                raise NapoleonAuthError("invalid credentials")
            return self.client

        patch.object(cloud, "client_factory", factory).start()
        patch.object(cloud, "clock", lambda: self.now).start()
        self.addCleanup(patch.stopall)
        cloud.reset()
        service.reset()
        self.addCleanup(service.reset)
        self.addCleanup(cloud.reset)

    def tick(self, seconds):
        self.now += seconds

    def fp(self, dsn=LIVING):
        return next(f for f in service.state(max_age=1e9)["fireplaces"] if f["id"] == dsn)


class CloudTests(Fresh, SimpleTestCase):
    def test_credentials_come_from_app_settings(self):
        self.assertEqual(cloud.credentials(), ("me@example.com", "pw", False))
        self.broker.settings[("fireplace", "napoleon_europe")] = True
        getattr(sdk_settings._store, "clear", lambda: None)()  # the SDK caches settings for 5 s
        self.assertTrue(cloud.credentials()[2])
        service.state()
        self.assertEqual(self.logins, [("me@example.com", True)])

    def test_missing_credentials(self):
        secrets.delete("napoleon_password", app="fireplace")
        self.assertFalse(cloud.configured())
        self.assertEqual(service.state(), {"configured": False, "error": None, "fireplaces": [], "looks": [],
                                           "guest": False, "units": service.units()})
        with self.assertRaises(cloud.NotConfigured):
            service.act(LIVING, "power", False)
        self.assertEqual(self.logins, [])

    def test_one_client_is_shared(self):
        service.state(max_age=0)
        service.state(max_age=0)
        service.act(LIVING, "flame_speed", 4)
        self.assertEqual(len(self.logins), 1)
        # The second poll only re-reads the fireplaces it already has.
        self.assertEqual(self.client.lists, 1)

    def test_wrong_password_is_latched_and_backs_off(self):
        self.bad_password = True
        data = service.state(max_age=0)
        self.assertEqual(data["error"], cloud.AUTH_MESSAGE)
        self.assertEqual(data["fireplaces"], [])
        attempts = [self.now]
        # Poll every 5 s for an hour: sign-ins back off 60, 120, 240, 480, 900, 900...
        for _ in range(720):
            self.tick(5)
            n = len(self.logins)
            self.assertEqual(service.state(max_age=0)["error"], cloud.AUTH_MESSAGE)
            if len(self.logins) > n:
                attempts.append(self.now)
        gaps = [round(b - a) for a, b in zip(attempts, attempts[1:])]
        self.assertEqual(gaps[:6], [60, 120, 240, 480, 900, 900])
        self.assertTrue(all(g >= 60 for g in gaps))

    def test_fixed_password_signs_in_right_away(self):
        self.bad_password = True
        service.state(max_age=0)
        self.bad_password = False
        secrets.set("napoleon_password", "new", app="fireplace")
        data = service.state(max_age=0)
        self.assertIsNone(data["error"])
        self.assertEqual(len(data["fireplaces"]), 2)

    def test_rejected_session_signs_in_again_but_not_too_often(self):
        service.state(max_age=0)
        self.tick(61)
        self.client.ayla_api.fail_auth = 1
        self.assertIsNone(service.state(max_age=0)["error"])
        self.assertEqual(len(self.logins), 2)
        # Within a minute of the last sign-in: report it, don't sign in again.
        self.tick(5)
        self.client.ayla_api.fail_auth = 1
        self.assertEqual(service.state(max_age=0)["error"], cloud.UNREACHABLE_MESSAGE)
        self.assertEqual(len(self.logins), 2)

    def test_cloud_errors_keep_the_last_snapshot(self):
        service.state(max_age=0)
        self.living.refresh_error = OSError("boom")
        data = service.state(max_age=0)
        self.assertEqual(data["error"], cloud.UNREACHABLE_MESSAGE)
        self.assertEqual(len(data["fireplaces"]), 2)


class StateTests(Fresh, SimpleTestCase):
    def test_state_shape(self):
        data = service.state()
        self.assertEqual(data["configured"], True)
        self.assertIsNone(data["error"])
        self.assertEqual([(f["id"], f["name"], f["online"]) for f in data["fireplaces"]],
                         [(LIVING, "Living Room", True), (DEN, "Den", True)])
        m = data["fireplaces"][0]["model"]
        self.assertEqual(m["available"], True)
        self.assertEqual((m["power"], m["flame_speed"], m["orange"], m["yellow"]), (True, 3, 2, 2))
        self.assertEqual((m["heat"], m["mode"], m["level"], m["setpoint"]), ("off", "off", None, None))
        self.assertEqual((m["minT"], m["maxT"], m["stepT"]), (18, 27, 1))
        self.assertEqual((m["ember_on"], m["ember_bri"], m["ember_max"], m["ember_rgb"]),
                         (True, 3, 4, [255, 90, 30]))
        self.assertEqual((m["top_on"], m["top_rgb"]), (False, [0, 0, 0]))
        self.assertEqual(m["favourite"], "campfirewarmth")
        self.assertEqual([f["id"] for f in m["favourites"]],
                         ["partytime", "campfirewarmth", "summerday", "glowingsunset"])
        json.dumps(data)

    def test_off_fireplace_shows_its_lights_off(self):
        m = self.fp(DEN)["model"]
        self.assertEqual((m["power"], m["heat"], m["ember_on"], m["ember_bri"], m["top_on"]),
                         (False, "off", False, 0, False))

    def test_heater_mode_comes_from_the_reported_properties(self):
        """Fan only heater=1, Low eco_mode, High heater=2, Boost boost_mode, Thermostat
        set_temperature > 0 (recorded live). If the fireplace reports more than one for a moment,
        the thermostat wins, then Boost, Low, High, Fan only."""
        cases = [
            ({}, "off", "off", None, None),
            ({"heater": 1}, "fan", "manual", "fan", None),
            ({"eco_mode": True}, "low", "manual", "low", None),
            ({"heater": 2}, "high", "manual", "high", None),
            ({"boost_mode": True}, "boost", "manual", "boost", None),
            ({"setpoint_c": 18}, "thermo:18", "thermo", None, 18),
            ({"setpoint_c": 27}, "thermo:27", "thermo", None, 27),
            # Precedence while two are set:
            ({"setpoint_c": 21, "boost_mode": True, "eco_mode": True, "heater": 2}, "thermo:21", "thermo", None, 21),
            ({"boost_mode": True, "eco_mode": True, "heater": 2}, "boost", "manual", "boost", None),
            ({"eco_mode": True, "heater": 2}, "low", "manual", "low", None),
            ({"eco_mode": True, "heater": 1}, "low", "manual", "low", None),
            ({"heater": 2, "power": False}, "off", "off", None, None),
            ({"setpoint_c": 21, "power": False}, "off", "off", None, None),
            # A setpoint without the thermostat on (an older pynapoleon) is not the thermostat.
            ({"setpoint_c": 21, "thermostat_on": False, "heater": 1}, "fan", "manual", "fan", None),
        ]
        for fields, heat, mode, level, setpoint in cases:
            with self.subTest(**fields):
                m = service.model(lit_state(**fields))
                self.assertEqual((m["heat"], m["mode"], m["level"], m["setpoint"]), (heat, mode, level, setpoint))
                for gone in ("heater", "eco", "boost"):
                    self.assertNotIn(gone, m)

    def test_unknown_favourite_and_missing_values(self):
        m = service.model(FireplaceState(power=True, current_favourite="custom3"))
        self.assertIsNone(m["favourite"])
        self.assertEqual((m["flame_speed"], m["ember_rgb"], m["setpoint"]), (3, None, None))
        self.assertFalse(service.model(FireplaceState())["available"])

    def test_offline_fireplace_is_unavailable(self):
        self.client.status[DEN] = "Offline"
        den = self.fp(DEN)
        self.assertFalse(den["online"])
        self.assertFalse(den["model"]["available"])

    def test_zero_fireplaces(self):
        self.client.fps.clear()
        self.assertEqual(service.state(), {"configured": True, "error": None, "fireplaces": [], "looks": [],
                                           "guest": False, "units": service.units()})
        self.assertIsNone(homepage.status())
        self.assertEqual(homepage.shortcuts(), [])

    def test_new_fireplace_on_the_account_is_picked_up(self):
        service.state()
        self.client.fps.append(FakeFireplace("AC000W000000003", "Patio"))
        self.tick(30)
        self.assertEqual(len(service.state()["fireplaces"]), 3)
        self.assertEqual(self.client.lists, 2)

    def test_poll_cadence_follows_viewers(self):
        self.assertEqual(service.poll_interval(), service.SLOW_POLL)
        service.note_viewer()
        self.assertEqual(service.poll_interval(), service.FAST_POLL)
        self.tick(service.VIEWER_WINDOW + 1)
        self.assertEqual(service.poll_interval(), service.SLOW_POLL)


class ActionTests(Fresh, SimpleTestCase):
    def setUp(self):
        super().setUp()
        service.state()

    def act(self, action, value, fp=None):
        fp = fp or self.living
        fp.calls.clear()
        service.act(fp.dsn, action, value)
        return fp.calls

    def test_every_action_calls_pynapoleon(self):
        cases = [
            ("heater", 2, [("set_heater", 2)]),
            # Low is eco_mode, never heater=1 (that's Fan only: bdh-app-fireplace#10).
            ("heater", 1, [("set_eco_mode", True)]),
            ("heater", 0, [("set_eco_mode", False)]),
            ("temp", 23, [("set_setpoint_c", 23)]),
            ("temp", 27, [("set_setpoint_c", 27)]),
            ("heat", "off", [("set_thermostat_off",)]),
            ("flame_speed", 5, [("set_flame_speed", 5)]),
            ("orange", 0, [("set_orange_flame", 0)]),
            ("yellow", 4, [("set_yellow_flame", 4)]),
            ("ember_bri", 1, [("set_ember_bed_brightness", 1)]),
            ("ember_rgb", [10, 20, 30], [("set_ember_bed_rgb", (10, 20, 30))]),
            ("top_rgb", [0, 200, 255], [("set_top_light_rgb", (0, 200, 255))]),
            ("top_on", False, [("set_top_light_rgb", (0, 0, 0))]),
            ("top_on", False, []),
            ("top_on", True, [("set_top_light_rgb", (255, 255, 255))]),
            ("eco", True, [("set_eco_mode", True)]),
            ("boost", True, [("set_boost_mode", True)]),
            ("eco", False, []),  # Boost is showing, not Low
            ("heater", 0, [("set_boost_mode", False)]),
            ("ember_cycle", True, [("set_ember_bed_cycling", True)]),
            ("top_cycle", True, [("set_top_light_cycling", True)]),
            ("favourite", "summerday", [("apply_favourite", "summerday")]),
            ("power", False, [("set_power", False)]),
            ("power", True, [("set_power", True)]),
        ]
        for action, value, calls in cases:
            with self.subTest(action=action, value=value):
                self.assertEqual(self.act(action, value), calls)

    def test_each_heat_mode_writes_one_property_and_shows_what_is_reported(self):
        """Fan only heater=1, Low eco_mode=1, High heater=2, Boost boost_mode=1, Thermostat
        set_temperature (via set_setpoint_c), from every other mode. Only the chosen property
        is written; the fireplace turns the others off (bdh-app-fireplace#10, recorded live)."""
        writes = {
            "fan": ("set_heater", 1), "low": ("set_eco_mode", True), "high": ("set_heater", 2),
            "boost": ("set_boost_mode", True),
        }
        modes = list(writes) + ["thermo:18", "thermo:27"]
        for start in ["off"] + modes:
            for want in modes:
                if want == start:
                    continue
                with self.subTest(start=start, want=want):
                    self.living.cloud = lit_state()
                    self.tick(service.PENDING_S + 1)
                    service.state(max_age=0)
                    if start != "off":
                        self.act(*(("temp", service.thermo_c(start)) if start.startswith("thermo") else ("heat", start)))
                    c = service.thermo_c(want)
                    calls = self.act("temp", c) if c else self.act("heat", want)
                    self.assertEqual(calls, [("set_setpoint_c", c) if c else writes[want]])
                    # What the fireplace reports now, read fresh after the pending window:
                    self.tick(service.PENDING_S + 1)
                    m = service.state(max_age=0)["fireplaces"][0]["model"]
                    self.assertEqual(m["heat"], want)
                    self.assertEqual(m["setpoint"], c)

    def test_off_sets_the_active_property_back_to_zero(self):
        for mode, call in (("fan", ("set_heater", 0)), ("low", ("set_eco_mode", False)),
                           ("high", ("set_heater", 0)), ("boost", ("set_boost_mode", False))):
            with self.subTest(mode=mode):
                self.act("heat", mode)
                self.assertEqual(self.act("heat", "off"), [call])
        self.act("temp", 20)
        self.assertEqual(self.act("heat", "off"), [("set_thermostat_off",)])
        self.assertEqual((self.living.cloud.setpoint_c, self.living.cloud.thermostat_on), (None, False))
        # Two reported at once for a moment: each goes back to 0.
        self.living.cloud = lit_state(heater=2, eco_mode=True)
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        self.assertEqual(self.act("heat", "off"), [("set_eco_mode", False), ("set_heater", 0)])

    def test_off_clears_what_the_fireplace_reports_not_only_the_pending_mode(self):
        """Thermostat on, Low sent but not read back yet: the page shows Low, the fireplace still
        runs the thermostat. Off must turn the thermostat off (and Low, in case it landed)."""
        self.act("temp", 20)
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        self.living.lag = True  # writes don't show up in reads yet
        self.act("heat", "low")
        self.assertEqual(self.fp()["model"]["heat"], "low")
        self.assertEqual(self.act("heat", "off"), [("set_thermostat_off",), ("set_eco_mode", False)])

    def test_off_after_a_failed_switch_clears_what_is_running(self):
        self.act("temp", 20)
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)

        async def boom(value):
            raise OSError("cloud said no")
        self.living.set_eco_mode = boom
        with self.assertRaises(cloud.CloudError):
            service.act(LIVING, "heat", "low")
        del self.living.set_eco_mode
        self.assertEqual(self.fp()["model"]["heat"], "thermo:20")
        self.assertEqual(self.act("heat", "off"), [("set_thermostat_off",)])

    def test_units_follow_the_hub(self):
        from unittest import mock

        for system in ("metric", "imperial"):
            with self.subTest(system=system), mock.patch("bdh_sdk.units.system", return_value=system):
                self.assertEqual(service.state()["units"], system)
        with mock.patch("bdh_sdk.units.system", side_effect=RuntimeError("no hub")):
            self.assertEqual(service.units(), "metric")

    def test_result_is_the_shaped_fireplace(self):
        fp = service.act(LIVING, "flame_speed", 5)
        self.assertEqual((fp["id"], fp["model"]["flame_speed"]), (LIVING, 5))

    def test_no_op_writes_are_skipped(self):
        self.assertEqual(self.act("heater", 0), [])
        self.assertEqual(self.act("heat", "off"), [])
        self.act("temp", 21)
        self.assertEqual(self.act("temp", 21), [])
        self.assertEqual(self.act("heat", "low"), [("set_eco_mode", True)])
        self.assertEqual(self.act("heat", "low"), [])
        self.assertEqual(self.act("top_on", False), [])

    def test_turning_something_on_powers_the_fireplace_first(self):
        self.assertEqual(self.act("heater", 1, self.den), [("set_power", True), ("set_eco_mode", True)])
        self.den.cloud.power = False
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        self.assertEqual(self.act("favourite", "partytime", self.den),
                         [("set_power", True), ("apply_favourite", "partytime")])

    def test_colour_for_a_dark_ember_bed_lights_it(self):
        self.living.cloud.ember_bed_brightness = 0
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        self.assertEqual(self.act("ember_rgb", [1, 2, 3]),
                         [("set_ember_bed_rgb", (1, 2, 3)), ("set_ember_bed_brightness", service.EMBER_MAX)])

    def test_settings_need_the_fireplace_on(self):
        for action, value in (("flame_speed", 4), ("ember_cycle", True)):
            with self.subTest(action=action):
                with self.assertRaises(service.IsOff):
                    service.act(DEN, action, value)
        self.assertEqual(self.den.calls, [])
        # Turning things off on an off fireplace is a no-op, not an error.
        self.assertEqual(self.act("heater", 0, self.den), [])
        self.assertEqual(self.act("heat", "off", self.den), [])
        self.assertEqual(self.act("ember_bri", 0, self.den), [])
        self.assertEqual(self.act("top_on", False, self.den), [])

    def test_validation(self):
        bad = [
            ("power", "yes"), ("power", 1), ("heater", 3), ("heater", -1), ("temp", 17), ("temp", 28), ("temp", 0),
            ("heat", "eco"), ("heat", "on"), ("heat", 1), ("heat", None), ("heat", "thermo:21"),
            ("temp", 21.5), ("temp", "22"), ("flame_speed", 0), ("flame_speed", 6), ("flame_speed", True),
            ("orange", 5), ("yellow", -1), ("ember_bri", 5), ("ember_rgb", [1, 2]), ("ember_rgb", [0, 0, 256]),
            ("ember_rgb", [0, -1, 0]), ("top_rgb", "red"), ("top_rgb", None), ("favourite", "disco"),
            ("eco", None), ("nope", 1), (None, None),
        ]
        for action, value in bad:
            with self.subTest(action=action, value=value):
                with self.assertRaises(service.Invalid):
                    service.act(LIVING, action, value)
        self.assertEqual(self.living.calls, [])
        with self.assertRaises(service.Invalid):
            service.act("", "power", True)

    def test_unknown_fireplace(self):
        with self.assertRaises(service.NotFound):
            service.act("AC000W999999999", "power", True)

    def test_pending_window_hides_stale_polls(self):
        self.living.lag = True
        self.assertEqual(service.act(LIVING, "flame_speed", 5)["model"]["flame_speed"], 5)
        self.tick(5)
        service.state(max_age=0)
        self.assertEqual(self.fp()["model"]["flame_speed"], 5)
        # The write never landed: after the window the cloud's value wins.
        self.tick(service.PENDING_S)
        service.state(max_age=0)
        self.assertEqual(self.fp()["model"]["flame_speed"], 3)

    def test_pending_clears_once_the_cloud_agrees(self):
        service.act(LIVING, "orange", 4)
        self.assertEqual(self.fp()["model"]["orange"], 4)
        self.living.cloud.orange_flame = 1  # changed on the remote afterwards
        self.tick(1)
        service.state(max_age=0)
        self.assertEqual(self.fp()["model"]["orange"], 1)

    def test_failed_refresh_after_a_write_still_succeeds(self):
        self.living.refresh_error = OSError("boom")
        fp = service.act(LIVING, "flame_speed", 1)
        self.assertEqual(fp["model"]["flame_speed"], 1)

    def test_pynapoleon_value_errors_are_invalid(self):
        async def bad(value):
            raise ValueError("flame speed must be 1..5")
        self.living.set_flame_speed = bad
        with self.assertRaises(cloud.Invalid):
            service.act(LIVING, "flame_speed", 2)


class LookTests(Fresh, SimpleTestCase):
    """Your own presets: the flame and lights, saved and re-applied, never the heater."""

    def setUp(self):
        super().setUp()
        service.state()
        self.living.cloud = lit_state(flame_speed=5, orange_flame=4, yellow_flame=1, heater=2, setpoint_c=23,
                                      eco_mode=True, ember_bed_rgb=(0, 200, 255), ember_bed_brightness=2,
                                      top_light_rgb=(255, 0, 128), top_light_cycling=True)
        service.state(max_age=0)

    def apply(self, name, fp=None):
        fp = fp or self.living
        look = next(s for s in service.looks(guest=True) if s["name"] == name)
        fp.calls.clear()
        service.act(fp.dsn, "look", look["id"])
        return fp.calls

    def test_save_keeps_the_flame_and_lights_but_not_the_heater(self):
        saved = service.save_look(LIVING, "  Cozy   blue ")
        self.assertEqual([s["name"] for s in saved], ["Cozy blue"])
        self.assertEqual(saved[0]["look"], {
            "flame_speed": 5, "orange": 4, "yellow": 1, "ember_cycle": False, "ember_rgb": [0, 200, 255],
            "ember_bri": 2, "top_cycle": True, "top_rgb": [255, 0, 128]})
        self.assertEqual(service.state()["looks"], saved)  # every screen gets them with the state

    def test_applying_sets_only_what_differs_and_never_the_heater(self):
        service.save_look(LIVING, "Cozy")
        self.living.cloud = lit_state(setpoint_c=19, flame_speed=5, ember_bed_cycling=True)
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        self.assertEqual(self.apply("Cozy"), [
            ("set_orange_flame", 4), ("set_yellow_flame", 1), ("set_ember_bed_cycling", False),
            ("set_ember_bed_rgb", (0, 200, 255)), ("set_ember_bed_brightness", 2),
            ("set_top_light_cycling", True), ("set_top_light_rgb", (255, 0, 128))])
        m = self.fp()["model"]
        self.assertEqual((m["heat"], m["setpoint"], m["orange"], m["top_rgb"]), ("thermo:19", 19, 4, [255, 0, 128]))
        self.assertEqual(self.apply("Cozy"), [])  # already showing: no cloud calls

    def test_applying_to_an_off_fireplace_turns_it_on_first(self):
        service.save_look(LIVING, "Cozy")
        calls = self.apply("Cozy", self.den)
        self.assertEqual(calls[0], ("set_power", True))
        self.assertFalse({"set_heater", "set_eco_mode", "set_boost_mode", "set_setpoint_c"} & {c[0] for c in calls})

    def test_a_dark_top_light_is_saved_as_off(self):
        self.living.cloud.top_light_rgb = None
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        self.assertEqual(service.save_look(LIVING, "Dim")[0]["look"]["top_rgb"], [0, 0, 0])

    def test_same_name_replaces_and_there_is_a_limit(self):
        first = service.save_look(LIVING, "Cozy")[0]
        self.living.cloud.flame_speed = 1
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        again = service.save_look(LIVING, "COZY")
        self.assertEqual([(s["id"], s["name"], s["look"]["flame_speed"]) for s in again], [(first["id"], "COZY", 1)])
        for n in range(service.MAX_LOOKS - 1):
            service.save_look(LIVING, f"Look {n}")
        with self.assertRaises(service.Invalid):
            service.save_look(LIVING, "One too many")
        service.save_look(LIVING, "Look 0")  # replacing still works when full

    def test_save_rules(self):
        for name in ("", "   ", None, 5, "x" * (service.MAX_LOOK_NAME + 1), "party time"):
            with self.subTest(name=name), self.assertRaises(service.Invalid):
                service.save_look(LIVING, name)
        with self.assertRaises(service.IsOff):
            service.save_look(DEN, "Off")
        with self.assertRaises(service.NotFound):
            service.save_look("AC000W999999999", "Gone")
        self.assertEqual(service.looks(), [])

    def test_delete(self):
        look = service.save_look(LIVING, "Cozy")[0]
        self.assertEqual(service.delete_look(look["id"]), [])
        with self.assertRaises(service.NotFound):
            service.delete_look(look["id"])
        with self.assertRaises(service.Invalid):
            service.act(LIVING, "look", look["id"])  # deleted on another screen meanwhile

    def test_malformed_stored_looks_are_skipped(self):
        service.save_look(LIVING, "Cozy")
        self.broker.state[("fireplace", service.LOOKS_KEY)].append({"id": "x", "name": "Bad", "look": {"flame_speed": 9}})
        self.assertEqual([s["name"] for s in service.looks()], ["Cozy"])
        with self.assertRaises(service.Invalid):
            service.act(LIVING, "look", "x")

    def test_guests_save_apart_and_see_the_house_presets_read_only(self):
        house = service.save_look(LIVING, "Cozy")[0]
        self.assertTrue(house["mine"])
        saved = service.save_look(LIVING, "Ours", guest=True)
        self.assertEqual([(s["name"], s["mine"]) for s in saved], [("Cozy", False), ("Ours", True)])
        self.assertEqual(saved[1]["expires"], int(service.wall()) + service.GUEST_LOOK_DAYS * 86400)
        self.assertEqual(len(self.broker.state[("fireplace", service.GUEST_LOOKS_KEY)]), 1)
        self.assertEqual([s["name"] for s in service.looks()], ["Cozy"])  # admins don't see them
        self.assertEqual(service.state(guest=True)["looks"], saved)
        self.assertTrue(service.state(guest=True)["guest"])
        with self.assertRaises(service.Invalid):
            service.save_look(LIVING, "cozy", guest=True)  # a house name
        with self.assertRaises(service.NotFound):
            service.delete_look(house["id"], guest=True)  # guests can't delete house presets
        with self.assertRaises(service.NotFound):
            service.delete_look(saved[1]["id"])  # nor admins guest ones (they expire)
        self.assertEqual(self.apply("Ours", self.den)[0], ("set_power", True))  # any screen can use them
        self.assertEqual(service.delete_look(saved[1]["id"], guest=True), service.looks(True)[:1])

    def test_guest_presets_go_after_two_weeks(self):
        now = [1_800_000_000.0]
        with patch.object(service, "wall", lambda: now[0]):
            old = service.save_look(LIVING, "Old", guest=True)[-1]
            now[0] += 86400
            service.save_look(LIVING, "Newer", guest=True)
            now[0] += service.GUEST_LOOK_DAYS * 86400 - 86400 + 1
            self.assertEqual([s["name"] for s in service.looks(True)], ["Newer"])
            with self.assertRaises(service.Invalid):
                service.act(LIVING, "look", old["id"])
            now[0] += 86400
            service.prune_guest_looks()
            self.assertEqual(self.broker.state[("fireplace", service.GUEST_LOOKS_KEY)], [])

    def test_resaving_a_guest_preset_keeps_it_longer(self):
        now = [1_800_000_000.0]
        with patch.object(service, "wall", lambda: now[0]):
            first = service.save_look(LIVING, "Ours", guest=True)[0]
            now[0] += 10 * 86400
            again = service.save_look(LIVING, "Ours", guest=True)[0]
            self.assertEqual((again["id"], again["expires"]), (first["id"], first["expires"] + 10 * 86400))

    def test_the_worker_prunes_guest_presets_hourly(self):
        with patch.object(service, "prune_guest_looks") as prune, patch.object(worker, "_pruned_at", None):
            worker.prune()
            worker.prune()
            self.tick(worker.PRUNE_EVERY)
            worker.prune()
        self.assertEqual(prune.call_count, 2)


class HomepageTests(Fresh, TestCase):
    def test_status(self):
        s = homepage.status()
        self.assertEqual((s.text, s.level), ("1 of 2 fireplaces on", ON))
        self.living.cloud.power = False
        self.tick(service.SLOW_POLL + 61)
        s = homepage.status()
        self.assertEqual((s.text, s.level), ("Fireplaces off", INFO))

    def test_status_for_one_fireplace(self):
        self.client.fps.remove(self.den)
        self.assertEqual(homepage.status().text, "Fireplace on")
        self.living.cloud.power = False
        self.tick(service.SLOW_POLL + 61)
        self.assertEqual(homepage.status().text, "Fireplace off")

    def test_status_when_not_set_up_or_failing(self):
        self.bad_password = True
        self.assertEqual((homepage.status().text, homepage.status().level), (cloud.AUTH_MESSAGE, WARN))
        secrets.delete("napoleon_password", app="fireplace")
        self.assertEqual((homepage.status().text, homepage.status().level), ("Not set up", WARN))
        self.assertEqual(homepage.shortcuts(), [])

    def test_fireplaces_off_offered_only_while_one_is_lit(self):
        self.assertEqual([(s.id, s.title) for s in homepage.shortcuts()], [("fireplaces_off", "Fireplaces off")])
        self.living.cloud.power = False
        self.tick(service.SLOW_POLL + 61)
        self.assertEqual(homepage.shortcuts(), [])

    def test_single_fireplace_shortcut_title(self):
        self.client.fps.remove(self.den)
        self.assertEqual([s.title for s in homepage.shortcuts()], ["Fireplace off"])

    def test_fireplaces_off_only_touches_lit_fireplaces(self):
        self.assertIsNone(homepage.run_shortcut("fireplaces_off"))
        self.assertEqual(self.living.calls, [("set_power", False)])
        self.assertEqual(self.den.calls, [])
        self.assertEqual(homepage.run_shortcut("fireplaces_off"), "Fireplaces are already off")

    def test_unknown_shortcut(self):
        with self.assertRaises(ValueError):
            homepage.run_shortcut("scene-movie")


class ViewTests(Fresh, TestCase):
    def post(self, body, client=None):
        return (client or self.client_).post(reverse("fireplace_act"), body if isinstance(body, str) else
                                             json.dumps(body), content_type="application/json")

    def setUp(self):
        super().setUp()
        self.client_ = Client()

    def test_index(self):
        r = self.client_.get(reverse("fireplace_index"))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        for needle in ("fp-page", "fireplace/flames.js", "fireplace/fireplace.js", reverse("fireplace_state"),
                       reverse("fireplace_act")):
            self.assertIn(needle, html)

    def test_state(self):
        r = self.client_.get(reverse("fireplace_state"))
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual([f["name"] for f in data["fireplaces"]], ["Living Room", "Den"])
        self.assertTrue(service.viewer_active())

    def test_act(self):
        r = self.post({"id": LIVING, "action": "flame_speed", "value": 4})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["fireplace"]["model"]["flame_speed"], 4)
        self.assertEqual(self.living.calls, [("set_flame_speed", 4)])

    def test_act_errors(self):
        service.state()
        cases = [
            ("not json", 400),
            ([1, 2], 400),
            ({"id": LIVING, "action": "flame_speed", "value": 9}, 400),
            ({"id": "AC000W999999999", "action": "power", "value": True}, 404),
            ({"id": DEN, "action": "flame_speed", "value": 2}, 409),
        ]
        for body, code in cases:
            with self.subTest(body=body):
                r = self.post(body)
                self.assertEqual(r.status_code, code)
                self.assertIn("error", r.json())

    def test_act_auth_error(self):
        self.bad_password = True
        r = self.post({"id": LIVING, "action": "power", "value": False})
        self.assertEqual((r.status_code, r.json()["error"]), (502, cloud.AUTH_MESSAGE))

    def test_act_not_configured(self):
        secrets.delete("napoleon_password", app="fireplace")
        r = self.post({"id": LIVING, "action": "power", "value": False})
        self.assertEqual(r.status_code, 409)

    def test_act_needs_csrf_and_post(self):
        r = self.post({"id": LIVING, "action": "power", "value": False}, Client(enforce_csrf_checks=True))
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client_.get(reverse("fireplace_act")).status_code, 405)
        self.assertEqual(self.living.calls, [])

    def test_looks(self):
        service.state()
        url = reverse("fireplace_looks")
        post = lambda body, c=None: (c or self.client_).post(url, json.dumps(body), content_type="application/json")
        r = post({"op": "save", "id": LIVING, "name": "Cozy"})
        self.assertEqual(r.status_code, 200)
        look = r.json()["looks"][0]
        self.assertEqual(look["name"], "Cozy")
        self.assertEqual(self.client_.get(reverse("fireplace_state")).json()["looks"], [look])
        r = self.post({"id": DEN, "action": "look", "value": look["id"]})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["fireplace"]["model"]["power"])
        for body, code in (({"op": "save", "id": DEN, "name": ""}, 400), ({"op": "nope"}, 400),
                           ({"op": "delete", "look": "missing"}, 404)):
            with self.subTest(body=body):
                self.assertEqual(post(body).status_code, code)
        self.assertEqual(post({"op": "delete", "look": look["id"]}, Client(enforce_csrf_checks=True)).status_code, 403)
        self.assertEqual(post({"op": "delete", "look": look["id"]}).json(), {"looks": []})
        self.assertEqual(self.client_.get(url).status_code, 405)

    def test_admins_save_house_presets_and_everyone_else_guest_ones(self):
        service.state()
        url = reverse("fireplace_looks")
        post = lambda body: self.client_.post(url, json.dumps(body), content_type="application/json")
        self.assertIn("expires", post({"op": "save", "id": LIVING, "name": "Guest"}).json()["looks"][0])
        with patch("fireplace.views._is_guest", return_value=False):
            looks = post({"op": "save", "id": LIVING, "name": "House"}).json()["looks"]
            self.assertEqual([(s["name"], s["mine"]) for s in looks], [("House", True)])
            self.assertFalse(self.client_.get(reverse("fireplace_state")).json()["guest"])
        state = self.client_.get(reverse("fireplace_state")).json()
        self.assertEqual(([s["name"] for s in state["looks"]], state["guest"]), (["House", "Guest"], True))

    def test_who_counts_as_a_guest(self):
        from types import SimpleNamespace as NS

        from fireplace.views import _is_guest
        staff, plain = NS(is_staff=True), NS(is_staff=False)
        self.assertTrue(_is_guest(NS()))  # no identity at all
        self.assertTrue(_is_guest(NS(bdh_mode="guest", user=plain)))
        self.assertFalse(_is_guest(NS(bdh_mode="admin", user=plain)))
        self.assertFalse(_is_guest(NS(bdh_mode="guest", user=staff)))


class WorkerTests(Fresh, SimpleTestCase):
    def test_should_start(self):
        self.assertFalse(worker.should_start(["manage.py", "test"]))
        self.assertTrue(worker.should_start(["/usr/lib/python3/site-packages/bdh_sdk/runtime/__main__.py"]))
        with patch.dict("os.environ", {"BDH_FIREPLACE_WORKER": "0"}):
            self.assertFalse(worker.should_start(["/x/bdh_sdk/runtime/__main__.py"]))

    def test_tick_polls_when_due(self):
        worker.tick()
        self.assertEqual(len(self.logins), 1)
        polled = self.client.lists
        self.living.cloud.power = False
        self.tick(60)
        worker.tick()  # nobody watching: slow cadence, not due yet
        self.assertTrue(self.fp()["model"]["power"])
        service.note_viewer()
        self.tick(service.FAST_POLL)
        worker.tick()
        self.assertFalse(self.fp()["model"]["power"])
        self.assertEqual(self.client.lists, polled)

    def test_tick_does_nothing_until_configured(self):
        secrets.delete("napoleon_password", app="fireplace")
        worker.tick()
        self.assertEqual(self.logins, [])

    def test_tick_swallows_errors(self):
        self.bad_password = True
        worker.tick()
        self.assertEqual(service.state(max_age=1e9)["error"], cloud.AUTH_MESSAGE)


class PluginTests(SimpleTestCase):
    def test_plugin_importable(self):
        assert_plugin_importable("fireplace.plugin")

    def test_manifest(self):
        from fireplace.plugin import spec
        self.assertEqual((spec.network, spec.lifecycle), ("outbound", "always"))
        self.assertEqual([s.key for s in spec.settings], ["napoleon_email", "napoleon_password", "napoleon_europe"])
        self.assertLessEqual(spec.memory_mb, 128)
        self.assertEqual([t.title for t in spec.tiles], ["Fireplace"])
        self.assertTrue((ROOT / "static" / spec.tiles[0].icon).exists())
        self.assertTrue((ROOT / "static" / spec.tiles[0].icon_on).exists())
        self.assertIn("<animate", (ROOT / "static" / spec.tiles[0].icon_on).read_text())
        self.assertNotIn("<animate", (ROOT / "static" / spec.tiles[0].icon).read_text())
        self.assertEqual(reverse("fireplace_state"), "/fireplace/api/state/")


class HubFrameLayoutTests(SimpleTestCase):
    """The hub shows apps in a full-height frame with no navbar inside it."""

    def test_no_navbar_offsets(self):
        for path in list(ROOT.glob("templates/**/*.html")) + list(ROOT.glob("static/**/*.css")):
            text = path.read_text(encoding="utf-8").replace(" ", "")
            for bad in ("top:62px", "top:64px", "118px", "100vh-6", ".navbar"):
                self.assertNotIn(bad, text, f"{path.name}: {bad}")

    def test_page_never_scrolls_on_the_kiosk(self):
        css = (ROOT / "static/fireplace/fireplace.css").read_text(encoding="utf-8").replace(" ", "")
        self.assertRegex(css, r"body\.fp-page\{[^}]*overflow:hidden")
        root = re.search(r"\n\.fp\{([^}]*)\}", css).group(1)
        for rule in ("position:fixed", "top:0", "bottom:0", "overflow:hidden"):
            self.assertIn(rule, root)
        # The firebox soaks up the leftover height instead of a fixed aspect ratio.
        box = re.search(r"\n\.fp-box\{([^}]*)\}", css).group(1)
        self.assertIn("flex:11auto", box)
        self.assertIn("min-height:", box)
        html = (ROOT / "templates/fireplace/index.html").read_text(encoding="utf-8")
        self.assertIn("{% block body_class %}fp-page{% endblock %}", html)


class FrameworkClassTests(SimpleTestCase):
    """The runtime base.html loads Bootstrap, so any class we share with it
    silently picks up its styles (the card's .row/.step/.seg would)."""

    def test_no_bootstrap_class_names(self):
        fixture = pathlib.Path(__file__).with_name("bootstrap_classes.txt").read_text(encoding="utf-8")
        bootstrap = {ln.strip() for ln in fixture.splitlines() if ln.strip() and not ln.startswith("#")}
        ours = {}
        for path in ROOT.glob("static/**/*.css"):
            text = re.sub(r"url\([^)]*\)", "", path.read_text(encoding="utf-8"))
            for name in re.findall(r"\.(-?[_a-zA-Z][\w-]*)", text):
                ours.setdefault(name, path.name)
        for path in ROOT.glob("templates/**/*.html"):
            for attr in re.findall(r'class="([^"{]*)"', path.read_text(encoding="utf-8")):
                for name in attr.split():
                    ours.setdefault(name, path.name)
        for path in ROOT.glob("static/fireplace/fireplace*.js"):
            text = path.read_text(encoding="utf-8")
            pats = (r'class="([^"$]*)"', r"""classList\.(?:add|toggle|remove)\(\s*["']([^"']*)["']""",
                    r"""className\s*=\s*["']([^"']*)["']""")
            for pat in pats:
                for attr in re.findall(pat, text):
                    for name in attr.split():
                        ours.setdefault(name, path.name)
        self.assertGreater(len(ours), 30)  # the scan found the page's classes
        # Font Awesome's own classes are fine.
        ours = {n: w for n, w in ours.items() if not (n == "fas" or n.startswith("fa-"))}
        clashes = sorted(f"{name} ({where})" for name, where in ours.items() if name in bootstrap)
        self.assertEqual(clashes, [])


class PhoneLayoutTests(SimpleTestCase):
    def test_grid_columns_can_shrink(self):
        css = list(ROOT.glob("static/**/*.css"))
        self.assertTrue(css)
        for path in css:
            for cols in re.findall(r"grid-template-columns\s*:([^;}]*)", path.read_text(encoding="utf-8")):
                bare = re.sub(r"minmax\(\s*0\s*,\s*[\d.]+fr\s*\)", "", cols)
                self.assertNotRegex(bare, r"\d+fr", f"{path.name}: {cols.strip()}")

    def test_has_phone_layout(self):
        css = (ROOT / "static/fireplace/fireplace.css").read_text(encoding="utf-8")
        self.assertIn("@media(max-width:700px)", css.replace(" ", ""))


class AssistantTests(Fresh, TestCase):
    """The assistant tools, called the way the hub calls them (FakeBroker sessions)."""

    def setUp(self):
        super().setUp()
        from bdh_sdk import Stay
        self.broker.stay = Stay(guest="Smith")  # a voice session during a stay is in guest mode
        service.state()

    def session(self, mode="guest"):
        from bdh_sdk import tools as sdk_tools
        self.broker.assistant_tools.clear()
        for tool in assistant.tools(mode=mode):
            self.broker.add_tool(tool, lambda args, t=tool.id: assistant.run_tool(t, args, mode=mode))
        return sdk_tools.open_session()

    def call(self, name, args=None):
        from bdh_sdk import tools as sdk_tools
        self.living.calls.clear()
        self.den.calls.clear()
        return sdk_tools.call_tool(self.session(), name, args)

    def ok(self, name, args=None):
        answer = self.call(name, args)
        self.assertTrue(answer["ok"], answer)
        return answer["result"]

    def error(self, name, args=None):
        answer = self.call(name, args)
        self.assertFalse(answer["ok"], answer)
        return answer["error"]

    def test_every_mode_gets_every_tool(self):
        from bdh_sdk import ALL_MODES
        ids = ["get_status", "set_power", "set_heat", "set_flames", "set_ember_bed", "set_top_light",
               "apply_preset", "save_preset"]
        for mode in sorted(ALL_MODES):
            with self.subTest(mode=mode):
                tools = assistant.tools(mode=mode)
                self.assertEqual([t.id for t in tools], ids)
                self.assertTrue(all(t.modes == ALL_MODES for t in tools))
                self.assertEqual([t.id for t in tools if t.readonly], ["get_status"])
                for t in tools:
                    self.assertEqual(t.params["properties"]["fireplace"]["enum"], ["Living Room", "Den"])
                preset = next(t for t in tools if t.id == "apply_preset").params["properties"]["preset"]
                self.assertEqual(preset["enum"], ["Party Time", "Campfire", "Summer Day", "Sunset"])

    def test_one_fireplace_needs_no_name(self):
        self.client.fps.remove(self.den)
        service.state(max_age=0)
        tools = assistant.tools(mode="guest")
        self.assertTrue(all("fireplace" not in t.params["properties"] for t in tools))
        self.assertEqual(self.ok("set_power", {"on": False}), "The fireplace is off now.")

    def test_nothing_offered_without_an_account_or_fireplaces(self):
        self.client.fps.clear()
        service.state(max_age=0)
        self.assertEqual(assistant.tools(mode="guest"), [])
        secrets.delete("napoleon_password", app="fireplace")
        self.assertEqual(assistant.tools(mode="guest"), [])
        with self.assertRaisesRegex(assistant.ToolError, "isn't set up"):
            assistant.run_tool("get_status", {})

    def test_get_status(self):
        self.assertEqual(self.ok("get_status"),
                         "The Living Room fireplace is on: flame height 3 of 5, orange 2 of 4, yellow 2 of 4; "
                         "heater off; ember bed orange, brightness 3 of 4; top light off; "
                         "preset Campfire. The Den fireplace is off.")
        self.assertEqual(self.ok("get_status", {"fireplace": "Den"}), "The Den fireplace is off.")
        self.assertIn("invalid arguments", self.error("get_status", {"fireplace": "Kitchen"}))
        self.assertEqual(self.living.calls + self.den.calls, [])

    def test_names_match_loosely(self):
        self.assertEqual(assistant.run_tool("get_status", {"fireplace": "the den  fireplace"}),
                         "The Den fireplace is off.")
        with self.assertRaisesRegex(assistant.ToolError, "no fireplace called 'Patio'.*Living Room or Den"):
            assistant.run_tool("get_status", {"fireplace": "Patio"})

    def test_names_that_end_in_fireplace(self):
        # Seen at BDL: a fireplace named "Living Room Fireplace" was offered by name, then not found.
        self.living.name = "Living Room Fireplace"
        service.state(max_age=0)
        self.assertEqual(self.ok("set_power", {"on": False, "fireplace": "Living Room Fireplace"}),
                         "The Living Room Fireplace is off now.")
        self.assertEqual(self.living.calls, [("set_power", False)])

    def test_set_power(self):
        self.assertEqual(self.ok("set_power", {"on": True, "fireplace": "Den"}), "The Den fireplace is on now.")
        self.assertEqual(self.den.calls, [("set_power", True)])
        self.assertEqual(self.ok("set_power", {"on": True, "fireplace": "Den"}), "The Den fireplace is already on.")
        self.assertEqual(self.den.calls, [])
        self.assertEqual(self.error("set_power", {"on": True}), "Which fireplace: Living Room or Den?")
        self.assertEqual(self.ok("set_power", {"on": False}), "Turned off the Living Room and the Den fireplaces.")
        self.assertEqual((self.living.calls, self.den.calls), ([("set_power", False)], [("set_power", False)]))
        self.assertEqual(self.ok("set_power", {"on": False}), "The fireplaces are already off.")
        self.assertIn("invalid arguments", self.error("set_power", {}))

    def test_off_without_a_name_only_touches_lit_fireplaces(self):
        self.assertEqual(self.ok("set_power", {"on": False}), "The Living Room fireplace is off now.")
        self.assertEqual((self.living.calls, self.den.calls), ([("set_power", False)], []))

    def test_set_heat(self):
        living = {"fireplace": "Living Room"}
        cases = [
            ({"heater": "high"}, "heater high", [("set_heater", 2)]),
            # Low is eco_mode=1; heater=1 is Fan only (bdh-app-fireplace#10).
            ({"heater": "low"}, "heater low", [("set_eco_mode", True)]),
            ({"heater": "fan only"}, "heater fan only", [("set_heater", 1)]),
            ({"heater": "boost"}, "heater boost", [("set_boost_mode", True)]),
            ({"temperature": 22}, "heater on the thermostat, set to 22°C", [("set_setpoint_c", 22)]),
            ({"heater": "off"}, "heater off", [("set_thermostat_off",)]),
        ]
        for args, said, calls in cases:
            with self.subTest(args=args):
                self.assertEqual(self.ok("set_heat", {**living, **args}), f"The Living Room fireplace: {said}.")
                self.assertEqual(self.living.calls, calls)
        # Off (or a level) with a temperature is ambiguous, and Off must never turn heat on:
        # nothing is written.
        for heater in assistant.HEATER:
            with self.subTest(heater=heater, temperature=22):
                self.assertEqual(self.error("set_heat", {**living, "heater": heater, "temperature": 22}),
                                 "Give a heater setting or a thermostat temperature, not both.")
                self.assertEqual(self.living.calls, [])
        # Any heat turns an off fireplace on.
        self.assertEqual(self.ok("set_heat", {"fireplace": "Den", "temperature": 18}),
                         "The Den fireplace: heater on the thermostat, set to 18°C.")
        self.assertEqual(self.den.calls, [("set_power", True), ("set_setpoint_c", 18)])
        self.assertEqual(self.error("set_heat", {"fireplace": "Den"}), "Nothing to change: say what to set.")
        for args in ({"fireplace": "Den", "temperature": 28}, {"fireplace": "Den", "temperature": 17},
                     {"fireplace": "Den", "heater": "max"}, {"fireplace": "Den", "heater": "eco"}):
            with self.subTest(args=args):
                self.assertIn("invalid arguments", self.error("set_heat", args))
        self.assertEqual(self.den.calls, [])

    def test_heat_is_said_in_the_hub_units(self):
        from unittest import mock

        self.ok("set_heat", {"fireplace": "Living Room", "temperature": 21})
        with mock.patch("bdh_sdk.units.system", return_value="imperial"):
            self.assertIn("heater on the thermostat, set to 70°F", self.ok("get_status", {"fireplace": "Living Room"}))
    def test_set_flames(self):
        self.assertEqual(self.ok("set_flames", {"fireplace": "Living Room", "height": 5, "orange": 0}),
                         "The Living Room fireplace: flame height 5 of 5, orange 0 of 4, yellow 2 of 4.")
        self.assertEqual(self.living.calls, [("set_flame_speed", 5), ("set_orange_flame", 0)])
        self.assertIn("invalid arguments", self.error("set_flames", {"fireplace": "Living Room", "height": 6}))
        self.assertEqual(self.error("set_flames", {"fireplace": "Den", "height": 2}),
                         "The Den fireplace is off; turn it on first.")

    def test_set_ember_bed(self):
        self.assertEqual(self.ok("set_ember_bed", {"fireplace": "Living Room", "colour": "blue", "brightness": 4}),
                         "The Living Room fireplace: ember bed blue, brightness 4 of 4.")
        self.assertEqual(self.living.calls, [("set_ember_bed_rgb", (58, 123, 255)), ("set_ember_bed_brightness", 4)])
        self.assertEqual(self.ok("set_ember_bed", {"fireplace": "Living Room", "cycle": True}),
                         "The Living Room fireplace: ember bed colour cycling, brightness 4 of 4.")
        # A colour stops the cycling first, or it wouldn't stick.
        self.ok("set_ember_bed", {"fireplace": "Living Room", "colour": "red"})
        self.assertEqual(self.living.calls, [("set_ember_bed_cycling", False), ("set_ember_bed_rgb", (255, 42, 0))])
        self.assertEqual(self.ok("set_ember_bed", {"fireplace": "Living Room", "brightness": 0}),
                         "The Living Room fireplace: ember bed off.")
        self.assertIn("invalid arguments", self.error("set_ember_bed", {"fireplace": "Den", "colour": "pink"}))

    def test_set_top_light(self):
        self.assertEqual(self.ok("set_top_light", {"fireplace": "Living Room", "on": True}),
                         "The Living Room fireplace: top light white.")
        self.assertEqual(self.living.calls, [("set_top_light_rgb", (255, 255, 255))])
        self.assertEqual(self.ok("set_top_light", {"fireplace": "Living Room", "on": True, "colour": "green"}),
                         "The Living Room fireplace: top light green.")
        self.assertEqual(self.living.calls, [("set_top_light_rgb", (48, 224, 112))])
        self.assertEqual(self.ok("set_top_light", {"fireplace": "Living Room", "on": False}),
                         "The Living Room fireplace: top light off.")
        # Lighting it lights an off fireplace too, like the page.
        self.ok("set_top_light", {"fireplace": "Den", "colour": "purple"})
        self.assertEqual(self.den.calls, [("set_power", True), ("set_top_light_rgb", (176, 64, 255))])

    def test_apply_preset(self):
        self.assertEqual(self.ok("apply_preset", {"fireplace": "Den", "preset": "Sunset"}),
                         "The Den fireplace is showing the Sunset preset.")
        self.assertEqual(self.den.calls, [("set_power", True), ("apply_favourite", "glowingsunset")])
        self.assertIn("invalid arguments", self.error("apply_preset", {"fireplace": "Den", "preset": "Disco"}))
        with self.assertRaisesRegex(assistant.ToolError, "no preset called 'Disco'.*Party Time, Campfire"):
            assistant.run_tool("apply_preset", {"fireplace": "Den", "preset": "Disco"})

    def test_saved_presets_follow_the_mode(self):
        self.assertEqual(self.ok("save_preset", {"fireplace": "Living Room", "name": "Cozy"}),
                         "Saved the look of the Living Room fireplace as the Cozy preset for 14 days.")
        self.assertEqual(assistant.run_tool("save_preset", {"fireplace": "Living Room", "name": "House"},
                                            mode="admin"),
                         "Saved the look of the Living Room fireplace as the House preset.")
        self.assertEqual([(s["name"], "expires" in s) for s in service.looks(True)], [("House", False), ("Cozy", True)])

        def presets(mode):
            tool = next(t for t in assistant.tools(mode=mode) if t.id == "apply_preset")
            return tool.params["properties"]["preset"]["enum"][4:]
        # Guests see their presets too; admins only the house's, as on the page.
        self.assertEqual((presets("guest"), presets("admin")), (["House", "Cozy"], ["House"]))
        self.assertIn("14 days", next(t for t in assistant.tools(mode="guest") if t.id == "save_preset").description)
        self.assertIn("house preset", next(t for t in assistant.tools(mode="admin") if t.id == "save_preset").description)
        with self.assertRaisesRegex(assistant.ToolError, "no preset called 'Cozy'"):
            assistant.run_tool("apply_preset", {"fireplace": "Den", "preset": "Cozy"}, mode="admin")
        self.assertEqual(self.ok("apply_preset", {"fireplace": "Den", "preset": "Cozy"}),
                         "The Den fireplace is showing the Cozy preset.")
        self.assertEqual(self.den.calls[0], ("set_power", True))
        self.assertEqual(self.error("save_preset", {"fireplace": "Living Room", "name": "Sunset"}),
                         "That name is taken by a built-in preset")

    def test_save_preset_needs_the_fireplace_on(self):
        self.assertEqual(self.error("save_preset", {"fireplace": "Den", "name": "Cozy"}),
                         "The Den fireplace is off; turn it on first.")

    def test_offline_fireplace(self):
        self.client.status[DEN] = "Offline"
        service.state(max_age=0)
        self.assertEqual(self.error("set_power", {"on": True, "fireplace": "Den"}),
                         "The Den fireplace is offline right now.")
        self.assertEqual(self.ok("get_status", {"fireplace": "Den"}), "The Den fireplace is offline.")

    def test_cloud_trouble_is_reported(self):
        cloud.reset()
        service.reset()
        self.bad_password = True
        tools = assistant.tools(mode="guest")
        self.assertEqual(len(tools), 8)
        self.assertNotIn("enum", tools[0].params["properties"]["fireplace"])
        self.assertEqual(self.error("get_status"), cloud.AUTH_MESSAGE)
        self.assertEqual(self.error("set_power", {"on": False}), cloud.AUTH_MESSAGE)

    def test_hooks_serialise(self):
        from bdh_sdk import hooks
        from fireplace.plugin import spec
        listed = hooks.run(spec, "tools", mode="guest")
        self.assertEqual(len(listed), 8)
        json.dumps(listed)
        self.assertEqual(hooks.run(spec, "run_tool", tool_id="get_status", args={"fireplace": "Den"}, mode="guest"),
                         "The Den fireplace is off.")
        with self.assertRaises(assistant.ToolError):
            hooks.run(spec, "run_tool", tool_id="nope", args={}, mode="guest")

class _InstantWake:
    """The worker's wake event without the waits; each wait moves the fake clock past every cadence."""

    def __init__(self, case):
        self.case = case

    def wait(self, timeout=None):
        self.case.tick(4000)  # past SLOW_POLL and PRUNE_EVERY: every step is due again
        return True

    def clear(self):
        pass

    def set(self):
        pass


def _broker_down(*args, **kwargs):
    from bdh_sdk.rpc import BrokerError
    raise BrokerError("broker connection failed after connecting: RemoteDisconnected", "unavailable",
                      maybe_sent=True)


def _boom(*args, **kwargs):
    raise RuntimeError("boom")


class WorkerSurvivesEveryPollFailureTests(Fresh, SimpleTestCase):
    """A poll that raises, at any step, never ends the worker thread: the next poll still runs.

    Each hub restart makes broker calls raise ``BrokerError``. ``cloud.configured()`` reads a setting
    and a secret from the hub outside ``tick``'s try, so one such error ended the worker and the
    fireplace snapshot (and the homepage's "left on" status) went stale until the app restarted.
    """

    POLLS = 3

    # Every call in one pass of the loop, including the ones outside tick's own try.
    STEPS = (
        ("account setting read (broker down)", cloud, "app_setting", _broker_down),
        ("password read (broker down)", secrets, "get", _broker_down),
        ("snapshot age", service, "age", _boom),
        ("poll interval", service, "poll_interval", _boom),
        ("viewer check", service, "viewer_active", _boom),
        ("clock", cloud, "clock", _boom),
        ("poll", service, "poll", _boom),
        ("prune guest presets (broker down)", service, "prune_guest_looks", _broker_down),
    )

    def _run_loop(self, failing, loop_body=None):
        """Run worker._loop in a thread for POLLS polls; return (polls run, uncaught errors)."""
        import contextlib
        import threading

        stop = threading.Event()
        polls, died = [], []
        real_tick = worker.tick
        self.reached = {}

        def tick(*args, **kwargs):
            polls.append(1)
            if len(polls) >= self.POLLS:
                stop.set()
            return real_tick(*args, **kwargs)

        def counted(label, fn):
            def run(*args, **kwargs):
                self.reached[label] = self.reached.get(label, 0) + 1
                return fn(*args, **kwargs)
            return run

        with contextlib.ExitStack() as stack:
            # A healthy pass first: signed in, a poll and a prune due every time, both no-ops.
            stack.enter_context(patch.object(worker, "_wake", _InstantWake(self)))
            stack.enter_context(patch.object(worker, "_pruned_at", None))
            stack.enter_context(patch.object(worker, "tick", tick))
            stack.enter_context(patch.object(service, "poll", lambda: None))
            stack.enter_context(patch.object(service, "prune_guest_looks", lambda: None))
            stack.enter_context(patch.object(threading, "excepthook", lambda a: died.append(a.exc_type)))
            if loop_body is not None:
                stack.enter_context(patch.object(worker, "_guarded_tick", loop_body))
            for label, owner, name, fn in self.STEPS:
                failing_fn = next((f[3] for f in failing if f[0] == label), None)
                stack.enter_context(patch.object(owner, name, counted(label, failing_fn or getattr(owner, name))))
            t = threading.Thread(target=worker._loop, args=(stop,), daemon=True)
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "the worker loop never stopped")
        return len(polls), died

    def test_a_healthy_pass_reaches_every_step(self):
        polls, died = self._run_loop([])
        self.assertEqual((polls, died), (self.POLLS, []))
        for label, *_ in self.STEPS:
            self.assertGreaterEqual(self.reached.get(label, 0), self.POLLS, f"{label} isn't reached")

    def test_every_step_that_raises_leaves_the_loop_running(self):
        for step in self.STEPS:
            label = step[0]
            with self.subTest(step=label):
                polls, died = self._run_loop([step])
                self.assertEqual(died, [], f"{label}: the worker thread died")
                self.assertEqual(polls, self.POLLS, f"{label}: the next poll didn't run")
                self.assertGreaterEqual(self.reached.get(label, 0), self.POLLS, f"{label}: the step never ran")

    def test_every_step_raising_at_once_still_polls_again(self):
        polls, died = self._run_loop(list(self.STEPS))
        self.assertEqual((polls, died), (self.POLLS, []))

    def test_a_failed_schedule_waits_the_failure_cadence_not_a_busy_loop(self):
        with patch.object(service, "age", _boom):
            self.assertEqual(worker._next_wait(), worker.FAIL_MIN)

    def test_failed_passes_retry_on_a_bounded_cadence_and_refresh_once_the_hub_is_back(self):
        """The hub is down for six passes: the waits back off 15 s to a 120 s cap (not 1 s, not the
        slow cadence), the first pass after it returns polls, and the normal schedule resumes."""
        import threading

        stop, waits, polled, died = threading.Event(), [], [], []
        case = self

        class Wake:
            def wait(self, timeout=None):
                waits.append(timeout)
                case.tick(timeout)
                if len(waits) >= 9:
                    stop.set()
                return False

            def clear(self):
                pass

        real_get, real_poll = secrets.get, service.poll

        def get(*args, **kwargs):
            if len(waits) <= 6:  # passes 1-6: the hub is restarting
                _broker_down()
            return real_get(*args, **kwargs)

        def poll():
            polled.append(self.now)
            return real_poll()

        with patch.object(worker, "_wake", Wake()), patch.object(secrets, "get", get), \
                patch.object(service, "poll", poll), \
                patch.object(threading, "excepthook", lambda a: died.append(a.exc_type)):
            t = threading.Thread(target=worker._loop, args=(stop,), daemon=True)
            t.start()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(died, [])
        fail = [15.0, 30.0, 60.0, 120.0, 120.0, 120.0]
        self.assertEqual(waits, [worker.START_DELAY] + fail + [service.SLOW_POLL, service.SLOW_POLL])
        self.assertEqual(len(polled), 2, "the first pass after the hub returns polls, then the normal cadence")
        self.assertEqual(polled[0], 10_000.0 + worker.START_DELAY + sum(fail))
        self.assertEqual(len(service.state(max_age=1e9)["fireplaces"]), 2)
        self.assertIsNone(service.state(max_age=1e9)["error"])

    def test_negative_control_an_unguarded_loop_dies_on_the_broker_error(self):
        polls, died = self._run_loop([self.STEPS[0]], loop_body=lambda: (worker.tick(), worker.prune()))
        from bdh_sdk.rpc import BrokerError
        self.assertEqual(polls, 1)
        self.assertEqual(died, [BrokerError])

    def test_the_failure_is_logged_by_type_only(self):
        with self.assertLogs("fireplace.worker", level="ERROR") as logs:
            self._run_loop([self.STEPS[0]])
        text = "\n".join(logs.output)
        self.assertIn("BrokerError", text)
        self.assertNotIn("RemoteDisconnected", text)

# ── bdh-app-fireplace#10: changes made outside BDH ──
#
# FakeFireplace above fakes pynapoleon's *decoded* state, so it can't catch a
# property pynapoleon never decodes (set_temperature was read as None because
# ayla-iot-unofficial renames it). These tests run the real pynapoleon
# Fireplace over the real Ayla Device, fed raw properties.json payloads; the
# Napoleon app or the remote changing a wire property is a write to
# ``RawDevice.cloud``.

from ayla_iot_unofficial.device import Device as AylaDevice  # noqa: E402
from pynapoleon.device import Fireplace as NapoleonFireplace  # noqa: E402

RAW = {  # wire name -> (base_type, raw value); decodes to a lit Living Room
    "power_on_off": ("boolean", 1), "flame_speed": ("integer", 3),
    "orange_flame": ("integer", 3), "yellow_flame": ("integer", 3),  # wire 5-n
    "heater": ("integer", 0), "set_temperature": ("integer", 0),  # thermostat off
    "eco_mode": ("boolean", 0), "boost_mode": ("boolean", 0),
    "ember_bed_red": ("integer", 255), "ember_bed_green": ("integer", 90), "ember_bed_blue": ("integer", 30),
    "ember_bed_brightness": ("integer", 3), "ember_bed_cycling": ("boolean", 0),
    "top_light_red": ("integer", 0), "top_light_green": ("integer", 0), "top_light_blue": ("integer", 0),
    "top_light_cycling": ("boolean", 0), "current_viewing_favourites": ("string", "campfirewarmth"),
    "heater_status": ("boolean", None), "current_temp_c": ("integer", 20),
}

# (wire name, raw value set outside BDH, model key, what the page must show)
OUTSIDE_CHANGES = [
    ("heater", 1, "heat", "fan"),
    ("heater", 2, "heat", "high"),
    # The thermostat: raw + 17 = °C, 1..10 = 18..27 (recorded live).
    ("set_temperature", 1, "heat", "thermo:18"),
    ("set_temperature", 3, "heat", "thermo:20"),
    ("set_temperature", 10, "heat", "thermo:27"),
    ("power_on_off", 0, "power", False),
    ("flame_speed", 5, "flame_speed", 5),
    ("orange_flame", 1, "orange", 4),
    ("yellow_flame", 5, "yellow", 0),
    ("eco_mode", 1, "heat", "low"),
    ("boost_mode", 1, "heat", "boost"),
    ("ember_bed_red", 7, "ember_rgb", [7, 90, 30]),
    ("ember_bed_brightness", 1, "ember_bri", 1),
    ("ember_bed_cycling", 1, "ember_cycle", True),
    ("top_light_blue", 200, "top_rgb", [0, 0, 200]),
    ("top_light_cycling", 1, "top_cycle", True),
    ("current_viewing_favourites", "summerday", "favourite", "summerday"),
]


class RawDevice(AylaDevice):
    """The real Ayla Device; ``async_update`` reads ``cloud`` the way properties.json does."""

    def __init__(self, dsn, name):
        super().__init__(None, {"dsn": dsn, "key": 1, "oem_model": "napoleon", "model": "AY001",
                                "mac": "aabbccddeeff", "lan_ip": "192.0.2.9", "product_name": name})
        self.cloud = {n: [t, v] for n, (t, v) in RAW.items()}
        self.lag = False  # BDH's writes haven't reached the cloud yet

    def exclude(self, name):
        """What the fireplace does after a write (recorded live, bdh-app-fireplace#10): one heater
        mode at a time. Turning on Fan only / High (heater), Low (eco_mode), Boost (boost_mode) or the
        thermostat (set_temperature) turns the others off."""
        modes = ("heater", "eco_mode", "boost_mode", "set_temperature")
        if name in modes and self.cloud[name][1]:
            for other in modes:
                if other != name:
                    self.cloud[other][1] = 0

    async def async_update(self, property_list=None):
        return self._do_update(property_list is None, [
            {"property": {"name": n, "base_type": t, "value": v, "direction": "input"}}
            for n, (t, v) in self.cloud.items()])


class _Resp:
    def __init__(self, body):
        self.status, self._body = 200, body

    async def text(self):
        return self._body

    def release(self):
        pass


class RawClient(FakeClient):
    """A NapoleonClient whose cloud is ``RawDevice``s; writes go through pynapoleon's real encoders."""

    def __init__(self, devices):
        self.devices = {d.serial_number: d for d in devices}
        self.before_write = None  # async (): runs before a write reaches the cloud
        super().__init__([NapoleonFireplace(self, d) for d in devices])

    async def ayla_request(self, method, url, json=None, **kw):
        if method == "post":
            if self.before_write:
                await self.before_write()
            for dp in json["batch_datapoints"]:
                dev = self.devices[dp["dsn"]]
                if not dev.lag and dp["name"] in dev.cloud:
                    dev.cloud[dp["name"]][1] = dp["datapoint"]["value"]
                    dev.exclude(dp["name"])
            return _Resp("{}")
        return _Resp('{"device": {"connection_status": "Online"}}')


# action, value, wire, raw set outside BDH while the write is pending, model key, what must show
PENDING_CASES = [
    ("heater", 1, "heater", 2, "heat", "high"),
    # Review of 1.2.0b8: Fan only and Boost set elsewhere during a pending Low aren't "Off".
    ("heater", 1, "heater", 1, "heat", "fan"),
    ("heater", 1, "boost_mode", 1, "heat", "boost"),
    ("heater", 2, "eco_mode", 1, "heat", "low"),
    ("eco", True, "heater", 1, "heat", "fan"),
    ("boost", True, "heater", 2, "heat", "high"),
    ("heat", "boost", "heater", 1, "heat", "fan"),
    ("heat", "fan", "set_temperature", 10, "heat", "thermo:27"),
    ("temp", 22, "set_temperature", 1, "heat", "thermo:18"),
    ("temp", 22, "boost_mode", 1, "heat", "boost"),
    ("flame_speed", 5, "flame_speed", 1, "flame_speed", 1),
    ("orange", 4, "orange_flame", 4, "orange", 1),
    ("yellow", 0, "yellow_flame", 1, "yellow", 4),
    ("ember_rgb", [1, 2, 3], "ember_bed_red", 9, "ember_rgb", [9, 90, 30]),
    ("ember_bri", 4, "ember_bed_brightness", 1, "ember_bri", 1),
    ("top_rgb", [4, 5, 6], "top_light_red", 200, "top_rgb", [200, 0, 0]),
    ("favourite", "summerday", "current_viewing_favourites", "partytime", "favourite", "partytime"),
]


def background(test, fn, *args):
    """Run ``fn(*args)`` on a thread; returns (thread, out) with out["value"] or out["error"]."""
    out = {}

    def go():
        try:
            out["value"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    t = threading.Thread(target=go, daemon=True)
    t.start()
    test.addCleanup(t.join, 10)
    return t, out


class OutsideChangeTests(Fresh, SimpleTestCase):
    """Anything changed in the Napoleon app or on the remote shows after the next poll,
    and a pending BDH write never hides a newer cloud value."""

    def setUp(self):
        super().setUp()
        self.dev = RawDevice(LIVING, "Living Room")
        self.client = RawClient([self.dev])  # the client factory hands out self.client
        service.state(max_age=0)

    def poll(self, seconds=service.FAST_POLL):
        self.tick(seconds)
        return service.state(max_age=0)["fireplaces"][0]["model"]

    def test_every_field_decodes(self):
        m = self.fp()["model"]
        self.assertEqual(
            {k: m[k] for k in ("power", "heat", "mode", "setpoint", "flame_speed", "orange", "yellow",
                                "ember_rgb", "ember_bri", "ember_cycle", "top_rgb", "top_cycle", "favourite")},
            {"power": True, "heat": "off", "mode": "off", "setpoint": None, "flame_speed": 3, "orange": 2, "yellow": 2,
             "ember_rgb": [255, 90, 30], "ember_bri": 3, "ember_cycle": False,
             "top_rgb": [0, 0, 0], "top_cycle": False, "favourite": "campfirewarmth"})

    def test_every_written_property_is_covered(self):
        from pynapoleon import const
        writable = set(const.SET_PROPERTY_NAMES.values()) - set(const.SCHEDULE_PROPS) - {"favourite_active"}
        rgb = {f"{p}_{c}" for p in ("ember_bed", "top_light") for c in ("red", "green", "blue")}
        covered = {w for w, *_ in OUTSIDE_CHANGES} | rgb  # one channel per colour is enough
        self.assertLessEqual(writable, covered, sorted(writable - covered))

    def test_outside_change_shows_on_the_next_poll(self):
        for wire, raw, key, shown in OUTSIDE_CHANGES:
            with self.subTest(wire=wire, raw=raw):
                before = self.poll()
                self.dev.cloud[wire][1] = raw
                after = self.poll()
                self.assertEqual(after[key], shown)
                self.dev.cloud[wire][1] = RAW[wire][1]
                self.assertEqual(self.poll(), before)

    def test_2026_12_24_at_sun_peaks_replayed(self):
        """The Napoleon app turned the heat on as a thermostat (set_temperature=1, heater still 0);
        BDH showed the heater off. Then BDH set Low, which cleared the setpoint, and Off. The
        thermostat is part of the heater's mode now, so it shows as Thermostat 18 °C."""
        def shown(m):
            return m["setpoint"], m["heat"]

        self.assertEqual(shown(self.fp()["model"]), (None, "off"))
        # The Napoleon app: thermostat on at 18 °C (raw 1 + 17). Manual heat stays off.
        self.dev.cloud["set_temperature"][1] = 1
        self.dev.exclude("set_temperature")
        self.assertEqual(self.dev.cloud["heater"][1], 0)
        self.assertEqual(shown(self.poll()), (18, "thermo:18"))
        # BDH Low (eco_mode): manual heat on; the fireplace clears the setpoint.
        self.assertEqual(shown(service.act(LIVING, "heat", "low")["model"]), (None, "low"))
        self.assertEqual({w: self.dev.cloud[w][1] for w in ("set_temperature", "heater", "eco_mode")},
                         {"set_temperature": 0, "heater": 0, "eco_mode": 1})
        self.assertEqual(shown(self.poll()), (None, "low"))
        # BDH Off.
        self.assertEqual(shown(service.act(LIVING, "heat", "off")["model"]), (None, "off"))
        self.assertEqual({w: self.dev.cloud[w][1] for w in ("set_temperature", "heater", "eco_mode")},
                         {"set_temperature": 0, "heater": 0, "eco_mode": 0})
        self.assertEqual(shown(self.poll()), (None, "off"))

    def test_thermostat_writes_raw_plus_17(self):
        """18, 20 and 27 °C are set_temperature 1, 3 and 10 (recorded live); thermostat off is 0."""
        for c, raw in ((18, 1), (20, 3), (27, 10)):
            with self.subTest(c=c):
                self.assertEqual(service.act(LIVING, "temp", c)["model"]["heat"], f"thermo:{c}")
                self.assertEqual(self.dev.cloud["set_temperature"][1], raw)
                self.assertEqual(self.poll(service.PENDING_S + 1)["setpoint"], c)
        self.assertEqual(service.act(LIVING, "heat", "off")["model"]["heat"], "off")
        self.assertEqual(self.dev.cloud["set_temperature"][1], 0)
        self.assertEqual(self.poll(service.PENDING_S + 1)["mode"], "off")

    def test_each_level_writes_its_own_property(self):
        """Fan only heater=1, Low eco_mode=1, High heater=2, Boost boost_mode=1: the wire values
        recorded live. Low writing heater=1 (Fan only) was the bug."""
        for level, wire, raw in (("fan", "heater", 1), ("low", "eco_mode", 1), ("high", "heater", 2),
                                 ("boost", "boost_mode", 1)):
            with self.subTest(level=level):
                self.dev.cloud = {n: [t, v] for n, (t, v) in RAW.items()}
                self.poll(service.PENDING_S + 1)
                service.act(LIVING, "heat", level)
                set_now = {w: v for w, (_, v) in self.dev.cloud.items()
                           if w in ("heater", "eco_mode", "boost_mode", "set_temperature") and v}
                self.assertEqual(set_now, {wire: raw})
                self.assertEqual(self.poll(service.PENDING_S + 1)["heat"], level)
    def test_heater_turned_on_in_the_napoleon_app_shows_then_bdh_turns_it_off(self):
        self.assertEqual(self.fp()["model"]["heat"], "off")
        for wire, raw, heat in (("heater", 1, "fan"), ("heater", 2, "high"), ("eco_mode", 1, "low"),
                                ("boost_mode", 1, "boost")):
            with self.subTest(wire=wire, raw=raw):
                self.dev.cloud[wire][1] = raw
                self.dev.exclude(wire)
                self.assertEqual(self.poll()["heat"], heat)
                self.assertEqual(service.act(LIVING, "heater", 0)["model"]["heat"], "off")
                self.assertEqual(self.dev.cloud[wire][1], 0)  # Off is that mode's property back to 0
                self.assertEqual(self.poll()["heat"], "off")

    def test_a_pending_write_never_hides_a_newer_cloud_value(self):
        for action, value, wire, raw, key, shown in PENDING_CASES:
            with self.subTest(action=action, value=value):
                self.dev.cloud = {n: [t, v] for n, (t, v) in RAW.items()}
                self.tick(service.PENDING_S + 1)
                before = self.poll()
                self.dev.lag = True
                written = service.act(LIVING, action, value)["model"][key]
                self.assertNotEqual(written, before[key])
                # The cloud still shows the old value: the write is in flight.
                self.assertEqual(self.poll(1)[key], written)
                # Changed in the Napoleon app meanwhile: that wins on the next poll.
                self.dev.cloud[wire][1] = raw
                self.assertEqual(self.poll(1)[key], shown)
                self.dev.lag = False

    def test_an_outside_change_shows_while_the_write_is_in_flight(self):
        for action, value, wire, raw, key, shown in PENDING_CASES:
            with self.subTest(action=action, value=value):
                self.dev.cloud = {n: [t, v] for n, (t, v) in RAW.items()}
                self.tick(service.PENDING_S + 1)
                before = self.poll()
                held, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                async def hold():
                    if not held.is_set():
                        held.set()
                        await asyncio.to_thread(release.wait, 10)
                self.client.before_write = hold
                t, out = background(self, service.act, LIVING, action, value)
                self.assertTrue(held.wait(10))
                # In flight: a read still showing the old value doesn't undo it on other screens...
                self.assertNotEqual(self.poll(1)[key], before[key])
                # ...but a value nothing here wrote is a change made elsewhere, and shows at once.
                self.dev.cloud[wire][1] = raw
                self.assertEqual(self.poll(1)[key], shown)
                release.set()
                t.join(10)
                self.assertNotIn("error", out)
                self.client.before_write = None

    def test_rapid_low_then_high_survives_a_lagging_poll(self):
        self.dev.lag = True
        service.act(LIVING, "heater", 1)
        service.act(LIVING, "heater", 2)
        self.assertEqual(self.poll(1)["heat"], "high")  # cloud still off
        self.dev.cloud["eco_mode"][1] = 1  # Low landed, High not yet
        self.assertEqual(self.poll(1)["heat"], "high")
        self.dev.cloud["heater"][1] = 2
        self.dev.exclude("heater")
        self.assertEqual(self.poll(1)["heat"], "high")

    def test_high_from_low_while_the_fireplace_still_reports_low(self):
        """For a moment after High, the fireplace can report heater=2 *and* eco_mode=1 (it turns Eco
        off itself a second later). That reads as Low, a value from before the write, so it doesn't
        undo High."""
        self.dev.cloud["eco_mode"][1] = 1
        self.assertEqual(self.poll()["heat"], "low")
        self.dev.lag = True
        self.assertEqual(service.act(LIVING, "heater", 2)["model"]["heat"], "high")
        self.dev.cloud["heater"][1] = 2  # landed; Eco not turned off yet
        self.assertEqual(self.poll(1)["heat"], "high")
        self.dev.exclude("heater")
        self.assertEqual(self.poll(1)["heat"], "high")
        self.dev.lag = False
        self.assertEqual(self.poll(service.PENDING_S + 1)["heat"], "high")

class OverlapTests(Fresh, SimpleTestCase):
    """Requests and polls that overlap on the cloud loop: a reply or a read that is older
    never replaces a newer one, whatever order they finish in."""

    def setUp(self):
        super().setUp()
        service.state(max_age=0)

    def background(self, fn, *args):
        out = {}

        def go():
            try:
                out["value"] = fn(*args)
            except BaseException as exc:  # noqa: BLE001
                out["error"] = exc
        t = threading.Thread(target=go, daemon=True)
        t.start()
        self.addCleanup(t.join, 10)
        return t, out

    def hold(self, event, when):
        """Hold the first ``event`` (``"refresh"`` or a setter) for which ``when(value)``;
        returns (held, release)."""
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        async def hook(name, value):
            if name == event and not held.is_set() and when(value):
                held.set()
                await asyncio.to_thread(release.wait, 10)
        self.living.hook = hook
        return held, release

    def heater(self, poll=False):
        if poll:
            service.state(max_age=0)
        return self.fp()["model"]["heat"]

    def test_a_late_low_reply_never_hides_a_confirmed_high(self):
        held, release = self.hold("refresh", lambda s: s.eco_mode)
        t, low = self.background(service.act, LIVING, "heater", 1)
        self.assertTrue(held.wait(10))  # Low landed; its read (still Low) is held
        self.assertEqual(service.act(LIVING, "heater", 2)["model"]["heat"], "high")  # High lands, is read
        release.set()
        t.join(10)
        self.assertEqual(low["value"]["model"]["heat"], "high")
        self.assertEqual(self.heater(), "high")
        self.tick(1)
        self.assertEqual(self.heater(poll=True), "high")
        self.tick(service.PENDING_S + 1)
        self.assertEqual(self.heater(poll=True), "high")

    def test_off_sent_while_low_is_on_its_way_wins(self):
        """Low is held before it reaches the cloud, Off is sent and answered, then Low arrives:
        writes land in the order they were made, so the fireplace ends up off."""
        orig = self.living.set_eco_mode
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        async def eco_held(value):
            if value and not held.is_set():
                held.set()
                await asyncio.to_thread(release.wait, 10)  # Low not at the cloud yet
            await orig(value)
        self.living.set_eco_mode = eco_held
        t1, low = self.background(service.act, LIVING, "heat", "low")
        self.assertTrue(held.wait(10))
        t2, off = self.background(service.act, LIVING, "heat", "off")
        t2.join(0.5)
        self.assertTrue(t2.is_alive(), "Off must wait for the Low before it")
        release.set()
        t1.join(10)
        t2.join(10)
        self.assertNotIn("error", low)
        self.assertNotIn("error", off)
        calls = self.living.calls
        self.assertLess(calls.index(("set_eco_mode", True)), calls.index(("set_eco_mode", False)))
        self.assertFalse(self.living.cloud.eco_mode)
        self.assertEqual(off["value"]["model"]["heat"], "off")
        self.tick(service.PENDING_S + 1)
        self.assertEqual(self.heater(poll=True), "off")

    def test_a_low_retried_after_signing_in_again_still_lands_before_off(self):
        """Low's first try is rejected (the session expired), the bridge signs in again and
        sends Low again. Off, sent meanwhile, must still land after that retry."""
        service.state(max_age=0)
        self.tick(61)  # past the sign-in gap, so the bridge may sign in again
        orig = self.living.set_eco_mode
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        box = {}

        async def eco_rejected_once(value):
            if value and not held.is_set():
                held.set()
                await asyncio.to_thread(release.wait, 10)
                raise NapoleonAuthError("token refresh failed")
            await orig(value)
        self.living.set_eco_mode = eco_rejected_once
        factory = cloud.client_factory

        async def slow_sign_in(*creds):
            # The new sign-in takes a moment: long enough for an Off that isn't queued behind
            # Low to finish first (1 s at most, so a queued Off just waits it out).
            await asyncio.to_thread(box["off"].join, 1.0)
            return await factory(*creds)
        patch.object(cloud, "client_factory", slow_sign_in).start()
        t1, low = self.background(service.act, LIVING, "heat", "low")
        self.assertTrue(held.wait(10))
        box["off"], off = self.background(service.act, LIVING, "heat", "off")
        box["off"].join(0.3)  # Off is planned and waiting behind Low
        release.set()
        t1.join(10)
        box["off"].join(10)
        self.assertNotIn("error", low)
        self.assertNotIn("error", off)
        self.assertEqual(len(self.logins), 2)  # it did sign in again
        calls = self.living.calls
        self.assertLess(calls.index(("set_eco_mode", True)), calls.index(("set_eco_mode", False)))
        self.assertFalse(self.living.cloud.eco_mode)
        self.assertEqual(off["value"]["model"]["heat"], "off")
        self.tick(service.PENDING_S + 1)
        self.assertEqual(self.heater(poll=True), "off")

    def test_a_poll_that_read_before_a_write_never_overwrites_it(self):
        held, release = self.hold("refresh", lambda s: s.heater == 0)
        self.tick(service.FAST_POLL)
        t, polled = self.background(service.poll)
        self.assertTrue(held.wait(10))  # the poll read the heater off
        self.assertEqual(service.act(LIVING, "heater", 1)["model"]["heat"], "low")
        release.set()
        t.join(10)
        self.assertNotIn("error", polled)
        self.tick(service.PENDING_S + 1)  # the write's grace is over, and no poll since
        self.assertEqual(self.heater(), "low")

    def test_another_screen_sees_a_write_in_flight(self):
        held, release = self.hold("set_eco_mode", lambda v: v is True)
        self.living.lag = True
        t, _ = self.background(service.act, LIVING, "heater", 1)
        self.assertTrue(held.wait(10))
        self.tick(1)
        self.assertEqual(self.heater(poll=True), "low")
        release.set()
        t.join(10)
        self.assertEqual(self.heater(poll=True), "low")

    def test_a_failed_write_clears_only_its_own_value(self):
        async def boom(value):
            raise OSError("cloud said no")
        self.living.set_flame_speed = boom
        with self.assertRaises(cloud.CloudError):
            service.act(LIVING, "flame_speed", 5)
        self.assertEqual(self.fp()["model"]["flame_speed"], 3)

    def test_a_reply_reporting_another_value_shows_it(self):
        async def high_elsewhere(name, value):
            if name == "set_eco_mode":
                # High in the Napoleon app, just after our Low: the fireplace turns Eco off.
                self.living.cloud.heater, self.living.cloud.eco_mode = 2, False
        self.living.hook = high_elsewhere
        self.assertEqual(service.act(LIVING, "heater", 1)["model"]["heat"], "high")
        self.assertEqual(self.heater(), "high")
        self.tick(1)
        self.assertEqual(self.heater(poll=True), "high")

    # The fireplace switches its heater properties one at a time, and reads in between show a
    # mix: thermostat -> Low can read as Off (set_temperature cleared first) or as both set.
    # That's the fireplace cancelling the old mode, not a change made elsewhere.
    def switch_with_reads_between(self, start, action, value, mixes, end):
        self.living.cloud = lit_state(**start)
        self.tick(service.PENDING_S + 1)
        service.state(max_age=0)
        setter = {"heat": {"low": "set_eco_mode", "boost": "set_boost_mode", "high": "set_heater",
                           "fan": "set_heater"}, "temp": {}}[action].get(value, "set_setpoint_c")
        held, release = self.hold(setter, lambda v: True)
        t, out = self.background(service.act, LIVING, action, value)
        self.assertTrue(held.wait(10))
        shown = []
        for mix in mixes:
            self.living.cloud = lit_state(**mix)
            self.tick(1)
            shown.append(self.heater(poll=True))
        self.living.cloud = lit_state(**end)
        release.set()
        t.join(10)
        self.assertNotIn("error", out)
        return shown

    def test_thermostat_to_low_reads_in_between_keep_low(self):
        shown = self.switch_with_reads_between(
            {"setpoint_c": 20}, "heat", "low",
            [{}, {"setpoint_c": 20, "eco_mode": True}, {"eco_mode": True}], {"eco_mode": True})
        self.assertEqual(shown, ["low", "low", "low"])
        self.assertEqual(self.heater(), "low")

    def test_low_to_thermostat_reads_in_between_keep_the_thermostat(self):
        shown = self.switch_with_reads_between(
            {"eco_mode": True}, "temp", 22,
            [{}, {"eco_mode": True, "setpoint_c": 22}], {"setpoint_c": 22})
        self.assertEqual(shown, ["thermo:22", "thermo:22"])

    def test_high_to_boost_reads_in_between_keep_boost(self):
        # Recorded live: Boost sets heater 2 -> 0 about a second after boost_mode=1.
        shown = self.switch_with_reads_between(
            {"heater": 2}, "heat", "boost", [{}, {"heater": 2, "boost_mode": True}], {"boost_mode": True})
        self.assertEqual(shown, ["boost", "boost"])

    def test_a_mode_set_elsewhere_during_a_switch_still_shows(self):
        for start in ({}, {"setpoint_c": 20}, {"heater": 2}):
            with self.subTest(start=start):
                shown = self.switch_with_reads_between(
                    start, "heat", "low", [{"boost_mode": True}], {"boost_mode": True})
                self.assertEqual(shown, ["boost"])
                self.assertEqual(self.heater(), "boost")
        shown = self.switch_with_reads_between(
            {"setpoint_c": 20}, "heat", "low", [{"heater": 1}], {"heater": 1})
        self.assertEqual(shown, ["fan"])
        shown = self.switch_with_reads_between(
            {"setpoint_c": 20}, "heat", "low", [{"setpoint_c": 24}], {"setpoint_c": 24})
        self.assertEqual(shown, ["thermo:24"])

    def test_an_outside_off_shows_once_the_write_has_landed(self):
        """Limit: Off made elsewhere while thermostat -> Low is in flight looks like the
        fireplace switching, so it's hidden until the write's own read, then shows."""
        shown = self.switch_with_reads_between({"setpoint_c": 20}, "heat", "low", [{}], {})
        self.assertEqual(shown, ["low"])
        self.assertEqual(self.heater(), "off")
        self.tick(1)
        self.assertEqual(self.heater(poll=True), "off")


class CeilingTests(Fresh, SimpleTestCase):
    def test_a_setpoint_past_the_writable_ceiling_still_shows(self):
        """28 °C reported by the fireplace (raw 11) is shown as 28, not clamped to the 27 BDH can write."""
        self.living.cloud.setpoint_c, self.living.cloud.thermostat_on = 28, True
        self.assertGreater(28, service.MAX_T)
        self.assertEqual(self.fp()["model"]["setpoint"], 28)
        with self.assertRaises(service.Invalid):
            service.act(LIVING, "temp", 28)
        self.assertEqual(self.living.calls, [])