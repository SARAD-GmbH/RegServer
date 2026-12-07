#!/usr/bin/env python3
"""Wrapper to start SARAD Registration Server as Windows service

:Created:
    2021-10-21

:Author:
    | Michael Strey <strey@sarad.de>
"""

import multiprocessing
import os
import signal
import socket
import sys
import threading

import servicemanager
import win32event
import win32service
import win32serviceutil

import regserver.main
from regserver.config import power_config
from regserver.power import begin_suspend, notify_resume
from regserver.shutdown import system_shutdown
from regserver.version import VERSION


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

    def custom_hook(self, args):
        """Custom exception hook to handle exceptions that occured within threads."""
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
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.hWaitStop)
        return True

    def SvcOtherEx(self, control, event_type, data):
        """All extra events are sent via SvcOtherEx (SvcOther remains as a
        function taking only the first args for backwards compat).

        Power events are logged and used as resume hints only. Actual recovery is
        handled by the application main loop to survive Modern Standby (S0).
        """
        SERVICE_CONTROL_POWEREVENT = 0x0000000D
        PBT_APMSUSPEND = 0x0004
        PBT_APMRESUMECRITICAL = 0x0006
        PBT_APMRESUMESUSPEND = 0x0007
        PBT_APMRESUMEAUTOMATIC = 0x0012
        if control == win32service.SERVICE_CONTROL_PRESHUTDOWN:
            servicemanager.LogInfoMsg("Preshutdown event: Trying to shutdown service")
            self.service_shutdown(with_error=False, fast=False)
        elif control == SERVICE_CONTROL_POWEREVENT:
            servicemanager.LogInfoMsg(
                f"Power event: control={control}, type={event_type}, data={data}"
            )
            if event_type in (
                PBT_APMRESUMESUSPEND,
                PBT_APMRESUMEAUTOMATIC,
                PBT_APMRESUMECRITICAL,
            ):
                notify_resume(float(power_config.get("RESUME_GRACE_PERIOD", 300)))
                servicemanager.LogInfoMsg(
                    "Resume power event received; recovery delegated to main loop"
                )
            elif event_type == PBT_APMSUSPEND:
                begin_suspend(source="service")
                servicemanager.LogInfoMsg(
                    "Suspend power event received; pausing volatile components"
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
        self.worker_thread.start()
        win32event.WaitForSingleObject(self.hWaitStop, win32event.INFINITE)
        self.worker_thread.join(timeout=10)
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
