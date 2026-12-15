"""Helpers to detect and handle system suspend and resume.

Modern Standby (S0 Low Power Idle) keeps the operating system running while the
machine is in a low power state.  During that state network, USB and serial
resources may temporarily disappear, which would make the regular watchdogs of
the RegServer escalate to an emergency shutdown.  After a resume the same
resources need a little time to come back before the watchdogs may judge again.

The state is kept in a small JSON file inside the application's ``home`` folder
instead of only in module globals.  Thespian actors run in separate processes,
so every process must be able to see whether the system is currently suspended
or whether a post-resume grace period is active.  ``system_shutdown()`` uses
this shared state to suppress error driven shutdowns while the machine is
waking up.

These helpers are intentionally lightweight (stdlib plus optional ``psutil``)
so they can be imported from the Windows service wrapper as well as from the
regular application code without creating import cycles.
"""

from __future__ import annotations

import json
import os
import threading
import time

from regserver.logger import logger

_STATE_FILENAME = "power.state"
_DEFAULT_GRACE_PERIOD = 300  # seconds

_lock = threading.Lock()
_resume_event = threading.Event()
_cached_boot_time: float | None = None
_boot_state_ignored_logged = False


def _power_config() -> dict:
    """Return the ``[power]`` configuration section (empty dict as fallback)."""
    try:
        from regserver.config import power_config  # pylint: disable=import-outside-toplevel

        return power_config
    except Exception:  # pylint: disable=broad-except
        return {}


def _grace_period() -> float:
    return float(_power_config().get("RESUME_GRACE_PERIOD", _DEFAULT_GRACE_PERIOD))


def _boot_time() -> float:
    """Return the time the machine was booted (0 if it cannot be determined).

    The value protects against a state file that survived a reboot: monotonic
    timestamps from the previous boot must not suppress shutdowns forever.
    """
    global _cached_boot_time
    if _cached_boot_time is None:
        try:
            import psutil  # pylint: disable=import-outside-toplevel

            _cached_boot_time = float(psutil.boot_time())
        except Exception:  # pylint: disable=broad-except
            _cached_boot_time = 0.0
    return _cached_boot_time


def _state_path() -> str:
    from regserver.config import home  # pylint: disable=import-outside-toplevel

    return os.path.join(home, _STATE_FILENAME)


def _default_state() -> dict:
    return {
        "suspended": False,
        "heuristic_suspend": False,
        "suspend_source": "",
        "suspend_since": 0.0,
        "grace_until": 0.0,
        "last_resume": 0.0,
        "last_resume_source": "",
        "last_suspend_source": "",
        "boot_time": _boot_time(),
        "updated": 0.0,
    }


def _read_state() -> dict:
    """Read the shared power state, returning defaults if it is unavailable."""
    state = _default_state()
    try:
        with open(_state_path(), encoding="utf8") as state_file:
            loaded = json.load(state_file)
    except (OSError, ValueError):
        return state
    if not isinstance(loaded, dict):
        return state
    for key in state:
        if key in loaded:
            state[key] = loaded[key]

    stored_boot = float(state.get("boot_time", 0) or 0)
    boot = _boot_time()
    if boot and stored_boot and abs(boot - stored_boot) > 5:
        # State belongs to a previous boot. Ignore it.
        global _boot_state_ignored_logged
        if not _boot_state_ignored_logged:
            logger.info("Ignoring power state from previous boot")
            _boot_state_ignored_logged = True
        return _default_state()
    return state


def _write_state(state: dict) -> None:
    """Write the shared power state as atomically as possible."""
    path = _state_path()
    tmp_path = f"{path}.{os.getpid()}.tmp"
    state["boot_time"] = _boot_time()
    state["updated"] = time.time()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf8") as state_file:
            json.dump(state, state_file)
            state_file.flush()
            os.fsync(state_file.fileno())
    except OSError as exception:
        logger.warning("Could not write power state %s: %s", tmp_path, exception)
        return

    for attempt in range(10):
        try:
            os.replace(tmp_path, path)
            return
        except OSError as exception:
            if attempt == 9:
                logger.warning(
                    "Could not replace power state %s: %s", path, exception
                )
            else:
                time.sleep(0.02)
    # Last resort: overwrite the target directly. Writes are rare and the file
    # is small, so the risk of a reader seeing a partial state is acceptable.
    try:
        with open(path, "w", encoding="utf8") as state_file:
            json.dump(state, state_file)
    except OSError as exception:
        logger.warning("Could not overwrite power state %s: %s", path, exception)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def begin_suspend(source: str = "", heuristic: bool = False) -> None:
    """Record that the system is about to enter suspend/Modern Standby.

    The state is cleared only by an explicit resume notification (or by a
    fresh process at startup), not by a timer.

    Args:
        source: A short description of where the notification came from.
        heuristic: Mark this suspend as heuristic (display/user-presence based).
            Heuristic suspends may only be cleared by a heuristic resume.
    """
    if not _power_config().get("SUSPEND_HANDLING", True):
        logger.info("Suspend handling disabled by configuration (%s)", source)
        return
    now = time.monotonic()
    with _lock:
        state = _read_state()
        if state.get("suspended"):
            current_heuristic = bool(state.get("heuristic_suspend", False))
            if current_heuristic and not heuristic:
                # Upgrade a heuristic suspend to a real/explicit one.
                state["heuristic_suspend"] = False
                state["suspend_source"] = source
                state["suspend_since"] = state.get("suspend_since", now) or now
                state["last_suspend_source"] = source
                _write_state(state)
                logger.info(
                    "Upgrading heuristic suspend to explicit suspend (source=%s)",
                    source,
                )
                return
            logger.debug(
                "Suspend already active (current_source=%s, ignored_source=%s, heuristic=%s)",
                state.get("suspend_source", ""),
                source,
                current_heuristic,
            )
            return
        state["suspended"] = True
        state["heuristic_suspend"] = bool(heuristic)
        state["suspend_source"] = source
        state["suspend_since"] = now
        state["last_suspend_source"] = source
        _write_state(state)
    logger.info(
        "System suspend/protective mode activated (source=%s, heuristic=%s)",
        source,
        bool(heuristic),
    )


