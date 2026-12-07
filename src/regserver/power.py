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
_DEFAULT_MAX_SUSPEND = 86400  # seconds (defensive upper bound)

_lock = threading.Lock()
_resume_event = threading.Event()
_cached_boot_time: float | None = None


def _power_config() -> dict:
    """Return the ``[power]`` configuration section (empty dict as fallback)."""
    try:
        from regserver.config import power_config  # pylint: disable=import-outside-toplevel

        return power_config
    except Exception:  # pylint: disable=broad-except
        return {}


def _grace_period() -> float:
    return float(_power_config().get("RESUME_GRACE_PERIOD", _DEFAULT_GRACE_PERIOD))


def _max_suspend_duration() -> float:
    return float(_power_config().get("SUSPEND_MAX_DURATION", _DEFAULT_MAX_SUSPEND))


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
        "suspend_source": "",
        "suspend_since": 0.0,
        "suspend_until": 0.0,
        "grace_until": 0.0,
        "last_resume": 0.0,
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
        logger.info("Ignoring power state from previous boot")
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


def begin_suspend(source: str = "", max_duration_s: float | None = None) -> None:
    """Record that the system is about to enter suspend/Modern Standby.

    Args:
        source: A short description of where the notification came from.
        max_duration_s: Defensive upper bound after which the suspend state is
            cleared automatically (default from ``[power]`` configuration).
    """
    if not _power_config().get("SUSPEND_HANDLING", True):
        logger.info("Suspend handling disabled by configuration (%s)", source)
        return
    if max_duration_s is None:
        max_duration_s = _max_suspend_duration()
    now = time.monotonic()
    with _lock:
        state = _read_state()
        if state.get("suspended"):
            logger.debug("Suspend already active (source=%s)", source)
            return
        state["suspended"] = True
        state["suspend_source"] = source
        state["suspend_since"] = now
        state["suspend_until"] = now + float(max_duration_s) if max_duration_s else 0.0
        _write_state(state)
    logger.info("System suspend detected (source=%s)", source)


def end_suspend() -> None:
    """Clear the suspend state without starting a grace period."""
    with _lock:
        state = _read_state()
        if not state.get("suspended"):
            return
        state["suspended"] = False
        state["suspend_source"] = ""
        state["suspend_since"] = 0.0
        state["suspend_until"] = 0.0
        _write_state(state)
    logger.info("System suspend state cleared")


def notify_resume(duration_s: float | None = None) -> None:
    """Record that the system has just resumed from suspend/standby.

    Clears a pending suspend state and starts a grace period during which
    error driven shutdowns are suppressed while network, USB and serial
    resources come back.

    Args:
        duration_s: How long shutdown/escalation should be suppressed after the
            resume, in seconds. Defaults to ``[power] resume_grace_period``.
    """
    if duration_s is None:
        duration_s = _grace_period()
    now = time.monotonic()
    with _lock:
        state = _read_state()
        state["suspended"] = False
        state["suspend_source"] = ""
        state["suspend_since"] = 0.0
        state["suspend_until"] = 0.0
        state["last_resume"] = now
        state["grace_until"] = max(
            float(state.get("grace_until", 0) or 0),
            now + max(0.0, float(duration_s)),
        )
        _write_state(state)
    _resume_event.set()
    logger.info(
        "System resume detected; suppressing emergency shutdown for %d s",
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


def os_reports_suspended() -> bool | None:
    """Ask Windows whether the machine is currently suspended.

    Returns ``None`` if the state cannot be determined (non-Windows platforms
    or API failure). This is used at startup to discard a suspend state that
    was left in the state file while the service was not running.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes  # pylint: disable=import-outside-toplevel

        class SystemPowerStatus(ctypes.Structure):
            """Minimal SYSTEM_POWER_STATUS structure."""

            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = SystemPowerStatus()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(
            ctypes.byref(status)
        ):
            return None
        # SystemStatusFlag == 1 means the system is suspended.
        return bool(status.SystemStatusFlag)
    except Exception as exception:  # pylint: disable=broad-except
        logger.debug("Could not query system power status: %s", exception)
        return None


def reset_stale_suspend() -> None:
    """Discard a suspend state left behind while the service was stopped.

    The shared state file survives a service restart. If the machine is awake
    again when the service starts, the old suspend state must not pause the
    watchdogs indefinitely; instead a normal post-resume grace period is
    started. When the system is still suspended (or the state cannot be
    queried), the suspend state is kept.
    """
    state = _read_state()
    if not state.get("suspended"):
        return
    if os_reports_suspended() is not False:
        return
    now = time.monotonic()
    with _lock:
        state = _read_state()
        if not state.get("suspended") or os_reports_suspended() is not False:
            return
        state["suspended"] = False
        state["suspend_source"] = ""
        state["suspend_since"] = 0.0
        state["suspend_until"] = 0.0
        state["grace_until"] = max(
            float(state.get("grace_until", 0) or 0),
            now + _grace_period(),
        )
        _write_state(state)
    logger.info("Discarded stale suspend state found at service startup")


def is_suspended() -> bool:
    """Return True while the system is in the suspend/Modern Standby state."""
    state = _read_state()
    if not state.get("suspended"):
        return False
    suspend_until = float(state.get("suspend_until", 0) or 0)
    if suspend_until and time.monotonic() > suspend_until:
        logger.warning(
            "Suspend state exceeded its maximum duration; clearing it defensively"
        )
        end_suspend()
        return False
    return True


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
