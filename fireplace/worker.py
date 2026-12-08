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
    """Poll if the snapshot is due. Errors are kept in the snapshot, never raised."""
    if not cloud.configured():
        return
    a = service.age()
    if a is not None and a < service.poll_interval() - 1:
        return
    try:
        service.poll()
    except (cloud.CloudError, cloud.NotConfigured) as exc:
        log.info("Fireplace poll failed: %s", exc)
    except Exception as exc:  # noqa: BLE001 - never log upstream text
        log.error("Fireplace poll failed (%s)", type(exc).__name__)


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


def _loop(stop=None):
    stop = stop or threading.Event()
    _wake.wait(START_DELAY)
    while not stop.is_set():
        _wake.clear()
        _guarded_tick()
        _wake.wait(_next_wait())


def _guarded_tick():
    """One poll and prune that can never end the thread. Anything they raise (the hub restarting
    while ``cloud.configured()`` reads the account, say) is logged by type, never its text, and the
    next poll runs on schedule; a dead worker would leave the snapshot and the homepage stale until
    the app restarted."""
    for step in (tick, prune):
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - keep polling; never log upstream text
            log.error("Fireplace %s failed (%s); trying again next poll", step.__name__, type(exc).__name__)


def _next_wait():
    """Seconds to the next poll; the fast cadence if that can't be worked out (never a busy loop)."""
    try:
        a = service.age() or 0
        return max(1.0, service.poll_interval() - a)
    except Exception as exc:  # noqa: BLE001
        log.error("Fireplace poll schedule failed (%s)", type(exc).__name__)
        return service.FAST_POLL


def poke():
    _wake.set()


def start():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="fireplace-worker", daemon=True).start()
