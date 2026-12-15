#!/usr/bin/env python3
"""Wrapper to start SARAD Registration Server as Windows service

:Created:
    2021-10-21

:Author:
    | Michael Strey <strey@sarad.de>
"""

import ctypes
import multiprocessing
import os
import signal
import socket
import sys
import threading
from ctypes import wintypes

import servicemanager
import win32event
import win32service
import win32serviceutil

import regserver.main
from regserver.config import power_config
from regserver.power import begin_suspend, notify_resume
from regserver.shutdown import system_shutdown
from regserver.version import VERSION

WM_POWERBROADCAST = 0x0218
WM_QUIT = 0x0012
PBT_APMPOWERSTATUSCHANGE = 0x000A
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMECRITICAL = 0x0006
PBT_APMSUSPEND = 0x0004
PBT_POWERSETTINGCHANGE = 0x8013
DEVICE_NOTIFY_WINDOW_HANDLE = 0
DEVICE_NOTIFY_SERVICE_HANDLE = 1
DEVICE_NOTIFY_CALLBACK = 2
SERVICE_CONTROL_POWEREVENT = 0x0000000D

# https://learn.microsoft.com/windows-hardware/design/device-experiences/modern-standby
# GUID_LOW_POWER_EPOCH is delivered as PBT_POWERSETTINGCHANGE when the system
# enters/leaves the Modern Standby low-power phase. Data: 1=enter, 0=leave.
# Note: some sources name 54533251-... as the low-power-epoch GUID; others use
# d8742dcb-... We register both and log which one fires.
GUID_LOW_POWER_EPOCH = "{54533251-82be-4824-96c1-47b60b740d00}"
GUID_LOW_POWER_EPOCH_ALT = "{d8742dcb-3e6a-4b3c-b3ee-5b4334bbad20}"
GUID_CONSOLE_DISPLAY_STATE = "{6fe69556-704a-47a0-8f24-c28d936fda47}"
# Additional GUIDs registered for diagnostics only (no behavior change).
# They help correlate what Windows reports around lid-close/Modern Standby.
GUID_MONITOR_POWER_ON = "{02731015-4510-4526-99e6-e5a17ebd1aea}"
GUID_LIDSWITCH_STATE_CHANGE = "{ba3e0f55-0f3d-4d11-b0c5-f7d6d7a3f6c2}"
GUID_ACDC_POWER_SOURCE = "{5d3e9a59-e9d5-4b00-a6bd-ff34ff516548}"
GUID_SYSTEM_AWAYMODE = "{98a7f580-01f7-48aa-9c0f-44352c29e5c0}"
GUID_GLOBAL_USER_PRESENCE = "{786e8a1d-b427-4344-9207-09e70bdcbea9}"
GUID_ENERGY_SAVER_STATUS = "{e00958c0-c213-4ace-ac77-fecced2ee377}"
# GUID_SESSION_USER_PRESENCE ({3c0f4548-...}) intentionally omitted:
# RegisterPowerSettingNotification fails with ERROR_INVALID_PARAMETER (87)
# for Session-0 services on tested systems.
POWER_SETTING_GUIDS = {
    GUID_LOW_POWER_EPOCH.strip("{}").lower(): "low_power_epoch",
    GUID_LOW_POWER_EPOCH_ALT.strip("{}").lower(): "low_power_epoch_alt",
    GUID_CONSOLE_DISPLAY_STATE.strip("{}").lower(): "console_display_state",
    GUID_MONITOR_POWER_ON.strip("{}").lower(): "monitor_power_on",
    GUID_LIDSWITCH_STATE_CHANGE.strip("{}").lower(): "lidswitch_state_change",
    GUID_ACDC_POWER_SOURCE.strip("{}").lower(): "acdc_power_source",
    GUID_SYSTEM_AWAYMODE.strip("{}").lower(): "system_awaymode",
    GUID_GLOBAL_USER_PRESENCE.strip("{}").lower(): "global_user_presence",
    GUID_ENERGY_SAVER_STATUS.strip("{}").lower(): "energy_saver_status",
}


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", _GUID),
        ("DataLength", wintypes.DWORD),
        ("Data", ctypes.c_ubyte * 1),
    ]


class _DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS(ctypes.Structure):
    _fields_ = [
        ("Callback", ctypes.c_void_p),
        ("Context", ctypes.c_void_p),
    ]