def end_suspend() -> None:
    """Clear the suspend state without starting a grace period."""
    with _lock:
        state = _read_state()
        if not state.get("suspended"):
            return
        state["suspended"] = False
        state["heuristic_suspend"] = False
        state["suspend_source"] = ""
        state["suspend_since"] = 0.0
        _write_state(state)
    logger.info("System suspend state cleared")


def notify_resume(duration_s: float | None = None, source: str = "") -> None:
    """Record that the system has just resumed from suspend/standby.

    Clears a pending suspend state and starts a grace period during which
    error driven shutdowns are suppressed while network, USB and serial
    resources come back.

    Args:
        duration_s: How long shutdown/escalation should be suppressed after the
            resume, in seconds. Defaults to ``[power] resume_grace_period``.
        source: A short description of where the notification came from.
    """
    if duration_s is None:
        duration_s = _grace_period()
    now = time.monotonic()
    with _lock:
        state = _read_state()
        previous_source = state.get("suspend_source", "")
        was_suspended = bool(state.get("suspended"))
        was_heuristic = bool(state.get("heuristic_suspend", False))
        heuristic_resume = str(source).endswith(":display_presence")
        if was_suspended and was_heuristic and not heuristic_resume:
            logger.warning(
                "Ignoring resume (source=%s) because suspend was detected heuristically "
                "(suspend_source=%s); waiting for heuristic resume condition",
                source,
                previous_source,
            )
            return
        state["suspended"] = False
        state["heuristic_suspend"] = False
        state["suspend_source"] = ""
        state["suspend_since"] = 0.0
        state["last_resume"] = now
        state["last_resume_source"] = source
        state["grace_until"] = max(
            float(state.get("grace_until", 0) or 0),
            now + max(0.0, float(duration_s)),
        )
        _write_state(state)
    _resume_event.set()
    logger.info(
        "System resume/protective mode cleared (source=%s, previous_suspend_source=%s, was_suspended=%s, heuristic=%s); suppressing emergency shutdown for %d s",
        source,
        previous_source,
        was_suspended,
        was_heuristic,
        int(duration_s),
    )


def resume_requested() -> bool:
    """Return True if a resume was signalled but not consumed yet."""
    return _resume_event.is_set()


def clear_resume() -> None:
    """Mark the pending resume signal as handled."""
    _resume_event.clear()


def consume_resume() -> bool:
    """Atomically fetch-and-clear the pending resume signal."""
    if _resume_event.is_set():
        _resume_event.clear()
        return True
    return False


def reset_at_startup() -> None:
    """Clear a suspend state left behind by a previous process.

    The shared state file survives a service restart, but a fresh process
    cannot know reliably whether the machine was suspended while it was not
    running. Starting in the awake state avoids suppressing watchdogs forever
    after a restart; the next suspend/resume notification re-establishes the
    state. No grace period is started here.
    """
    with _lock:
        state = _read_state()
        if not state.get("suspended"):
            return
        state["suspended"] = False
        state["suspend_source"] = ""
        state["suspend_since"] = 0.0
        _write_state(state)
    logger.info("Cleared stale suspend state at startup")


def is_suspended() -> bool:
    """Return True while the system is in the suspend/Modern Standby state."""
    return bool(_read_state().get("suspended"))


def in_grace_period() -> bool:
    """Return True while post-resume recovery should suppress forced shutdowns."""
    state = _read_state()
    return time.monotonic() < float(state.get("grace_until", 0) or 0)


def grace_remaining() -> float:
    """Return remaining grace period in seconds (0 if inactive)."""
    state = _read_state()
    remaining = float(state.get("grace_until", 0) or 0) - time.monotonic()
    return remaining if remaining > 0 else 0.0


def suppression_reason() -> str:
    """Return why error driven shutdowns are currently suppressed.

    Returns an empty string if shutdowns are allowed.
    """
    if is_suspended():
        return "system is suspended"
    if in_grace_period():
        return "post-resume grace period"
    return ""


def shutdown_suppressed() -> bool:
    """Return True if error driven shutdowns must currently be suppressed."""
    return bool(suppression_reason())


def last_resume_monotonic() -> float:
    """Return monotonic timestamp of the last resume notification (0 if none)."""
    state = _read_state()
    return float(state.get("last_resume", 0) or 0)
