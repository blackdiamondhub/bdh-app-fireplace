"""Background worker: keeps the fireplace snapshot fresh.

Every ``service.FAST_POLL`` seconds while someone has the page open, every
``service.SLOW_POLL`` seconds otherwise (the homepage status still needs to
know whether a fireplace was left on).
"""
import logging
import os
import sys
import threading

from . import cloud, service

log = logging.getLogger(__name__)

#: Let the server finish starting before the first cloud call.
START_DELAY = 10

_wake = threading.Event()
_started = False
_start_lock = threading.Lock()


def _is_runtime(path):
    """``python -m bdh_sdk.runtime`` (the app's container) runs ``bdh_sdk/runtime/__main__.py``."""
    parts = path.replace("\\", "/").split("/")
    return parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]


def should_start(argv=None):
    """Start only in the server process (the app's container, Daphne, or runserver's reloaded child)."""
    if os.environ.get("BDH_FIREPLACE_WORKER", "").lower() in ("0", "false", "off", "no"):
        return False
    argv = sys.argv if argv is None else argv
    if argv and _is_runtime(argv[0]):
        return True
    prog = os.path.basename(argv[0]) if argv else ""
    if "daphne" in prog:
        return True
    if len(argv) > 1 and prog in ("manage.py", "django-admin", "__main__.py"):
        if argv[1] == "runserver":
            return os.environ.get("RUN_MAIN") == "true" or "--noreload" in argv
        return False
    return False


def tick():
    """Poll if the snapshot is due. A cloud error is kept in the snapshot (and the normal cadence
    goes on); anything else (the hub restarting under a settings read, say) is raised, so the loop
    retries on its failure cadence."""
    if not cloud.configured():
        return
    a = service.age()
    if a is not None and a < service.poll_interval() - 1:
        return
    try:
        service.poll()
    except (cloud.CloudError, cloud.NotConfigured) as exc:
        log.info("Fireplace poll failed: %s", exc)


#: Check for expired guest presets this often, even if nobody opens the page.
PRUNE_EVERY = 3600.0
_pruned_at = None


def prune():
    global _pruned_at
    now = cloud.clock()
    if _pruned_at is not None and now - _pruned_at < PRUNE_EVERY:
        return
    _pruned_at = now
    try:
        service.prune_guest_looks()
    except Exception as exc:  # noqa: BLE001 - never log upstream text
        log.error("Pruning guest presets failed (%s)", type(exc).__name__)


#: After a failed pass, retry this soon, doubling per failure up to FAIL_MAX: never a busy loop,
#: and never the slow cadence's five minutes before the snapshot catches up with a restarted hub.
FAIL_MIN, FAIL_MAX = 15.0, 120.0


def _loop(stop=None):
    stop = stop or threading.Event()
    _wake.wait(START_DELAY)
    failures = 0
    while not stop.is_set():
        _wake.clear()
        failures = 0 if _guarded_tick() else failures + 1
        _wake.wait(_next_wait(failures))


def _guarded_tick():
    """One poll and prune that can never end the thread; True when both ran cleanly. Anything they
    raise (the hub restarting while ``cloud.configured()`` reads the account, say) is logged by
    type, never its text, and the loop retries on the failure cadence; a dead worker would leave the
    snapshot and the homepage stale until the app restarted."""
    ok = True
    for step in (tick, prune):
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - keep polling; never log upstream text
            ok = False
            log.error("Fireplace %s failed (%s); trying again soon", step.__name__, type(exc).__name__)
    return ok


def _failure_wait(failures):
    return min(FAIL_MIN * 2 ** (min(failures, 8) - 1), FAIL_MAX)


def _next_wait(failures=0):
    """Seconds to the next pass: the failure cadence after ``failures`` failed passes in a row,
    else when the snapshot is next due (the failure cadence too if that can't be worked out)."""
    if failures:
        return _failure_wait(failures)
    try:
        a = service.age() or 0
        return max(1.0, service.poll_interval() - a)
    except Exception as exc:  # noqa: BLE001
        log.error("Fireplace poll schedule failed (%s)", type(exc).__name__)
        return _failure_wait(1)


def poke():
    _wake.set()


def start():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="fireplace-worker", daemon=True).start()