try:
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _POWRPROF = ctypes.WinDLL("powrprof", use_last_error=True)
    _WNDPROCTYPE = ctypes.WINFUNCTYPE(
        wintypes.LPARAM,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )
    LRESULT = wintypes.LPARAM
    # ULONG CALLBACK DeviceNotifyCallbackRoutine(PVOID Context, ULONG Type, PVOID Setting)
    _POWER_NOTIFY_CALLBACK = ctypes.WINFUNCTYPE(
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
    )

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    def _configure_winapi():
        """Set explicit WinAPI prototypes.

        Without this, ctypes defaults to c_int (32-bit) for arguments and return
        values, which truncates HWND/HMODULE/LPARAM values on 64-bit Python and
        makes ctypes.get_last_error() unreliable for windll-loaded functions.
        """

        def _set(func, restype, argtypes):
            func.restype = restype
            func.argtypes = argtypes

        _set(_KERNEL32.GetModuleHandleW, wintypes.HMODULE, [wintypes.LPCWSTR])
        _set(_KERNEL32.GetCurrentThreadId, wintypes.DWORD, [])

        _set(_USER32.DefWindowProcW, LRESULT, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM])
        _set(_USER32.RegisterClassW, wintypes.ATOM, [ctypes.POINTER(_WNDCLASSW)])
        _set(
            _USER32.CreateWindowExW,
            wintypes.HWND,
            [
                wintypes.DWORD,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.DWORD,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.HWND,
                wintypes.HMENU,
                wintypes.HINSTANCE,
                wintypes.LPVOID,
            ],
        )
        _set(_USER32.GetMessageW, wintypes.BOOL, [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT])
        _set(_USER32.TranslateMessage, wintypes.BOOL, [ctypes.POINTER(wintypes.MSG)])
        _set(_USER32.DispatchMessageW, LRESULT, [ctypes.POINTER(wintypes.MSG)])
        _set(_USER32.PostThreadMessageW, wintypes.BOOL, [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM])
        _set(_USER32.PostMessageW, wintypes.BOOL, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM])
        _set(_USER32.DestroyWindow, wintypes.BOOL, [wintypes.HWND])

        for name, restype, argtypes in (
            ("RegisterSuspendResumeNotification", wintypes.HANDLE, [wintypes.HANDLE, wintypes.DWORD]),
            ("UnregisterSuspendResumeNotification", wintypes.BOOL, [wintypes.HANDLE]),
            ("RegisterPowerSettingNotification", wintypes.HANDLE, [wintypes.HANDLE, ctypes.POINTER(_GUID), wintypes.DWORD]),
            ("UnregisterPowerSettingNotification", wintypes.BOOL, [wintypes.HANDLE]),
        ):
            func = getattr(_USER32, name, None)
            if func is not None:
                _set(func, restype, argtypes)

        for name, restype, argtypes in (
            ("RegisterPowerSettingNotification", wintypes.HANDLE, [wintypes.HANDLE, ctypes.POINTER(_GUID), wintypes.DWORD]),
            ("UnregisterPowerSettingNotification", wintypes.BOOL, [wintypes.HANDLE]),
            ("PowerRegisterSuspendResumeNotification", wintypes.DWORD, [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]),
            ("PowerUnregisterSuspendResumeNotification", wintypes.DWORD, [wintypes.HANDLE]),
        ):
            func = getattr(_POWRPROF, name, None)
            if func is not None:
                _set(func, restype, argtypes)

    _configure_winapi()
except Exception:  # pragma: no cover - non-Windows import
    _USER32 = None
    _KERNEL32 = None
    _POWRPROF = None
    _WNDPROCTYPE = None
    _POWER_NOTIFY_CALLBACK = None
    _WNDCLASSW = None


