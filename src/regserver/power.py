"""Helpers to detect and handle system resume (Modern Standby / S0 Low Power Idle).

These helpers are intentionally dependency-free (only stdlib) so they can be
imported from both the Windows service wrapper and the regular application code
without creating import cycles.
"""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_resume_event = threading.Event()
_grace_until_monotonic: float = 0.0
_last_resume_monotonic: float = 0.0


def notify_resume(duration_s: float = 300) -> None:
    """Record that the system has just resumed from suspend/standby.

    Args:
        duration_s: How long shutdown/escalation should be suppressed after the
            resume, in seconds.
    """
    global _grace_until_monotonic, _last_resume_monotonic
    now = time.monotonic()
    with _lock:
        _last_resume_monotonic = now
        _grace_until_monotonic = max(_grace_until_monotonic, now + max(0, float(duration_s)))
    _resume_event.set()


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


def in_grace_period() -> bool:
    """Return True while post-resume recovery should suppress forced shutdowns."""
    with _lock:
        return time.monotonic() < _grace_until_monotonic


def grace_remaining() -> float:
    """Return remaining grace period in seconds (0 if inactive)."""
    with _lock:
        remaining = _grace_until_monotonic - time.monotonic()
    return remaining if remaining > 0 else 0.0


def last_resume_monotonic() -> float:
    """Return monotonic timestamp of the last resume notification (0 if none)."""
    with _lock:
        return _last_resume_monotonic