class SaradRegistrationServer(win32serviceutil.ServiceFramework):
    """SaradRegistrationServer service"""

    _svc_name_ = "SaradRegistrationServer"
    _svc_display_name_ = "SARAD Registration Server"
    _svc_description_ = (
        "Provides connection to local and remote "
        + "measuring instruments from SARAD GmbH. "
        + VERSION
    )

    def __init__(self, args):
        win32serviceutil.ServiceFramework.__init__(self, args)
        self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
        self.worker_thread = threading.Thread(target=regserver.main.Main().main)
        threading.excepthook = self.custom_hook
        socket.setdefaulttimeout(60)
        self.stop_requested = False
        self.error_shutdown = False
        self._power_notify_handle = None
        self._power_setting_handles = []
        self._power_hwnd = None
        self._power_thread = None
        self._power_thread_id = None
        self._power_wndproc = None
        self._power_callback_handle = None
        self._power_callback_ref = None
        self._power_callback_params = None
        self._power_console_display_state = None
        self._power_global_user_presence = None
        self._heuristic_suspend_active = False

    def custom_hook(self, args):
        """Custom exception hook to handle exceptions that occured within threads."""
        servicemanager.LogErrorMsg(
            f"Unhandled thread exception in {args.thread}: {args.exc_value!r}"
        )
        if self.service_shutdown(with_error=True, fast=False):
            # Only abort the process when the shutdown was not suppressed
            # because the machine is suspended or just waking up.
            os.kill(os.getpid(), signal.SIGABRT)

    def GetAcceptedControls(self):
        """Override the base class so we can accept additional events."""
        rc = win32serviceutil.ServiceFramework.GetAcceptedControls(self)
        rc = rc | win32service.SERVICE_ACCEPT_PRESHUTDOWN
        rc = rc | win32service.SERVICE_ACCEPT_POWEREVENT
        return rc

    def service_shutdown(self, with_error, fast):
        """Shutdown of the Windows service.

        Returns:
            bool: True if the shutdown was initiated, False if it was suppressed.
        """
        shutdown_requested = system_shutdown(with_error=with_error, fast=fast)
        if not shutdown_requested:
            return False
        self.stop_requested = True
        self.error_shutdown = self.error_shutdown or bool(with_error)
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.hWaitStop)
        return True

    @staticmethod
    def _handle_power_event(event_type, source):
        """Map a Windows power broadcast event to shared suspend/resume state."""
        if not power_config.get("SUSPEND_HANDLING", True):
            return
        if event_type == PBT_APMSUSPEND:
            begin_suspend(source=source)
        elif event_type in (
            PBT_APMRESUMEAUTOMATIC,
            PBT_APMRESUMESUSPEND,
            PBT_APMRESUMECRITICAL,
        ):
            notify_resume(
                float(power_config.get("RESUME_GRACE_PERIOD", 300)),
                source=source,
            )

    def _power_callback_func(self, context, power_event, setting):
        # Callback may run on a system thread: keep it fast and defensive.
        try:
            event_type = int(power_event)
            servicemanager.LogInfoMsg(
                f"Power callback received: type={event_type} (0x{event_type:x}), setting={int(setting) if setting else 0}, context={int(context) if context else 0}"
            )
            self._handle_power_event(event_type, "service_callback")
        except Exception as exception:  # pylint: disable=broad-except
            try:
                servicemanager.LogErrorMsg(
                    f"Error handling power callback: {exception!r}"
                )
            except Exception:
                pass
        return 0

    @staticmethod
    def _guid_to_string(guid):
        return (
            f"{guid.Data1:08x}-{guid.Data2:04x}-{guid.Data3:04x}-"
            f"{bytes(guid.Data4[:2]).hex()}-{bytes(guid.Data4[2:]).hex()}"
        )

    @staticmethod
    def _normalize_guid(value):
        """Normalize a GUID value from pywin32/ctypes to lowercase string."""
        if value is None:
            return None
        import re

        if isinstance(value, str):
            text = value
        else:
            # pywintypes.IID / GUID-like objects
            for attr in ("Get",):
                getter = getattr(value, attr, None)
                if callable(getter):
                    try:
                        return SaradRegistrationServer._normalize_guid(getter())
                    except Exception:
                        pass
            # struct-like GUID with Data1..Data4
            if hasattr(value, "Data1") and hasattr(value, "Data4"):
                try:
                    return SaradRegistrationServer._guid_to_string(value).lower()
                except Exception:
                    pass
            text = str(value)

        text = text.strip().strip("{}").lower()
        # pywin32 may render as "IID('{...}')" / "PyIID('{...}')".
        match = re.search(
            r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            text,
        )
        if match:
            return match.group(1)
        if len(text) < 32:
            return None
        return text

    @staticmethod
    def _normalize_power_data(value):
        """Normalize POWERBROADCAST_SETTING.Data to int/hex payload."""
        if value is None:
            return None
        if isinstance(value, int):
            return int(value)
        if isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
        elif isinstance(value, (list, tuple)):
            try:
                raw = bytes(bytearray(int(x) & 0xFF for x in value))
            except Exception:
                return value
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped.isdigit():
                return int(stripped)
            return stripped
        else:
            # pywin32 may expose a buffer-like object
            try:
                raw = bytes(value)
            except Exception:
                return value
        if len(raw) == 4:
            return int.from_bytes(raw, byteorder="little", signed=False)
        if len(raw) == 1:
            return int(raw[0])
        if not raw:
            return None
        return raw.hex()

    @staticmethod
    def _parse_power_setting(event_data):
        """Parse POWERBROADCAST_SETTING from WM_POWERBROADCAST lParam or SCM data.

        For DEVICE_NOTIFY_SERVICE_HANDLE, pywin32 may pass a wrapped structure
        (with attributes) rather than a raw pointer integer.
        """
        if not event_data:
            return None, None

        # pywin32 service handler may pass (PowerSettingGUID, Data) tuple.
        if isinstance(event_data, (tuple, list)) and len(event_data) >= 2:
            guid = SaradRegistrationServer._normalize_guid(event_data[0])
            if guid:
                return guid, SaradRegistrationServer._normalize_power_data(event_data[1])

        # pywin32/win32serviceutil may pass an object with attributes.
        for guid_attr, data_attr in (
            ("PowerSetting", "Data"),
            ("powerSetting", "data"),
            ("GUID", "Data"),
        ):
            power_setting = getattr(event_data, guid_attr, None)
            data = getattr(event_data, data_attr, None)
            if power_setting is not None and data is not None:
                guid = SaradRegistrationServer._normalize_guid(power_setting)
                if guid:
                    return guid, SaradRegistrationServer._normalize_power_data(data)

        # dict-like payload
        if isinstance(event_data, dict):
            power_setting = event_data.get("PowerSetting") or event_data.get("powerSetting")
            data = event_data.get("Data") if "Data" in event_data else event_data.get("data")
            guid = SaradRegistrationServer._normalize_guid(power_setting)
            if guid:
                return guid, SaradRegistrationServer._normalize_power_data(data)

        # Raw pointer (WM_POWERBROADCAST / integer lpEventData)
        try:
            lparam = int(event_data)
        except Exception:
            return None, None
        if not lparam:
            return None, None
        try:
            setting = ctypes.cast(lparam, ctypes.POINTER(_POWERBROADCAST_SETTING)).contents
        except Exception:
            return None, None
        guid = SaradRegistrationServer._guid_to_string(setting.PowerSetting).lower()
        data_len = int(setting.DataLength)
        data_ptr = ctypes.cast(
            ctypes.addressof(setting) + _POWERBROADCAST_SETTING.Data.offset,
            ctypes.POINTER(ctypes.c_ubyte * data_len),
        ).contents
        raw = bytes(bytearray(data_ptr))
        if data_len == 4:
            value = int.from_bytes(raw, byteorder="little", signed=False)
        elif data_len == 1:
            value = int(raw[0])
        else:
            value = raw.hex()
        return guid, value

    def _handle_power_setting_change(self, lparam, source):
        """Handle PBT_POWERSETTINGCHANGE for Modern Standby related settings."""
        guid, value = self._parse_power_setting(lparam)
        if not guid:
            # Keep diagnostics: SCM delivery format differs across pywin32 builds.
            attrs = [
                attr
                for attr in ("PowerSetting", "Data", "powerSetting", "data", "GUID")
                if hasattr(lparam, attr)
            ]
            extra = f", attrs={attrs}" if attrs else ""
            servicemanager.LogInfoMsg(
                "Power setting change received but could not be parsed "
                f"(source={source}, data_type={type(lparam).__name__}{extra}, data={lparam!r})"
            )
            return
        name = POWER_SETTING_GUIDS.get(guid, guid)
        servicemanager.LogInfoMsg(
            f"Power setting change: {name}={value} (guid={guid}, source={source})"
        )
        if not power_config.get("SUSPEND_HANDLING", True):
            return

        if name in ("low_power_epoch", "low_power_epoch_alt"):
            # Data 1 = entering low power epoch (Modern Standby / S0 idle)
            # Data 0 = leaving low power epoch
            try:
                numeric = int(value)
            except Exception:
                servicemanager.LogInfoMsg(
                    f"Unexpected {name} value: {value!r} (guid={guid})"
                )
                return
            if numeric == 1:
                begin_suspend(source=f"{source}:{name}")
            elif numeric == 0:
                notify_resume(
                    float(power_config.get("RESUME_GRACE_PERIOD", 300)),
                    source=f"{source}:{name}",
                )
            else:
                servicemanager.LogInfoMsg(
                    f"Unexpected {name} value: {value!r} (guid={guid})"
                )
            return

        numeric = None
        if isinstance(value, int):
            numeric = value
        elif isinstance(value, str):
            try:
                numeric = int(value)
            except Exception:
                numeric = None

        if name == "console_display_state":
            # 0=off, 1=on, 2=dimmed
            if numeric is not None:
                self._power_console_display_state = numeric
        elif name == "global_user_presence":
            # USER_ACTIVITY_PRESENCE: 0=PowerUserPresent, 1=PowerUserNotPresent, 2=PowerUserInactive
            if numeric is not None:
                self._power_global_user_presence = numeric

        if name not in ("console_display_state", "global_user_presence"):
            return
        if not power_config.get("HEURISTIC_SUSPEND_FROM_DISPLAY_PRESENCE", True):
            return
        if (
            self._power_console_display_state is None
            or self._power_global_user_presence is None
        ):
            return

        display_off = self._power_console_display_state == 0
        display_on = self._power_console_display_state == 1
        user_present = self._power_global_user_presence == 0  # PowerUserPresent
        user_absent = self._power_global_user_presence in (
            1,
            2,
        )  # PowerUserNotPresent / PowerUserInactive

        if display_off and user_absent and not self._heuristic_suspend_active:
            self._heuristic_suspend_active = True
            servicemanager.LogInfoMsg(
                "Heuristic suspend condition met "
                f"(console_display_state={self._power_console_display_state}, "
                f"global_user_presence={self._power_global_user_presence}, source={source})"
            )
            begin_suspend(source=f"{source}:display_presence", heuristic=True)
            return

        if self._heuristic_suspend_active and (display_on or user_present):
            self._heuristic_suspend_active = False
            servicemanager.LogInfoMsg(
                "Heuristic resume condition met "
                f"(console_display_state={self._power_console_display_state}, "
                f"global_user_presence={self._power_global_user_presence}, source={source})"
            )
            notify_resume(
                float(power_config.get("RESUME_GRACE_PERIOD", 300)),
                source=f"{source}:display_presence",
            )

    def _register_service_power_setting_notifications(self):
        """Register GUID power settings with the SCM service handle.

        This is the supported path for Session-0 services (no HWND/message pump
        required). Notifications arrive as SERVICE_CONTROL_POWEREVENT /
        PBT_POWERSETTINGCHANGE in SvcOtherEx.
        """
        if _USER32 is None:
            return
        register = getattr(_USER32, "RegisterPowerSettingNotification", None)
        if register is None and _POWRPROF is not None:
            register = getattr(_POWRPROF, "RegisterPowerSettingNotification", None)
        if register is None:
            servicemanager.LogErrorMsg(
                "RegisterPowerSettingNotification not available"
            )
            return
        service_handle = getattr(self, "ssh", None) or getattr(self, "hWaitStop", None)
        if not service_handle:
            servicemanager.LogErrorMsg(
                "No service status handle available for power setting registration"
            )
            return
        import uuid

        for guid_str, name in POWER_SETTING_GUIDS.items():
            # bytes_le matches Windows GUID struct layout on little-endian systems.
            guid = _GUID.from_buffer_copy(
                ctypes.c_buffer(uuid.UUID(guid_str).bytes_le, 16)
            )
            handle = register(
                wintypes.HANDLE(int(service_handle)),
                ctypes.byref(guid),
                DEVICE_NOTIFY_SERVICE_HANDLE,
            )
            if not handle:
                servicemanager.LogErrorMsg(
                    f"RegisterPowerSettingNotification (service) failed for {name} ({guid_str}): "
                    f"{ctypes.get_last_error()}"
                )
            else:
                self._power_setting_handles.append(handle)
                servicemanager.LogInfoMsg(
                    f"Registered service power setting notification: {name} ({guid_str})"
                )

    def _register_power_callback_notifications(self):
        """Register a suspend/resume callback (diagnostic/alternative path).

        Uses PowerRegisterSuspendResumeNotification with
        DEVICE_NOTIFY_CALLBACK. On some S0 systems this can fire when
        PBT_APMSUSPEND / GUID_LOW_POWER_EPOCH do not.
        """
        if _POWRPROF is None or _POWER_NOTIFY_CALLBACK is None:
            servicemanager.LogInfoMsg(
                "Power callback notification not available on this platform"
            )
            return
        register = getattr(_POWRPROF, "PowerRegisterSuspendResumeNotification", None)
        if register is None:
            servicemanager.LogInfoMsg(
                "PowerRegisterSuspendResumeNotification not available"
            )
            return
        if self._power_callback_handle:
            return
        try:
            self._power_callback_ref = _POWER_NOTIFY_CALLBACK(self._power_callback_func)
            params = _DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS()
            params.Callback = ctypes.cast(self._power_callback_ref, ctypes.c_void_p)
            params.Context = 0
            self._power_callback_params = params
            handle = wintypes.HANDLE()
            status = register(
                DEVICE_NOTIFY_CALLBACK,
                ctypes.byref(params),
                ctypes.byref(handle),
            )
            # Win32 error code (ERROR_SUCCESS == 0)
            if int(status) != 0:
                self._power_callback_handle = None
                self._power_callback_ref = None
                self._power_callback_params = None
                servicemanager.LogErrorMsg(
                    f"PowerRegisterSuspendResumeNotification callback failed: {int(status)}"
                )
                return
            self._power_callback_handle = handle
            servicemanager.LogInfoMsg(
                "Registered power suspend/resume callback notification"
            )
        except Exception as exception:  # pylint: disable=broad-except
            self._power_callback_handle = None
            self._power_callback_ref = None
            self._power_callback_params = None
            servicemanager.LogErrorMsg(
                f"PowerRegisterSuspendResumeNotification callback exception: {exception!r}"
            )

    def _register_power_setting_notifications(self, hwnd):
        """Register for Modern Standby related power setting notifications on HWND."""
        register = getattr(_USER32, "RegisterPowerSettingNotification", None)
        if register is None and _POWRPROF is not None:
            register = getattr(_POWRPROF, "RegisterPowerSettingNotification", None)
        if register is None:
            servicemanager.LogErrorMsg(
                "RegisterPowerSettingNotification not available"
            )
            return
        import uuid

        for guid_str, name in POWER_SETTING_GUIDS.items():
            # bytes_le matches Windows GUID struct layout on little-endian systems.
            guid = _GUID.from_buffer_copy(
                ctypes.c_buffer(uuid.UUID(guid_str).bytes_le, 16)
            )
            handle = register(
                wintypes.HANDLE(hwnd), ctypes.byref(guid), DEVICE_NOTIFY_WINDOW_HANDLE
            )
            if not handle:
                servicemanager.LogErrorMsg(
                    f"RegisterPowerSettingNotification failed for {name} ({guid_str}): "
                    f"{ctypes.get_last_error()}"
                )
            else:
                self._power_setting_handles.append(handle)
                servicemanager.LogInfoMsg(
                    f"Registered power setting notification: {name} ({guid_str})"
                )

    def _start_power_notification_listener(self):
        """Register power notifications for the service.

        Primary, reliable channel for a Session-0 service:
        - RegisterPowerSettingNotification with DEVICE_NOTIFY_SERVICE_HANDLE so the
          SCM delivers PBT_POWERSETTINGCHANGE for GUID_LOW_POWER_EPOCH to
          SvcOtherEx/SvcCtrlHandlerEx. This does not depend on a message pump.

        Secondary (best effort): hidden window receiving WM_POWERBROADCAST, used
        for additional PBT_APM* suspend/resume signals when a window station is
        available.
        """
        if not power_config.get("SUSPEND_HANDLING", True):
            return
        self._register_service_power_setting_notifications()
        self._register_power_callback_notifications()
        if os.name != "nt" or _USER32 is None or _WNDPROCTYPE is None:
            servicemanager.LogInfoMsg(
                "Power notification window not available on this platform"
            )
            return
        if self._power_thread and self._power_thread.is_alive():
            return

        ready = threading.Event()
        self._power_wndproc = _WNDPROCTYPE(self._power_wndproc_func)

        def _pump():
            self._power_thread_id = _KERNEL32.GetCurrentThreadId()
            hinst = _KERNEL32.GetModuleHandleW(None)
            class_name = f"SaradRegServerPower{os.getpid()}"
            wndclass = _WNDCLASSW()
            wndclass.lpfnWndProc = self._power_wndproc
            wndclass.hInstance = hinst
            wndclass.lpszClassName = class_name
            atom = _USER32.RegisterClassW(ctypes.byref(wndclass))
            if not atom:
                err = ctypes.get_last_error()
                # ERROR_CLASS_ALREADY_EXISTS is harmless when reusing a name.
                if err != 1410:
                    servicemanager.LogErrorMsg(
                        f"RegisterClassW for power notifications failed: {err}"
                    )
                    ready.set()
                    return
            hwnd = _USER32.CreateWindowExW(
                0,
                class_name,
                class_name,
                0,
                0,
                0,
                0,
                0,
                None,  # HWND_MESSAGE would also be valid; hidden top-level is enough
                None,
                hinst,
                None,
            )
            if not hwnd:
                servicemanager.LogErrorMsg(
                    "CreateWindowExW for power notifications failed: "
                    f"{ctypes.get_last_error()}"
                )
                ready.set()
                return
            self._power_hwnd = hwnd
            notify = getattr(_USER32, "RegisterSuspendResumeNotification", None)
            if notify is None:
                servicemanager.LogErrorMsg(
                    "RegisterSuspendResumeNotification not available"
                )
            else:
                handle = notify(wintypes.HANDLE(hwnd), DEVICE_NOTIFY_WINDOW_HANDLE)
                if not handle:
                    servicemanager.LogErrorMsg(
                        "RegisterSuspendResumeNotification failed: "
                        f"{ctypes.get_last_error()}"
                    )
                else:
                    self._power_notify_handle = handle
                    servicemanager.LogInfoMsg(
                        "Registered suspend/resume notification window handle"
                    )
            self._register_power_setting_notifications(hwnd)
            ready.set()

            msg = wintypes.MSG()
            while _USER32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                _USER32.TranslateMessage(ctypes.byref(msg))
                _USER32.DispatchMessageW(ctypes.byref(msg))
            self._cleanup_power_notification_listener()

        self._power_thread = threading.Thread(
            target=_pump,
            name="power_notification_listener",
            daemon=True,
        )
        self._power_thread.start()
        ready.wait(timeout=5)

    def _power_wndproc_func(self, hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST:
            event_type = int(wparam)
            try:
                if event_type == PBT_POWERSETTINGCHANGE:
                    self._handle_power_setting_change(lparam, "service_notify")
                elif event_type == PBT_APMPOWERSTATUSCHANGE:
                    servicemanager.LogInfoMsg(
                        "Power broadcast: APM power status change (service_notify)"
                    )
                else:
                    servicemanager.LogInfoMsg(
                        f"Power broadcast received via notification window: {event_type} (0x{event_type:x})"
                    )
                    self._handle_power_event(event_type, "service_notify")
            except Exception as exception:  # pylint: disable=broad-except
                servicemanager.LogErrorMsg(
                    f"Error handling power notification: {exception!r}"
                )
            return 1
        return _USER32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _stop_power_notification_listener(self):
        hwnd = self._power_hwnd
        thread_id = self._power_thread_id
        if thread_id:
            _USER32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
        if hwnd:
            _USER32.PostMessageW(hwnd, WM_QUIT, 0, 0)
        thread = self._power_thread
        if thread and thread.is_alive():
            thread.join(timeout=5)
        self._power_thread = None
        self._power_thread_id = None

    def _cleanup_power_notification_listener(self):
        handle = self._power_notify_handle
        callback_handle = self._power_callback_handle
        setting_handles = list(self._power_setting_handles)
        hwnd = self._power_hwnd
        self._power_notify_handle = None
        self._power_callback_handle = None
        self._power_setting_handles = []
        self._power_hwnd = None
        unregister_setting = getattr(_USER32, "UnregisterPowerSettingNotification", None)
        if unregister_setting is None and _POWRPROF is not None:
            unregister_setting = getattr(_POWRPROF, "UnregisterPowerSettingNotification", None)
        for setting_handle in setting_handles:
            if unregister_setting is not None and not unregister_setting(setting_handle):
                servicemanager.LogErrorMsg(
                    "UnregisterPowerSettingNotification failed: "
                    f"{ctypes.get_last_error()}"
                )
        if callback_handle and _POWRPROF is not None:
            unregister_callback = getattr(
                _POWRPROF, "PowerUnregisterSuspendResumeNotification", None
            )
            if unregister_callback is not None:
                status = unregister_callback(callback_handle)
                if int(status) != 0:
                    servicemanager.LogErrorMsg(
                        f"PowerUnregisterSuspendResumeNotification failed: {int(status)}"
                    )
        # Keep callback objects alive until after unregister.
        self._power_callback_ref = None
        self._power_callback_params = None
        if handle:
            unregister = getattr(_USER32, "UnregisterSuspendResumeNotification", None)
            if unregister is not None and not unregister(handle):
                servicemanager.LogErrorMsg(
                    "UnregisterSuspendResumeNotification failed: "
                    f"{ctypes.get_last_error()}"
                )
        if hwnd:
            _USER32.DestroyWindow(hwnd)

    def SvcOtherEx(self, control, event_type, data):
        """All extra events are sent via SvcOtherEx (SvcOther remains as a
        function taking only the first args for backwards compat).

        Power events are logged and used as suspend/resume signals. Actual
        recovery is handled by the application main loop to survive Modern
        Standby (S0).
        """
        if control == win32service.SERVICE_CONTROL_PRESHUTDOWN:
            servicemanager.LogInfoMsg("Preshutdown event: Trying to shutdown service")
            self.service_shutdown(with_error=False, fast=False)
        elif control == SERVICE_CONTROL_POWEREVENT:
            if event_type == PBT_POWERSETTINGCHANGE:
                # Service control may deliver power setting changes as a
                # pywin32 structure/object (DEVICE_NOTIFY_SERVICE_HANDLE) or as
                # a raw pointer. Pass the original object through; the parser
                # handles both forms.
                servicemanager.LogInfoMsg(
                    "Power event: control=%s, type=%s (PBT_POWERSETTINGCHANGE), "
                    "data_type=%s, data=%r"
                    % (control, event_type, type(data).__name__, data)
                )
                self._handle_power_setting_change(data, "service")
            else:
                servicemanager.LogInfoMsg(
                    f"Power event: control={control}, type={event_type}, data={data}"
                )
                self._handle_power_event(event_type, "service")
                if event_type == PBT_APMSUSPEND:
                    servicemanager.LogInfoMsg(
                        "Suspend power event received; pausing volatile components"
                    )
                elif event_type in (
                    PBT_APMRESUMESUSPEND,
                    PBT_APMRESUMEAUTOMATIC,
                    PBT_APMRESUMECRITICAL,
                ):
                    servicemanager.LogInfoMsg(
                        "Resume power event received; recovery delegated to main loop"
                    )
        else:
            servicemanager.LogInfoMsg(
                f"Other service control event: control={control}, type={event_type}"
            )

    def SvcStop(self):
        """Function that will be performed on 'service stop'.

        Removes the flag file to cause the main loop to stop."""
        self.service_shutdown(with_error=False, fast=False)

    def SvcDoRun(self):
        """Function that will be performed on 'service start'.

        Starts the main function of the Registration Server"""
        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STARTED,
            (self._svc_name_, ""),
        )
        self._start_power_notification_listener()
        try:
            self.worker_thread.start()
            while True:
                rc = win32event.WaitForSingleObject(self.hWaitStop, 3000)
                if rc == win32event.WAIT_OBJECT_0:
                    break
                if not self.worker_thread.is_alive():
                    servicemanager.LogErrorMsg(
                        "SARAD Registration Server worker thread ended unexpectedly"
                    )
                    break

            if self.stop_requested and not self.error_shutdown:
                self.worker_thread.join(timeout=30)
                if self.worker_thread.is_alive():
                    servicemanager.LogErrorMsg(
                        "SARAD Registration Server worker did not stop in time"
                    )
                self.ReportServiceStatus(win32service.SERVICE_STOPPED)
                servicemanager.LogInfoMsg("SARAD Registration Server service stopped")
                return

            # Worker ended or requested an error shutdown: report a service
            # failure so SCM recovery (sc failure ... restart) can act.
            self.worker_thread.join(timeout=30)
            if self.worker_thread.is_alive():
                servicemanager.LogErrorMsg(
                    "SARAD Registration Server worker did not stop after error"
                )
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            try:
                servicemanager.LogErrorMsg(
                    "SARAD Registration Server service exited unexpectedly; "
                    "reporting failure for SCM recovery"
                )
            except Exception:
                pass
            win32event.SetEvent(self.hWaitStop)
            raise SystemExit(1)
        finally:
            self._stop_power_notification_listener()
            servicemanager.LogInfoMsg("SARAD Registration Server service run loop ended")


def main():
    """Main function of the SARAD Registration Server Service for Windows"""
    # Pyinstaller fix
    multiprocessing.freeze_support()
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(SaradRegistrationServer)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(SaradRegistrationServer)


if __name__ == "__main__":
    main()
