"""Main executable when running as Registration Server

:Created:
    2020-09-30

:Authors:
    | Riccardo Förster <foerster@sarad.de>,
    | Michael Strey <strey@sarad.de>

"""

import os
import re
import shutil
import signal
import socket
import sys
import threading
import time
import traceback
from datetime import timedelta
from multiprocessing import (Process, cpu_count, freeze_support,
                             set_start_method)
from time import sleep
from typing import override

from serial.serialutil import SerialException  # type: ignore
from thespian.actors import ActorSystem  # type: ignore
from thespian.actors import Thespian_ActorStatus
from thespian.system.messages.status import Thespian_StatusReq  # type: ignore

from regserver.actor_messages import (Frontend, KillMsg, ResumeMsg, SetupMsg,
                                      TransportTechnology)
from regserver.config import (CONFIG_FILE, FRMT, PING_FILE_NAME, actor_config,
                              backend_config, config, frontend_config,
                              lan_backend_config, power_config,
                              rest_frontend_config)
from regserver.logdef import LOGFILENAME, logcfg
from regserver.logger import logger
from regserver.modules.backend.mdns.mdns_listener import ZeroconfWatchdog
from regserver.modules.frontend.modbus.modbus_rtu import ModbusRtu
from regserver.power import (consume_resume, is_suspended, notify_resume,
                             reset_at_startup, shutdown_suppressed,
                             suppression_reason)
from regserver.registrar import Registrar
from regserver.restapi import create_api_app
from regserver.shutdown import (is_flag_set, kill_processes, set_file_flag,
                                system_shutdown, write_ping_file)
from regserver.version import VERSION

if os.name == "posix":
    from gunicorn.app.base import BaseApplication

    from regserver.modules.backend.usb.unix_listener import UsbListener
else:
    from waitress import serve  # type: ignore

    from regserver.modules.backend.usb.win_listener import UsbListener

RETRY_DELAY = 2  # in seconds


class Main:
    """Main class to start and stop the RegServer"""

    def __init__(self):
        """Starting the RegServer

        * starts the actor system
        * starts the API thread
        * starts the MdnsListener
        * starts the Modbus RTU frontend
        """
        # =======================
        # Initialization of the actor system,
        # can be changed to a distributed system here.
        # =======================
        self.system = None
        self.usb_listener_thread = None
        self.api_process = None
        self.modbus_rtu = None
        self.lan_backend = None
        self.registrar_actor = None
        self._initialized = False
        self.init_log_file()
        # maybe there are processes left from last run
        self.kill_residual_processes(end_with_error=False)
        set_file_flag(True)
        self.hWaitStop = threading.Event()
        self.hWaitStop.clear()
        self._resume_recovering = False
        self._resume_recovery_thread = None
        self._suspend_active = False
        self._modbus_configured = Frontend.MODBUS_RTU in frontend_config

    def start(self):
        reset_at_startup()
        try:
            self.system = ActorSystem(
                systemBase=actor_config["systemBase"],
                capabilities=actor_config["capabilities"],
                logDefs=logcfg,
            )
        except Exception as exception:  # pylint: disable=broad-except
            logger.warning(exception)
            logger.info("Retry to start Actor System after %d s.", RETRY_DELAY)
            sleep(RETRY_DELAY)
            try:
                self.system = ActorSystem(
                    systemBase=actor_config["systemBase"],
                    capabilities=actor_config["capabilities"],
                    logDefs=logcfg,
                )
            except RuntimeError as inner_exception:
                logger.warning(inner_exception)
                logger.info("Falling back to multiprocQueueBase Actor implementation")
                capabilities = {
                    "Process Startup Method": actor_config["capabilities"].get(
                        "Process Startup Method"
                    )
                }
                actor_config["systemBase"] = "multiprocQueueBase"
                try:
                    self.system = ActorSystem(
                        systemBase=actor_config["systemBase"],
                        capabilities=capabilities,
                        logDefs=logcfg,
                    )
                except Exception as second_exception:  # pylint: disable=broad-except
                    logger.critical(second_exception)
                    raise RuntimeError(
                        "Actor system could not be started"
                    ) from second_exception
            except Exception as inner_exception:  # pylint: disable=broad-except
                logger.critical(inner_exception)
                raise RuntimeError(
                    "Actor system could not be started"
                ) from inner_exception
        try:
            self.registrar_actor = self.system.createActor(
                Registrar, globalName="registrar"
            )
            logger.info("Registrar actor = %s", self.registrar_actor)
            self.system.tell(
                self.registrar_actor,
                SetupMsg("registrar", "actor_system", None, None),
            )
        except Exception as exception:  # pylint: disable=broad-except
            logger.critical("Error creating the Registrar Actor: %s", exception)
            try:
                self.system.shutdown()
            except Exception as inner_exception:  # pylint: disable=broad-except
                logger.critical(
                    "Error when trying to shutdown the Actor system: %s",
                    inner_exception,
                )
            self.kill_residual_processes(end_with_error=False)
            port = int(actor_config["capabilities"]["Admin Port"])
            with socket.socket() as probe:
                probe.settimeout(1)
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    logger.critical("Admin port %d still occupied", port)
            raise RuntimeError("Actor system could not be started") from exception
        logger.debug("Actor system started.")
        # The Actor System must be started *before* the RestApi
        usb_listener = None
        if Frontend.REST in frontend_config:
            if os.name == "posix":
                options = {
                    "bind": f"0.0.0.0:{rest_frontend_config['API_PORT']}",
                    "workers": cpu_count() * 2 + 1,
                    "worker_class": "gevent",
                    "timeout": 60,
                    "loglevel": "info",
                }
                self.api_process = Process(
                    target=start_gunicorn,
                    args=(create_api_app, self.system, self.registrar_actor, options),
                    name="api_process",
                )
            else:
                self.api_process = threading.Thread(
                    target=start_waitress,
                    args=(self.system, self.registrar_actor),
                    name="api_thread",
                    daemon=True,
                )
            self.api_process.start()
        if Frontend.MODBUS_RTU in frontend_config:
            self._start_modbus()
        if TransportTechnology.LOCAL in backend_config:
            usb_listener = UsbListener(self.registrar_actor)
            self.usb_listener_thread = threading.Thread(
                target=usb_listener.run,
                name="usb_listener_thread",
                args=(self.hWaitStop,),
                daemon=True,
            )
            self.usb_listener_thread.start()
        if TransportTechnology.LAN in backend_config:
            self.lan_backend = ZeroconfWatchdog(
                self.registrar_actor, lan_backend_config["TYPE"], timeout_seconds=120
            )
            self.lan_backend.start()
        logger.info("The RegServer is up and running now.")
        self._initialized = True
        if os.name == "posix":
            threading.excepthook = self.custom_hook

    def fast_shutdown(self):
        """Shutdown the application in the fastest possible way."""
        self.hWaitStop.set()
        if (TransportTechnology.LOCAL in backend_config) and (
            self.usb_listener_thread is not None
        ):
            self.usb_listener_thread.join(timeout=1)
        if self.lan_backend is not None:
            logger.info("Shutdown MdnsListener")
            try:
                self.lan_backend.stop()
            except Exception as exception:  # pylint: disable=broad-except
                logger.critical(exception)
        self._stop_modbus()
        if (
            (Frontend.REST in frontend_config)
            and (self.api_process is not None)
            and (os.name == "posix")
        ):
            logger.info("Terminate REST-API")
            try:
                self.api_process.terminate()
                self.api_process.join(timeout=1)
                self.api_process.close()
            except Exception as exception:  # pylint: disable=broad-except
                logger.critical(exception)
        if self.system is not None:
            try:
                self.system.shutdown()
            except OSError as exception:
                logger.critical(exception)
        self.kill_residual_processes(end_with_error=True)
        if TransportTechnology.MQTT in backend_config:
            write_ping_file(PING_FILE_NAME, FRMT)
        logger.info("RegServer ended")
        raise SystemExit("Exit with error for automatic restart.")

    def shutdown(self, wait_some_time, registrar_is_down, with_error=True):
        # pylint: disable=too-many-branches
        """Shutdown application"""
        self.hWaitStop.set()
        if (TransportTechnology.LOCAL in backend_config) and (
            self.usb_listener_thread is not None
        ):
            self.usb_listener_thread.join(timeout=10)
        if self.lan_backend is not None:
            logger.info("Shutdown MdnsListener")
            try:
                self.lan_backend.stop()
            except Exception as exception:  # pylint: disable=broad-except
                logger.critical(exception)
        self._stop_modbus()
        if (
            (Frontend.REST in frontend_config)
            and (self.api_process is not None)
            and (os.name == "posix")
        ):
            logger.info("Terminate REST-API")
            try:
                self.api_process.terminate()
                self.api_process.join(timeout=10)
                self.api_process.close()
            except Exception as exception:  # pylint: disable=broad-except
                logger.critical(exception)
        if wait_some_time:
            logger.debug("Wait for 10 sec before shutting down RegServer.")
            sleep(10)
        logger.info("Terminate the actor system")
        if registrar_is_down or self.system is None or self.registrar_actor is None:
            logger.warning("Registrar actor already died from emergency shutdown")
        else:
            try:
                response = self.system.ask(
                    self.registrar_actor, KillMsg(), timeout=timedelta(seconds=15)
                )
            except ConnectionResetError:
                response = None
            if response:
                logger.info("Registrar actor terminated successfully")
            else:
                logger.error("KillMsg to Registrar returned with %s", response)
        if self.system is not None:
            try:
                self.system.shutdown()
            except OSError as exception:
                logger.critical(exception)
        self.kill_residual_processes(end_with_error=with_error)
        if (not wait_some_time) and (TransportTechnology.MQTT in backend_config):
            write_ping_file(PING_FILE_NAME, FRMT)
        if with_error:
            logger.info("RegServer will exit with error to be restarted automatically")
            raise SystemExit("Exit with error for automatic restart.")
        logger.info("RegServer ended gracefully")

    def kill_residual_processes(self, end_with_error=True):
        """Kill RegServer processes. OS independent."""
        thread_still_alive = True
        k = 10
        while thread_still_alive and k:
            sleep(0.2)
            k = k - 1
            thread_still_alive = False
            for thread in threading.enumerate():
                if thread.name != "MainThread":
                    thread_still_alive = True
                    if thread_still_alive and not k:
                        logger.warning(
                            "Thread still alive before killing: %s", thread.name
                        )
        if end_with_error:
            logger.info("Trying to kill residual processes. Fingers crossed!")
        if os.name == "posix":
            process_regex = "sarad_registrat"
        elif os.name == "nt":
            process_regex = "regserver-service.exe"
        else:
            process_regex = ""
        exception = kill_processes(process_regex)
        if exception is not None:
            logger.critical(exception)
            logger.critical("There might be residual processes.")
            if os.name == "posix":
                logger.info("Consider using 'ps ax' to investigate!")
            if os.name == "nt":
                logger.info("Inspect Task Manager to investigate!")
        for thread in threading.enumerate():
            if thread.name != "MainThread":
                logger.warning("Thread still alive after killing: %s", thread.name)

    def _start_modbus(self):
        """Create and start the Modbus RTU frontend (best effort)."""
        if not self._modbus_configured:
            return
        try:
            self.modbus_rtu = ModbusRtu(self.registrar_actor)
            self.modbus_rtu.start()
        except SerialException as exception:
            logger.error("Modbus RTU not functional: %s", exception)
        except Exception as exception:  # pylint: disable=broad-except
            logger.error("Could not start Modbus RTU: %s", exception)

    def _stop_modbus(self):
        """Stop the Modbus RTU frontend and release the serial port."""
        if self.modbus_rtu is None:
            return
        logger.info("Terminate ModbusRtu")
        try:
            self.modbus_rtu.stop()
        except Exception as exception:  # pylint: disable=broad-except
            logger.warning("Could not stop Modbus RTU: %s", exception)
        self.modbus_rtu = None

    def pause_components(self):
        """Quiesce components that rely on volatile network/serial resources.

        Called while the system is suspended (Modern Standby). The components
        are reinitialized by ``recover_after_resume()``.
        """
        self._stop_modbus()
        if self.lan_backend is not None:
            logger.info("Pausing Zeroconf listener during suspend")
            try:
                if hasattr(self.lan_backend, "pause"):
                    self.lan_backend.pause()
                else:
                    self.lan_backend.stop()
            except Exception as exception:  # pylint: disable=broad-except
                logger.warning("Could not pause Zeroconf listener: %s", exception)

    def outer_watchdog(self, number_of_trials=0) -> bool:
        """Checks the existance of the Registrar Actor.

        Args:
        registrar_address: Actor address of the Registrar
        number_of_trials: number of attempts to reach the Actor

        Returns:
        True if the Registrar is alive.
        """
        if self.system is None:
            return False
        registrar_is_down = False
        attempts_left = number_of_trials
        while attempts_left:
            logger.debug("Run outer watchdog")
            registrar_is_down = False
            with self.system.private() as registrar_status:
                try:
                    # logger.debug("Noch da John Maynard?")
                    reply = registrar_status.ask(
                        self.registrar_actor,
                        Thespian_StatusReq(),
                        timeout=timedelta(seconds=5),
                    )
                except OSError as exception:
                    logger.critical("We are offline. OSError: %s.", exception)
                    registrar_is_down = True
                except RuntimeError as exception:
                    logger.critical("RuntimeError: %s.", exception)
                    registrar_is_down = True
                except Exception as exception:  # pylint: disable=broad-except
                    logger.critical("Exception: %s.", exception)
                    registrar_is_down = True
            if registrar_is_down:
                attempts_left = 0  # don't retry, stop it!
            else:
                if isinstance(reply, Thespian_ActorStatus):
                    # logger.debug("Aye Sir!")
                    attempts_left = 0
                    registrar_is_down = False
                else:
                    attempts_left = attempts_left - 1
                    logger.error(
                        "Registrar replied %s instead of Thespian_ActorStatus.",
                        reply,
                    )
                    logger.error(
                        "%d of %d attempts left.",
                        attempts_left,
                        number_of_trials,
                    )
                    sleep(0.5)
                    registrar_is_down = True
        return not registrar_is_down

    def custom_hook(self, args):
        """Custom exception hook to handle exceptions that occured within threads."""
        logger.critical("Thread %s failed with %s", args.thread, args.exc_value)
        formatted_exception = traceback.format_exception(
            args.exc_type, args.exc_value, args.exc_traceback
        )
        logger.critical("Traceback: %s", formatted_exception)
        reason = suppression_reason()
        if reason:
            logger.warning(
                "[custom_hook] Deferring thread failure handling during %s", reason
            )
            return
        if (
            args.exc_type == OSError
            and ("ServiceBrowser" in args.thread)
            and getattr(self, "lan_backend", None)
            and self._initialized
        ):
            logger.info("[custom_hook] Restart ServiceBrowser")
            self.lan_backend.restart()
        elif self._initialized:
            logger.info("[custom_hook] emergency shutdown")
            system_shutdown(with_error=True)

    def init_log_file(self):
        """Store the old log file and start a new one"""
        for i in sorted(range(1, config["NR_OF_LOG_FILES"]), reverse=True):
            if os.path.exists(f"{LOGFILENAME}.{i}"):
                shutil.copy2(f"{LOGFILENAME}.{i}", f"{LOGFILENAME}.{i + 1}")
        if os.path.exists(LOGFILENAME):
            shutil.copy2(LOGFILENAME, f"{LOGFILENAME}.1")
        try:
            with open(LOGFILENAME, "w", encoding="utf8") as _:
                logger.info("SARAD Registration Server %s", VERSION)
                logger.info("Configuration taken from %s", CONFIG_FILE)
                logger.info("Log entries go to %s", LOGFILENAME)
        except Exception:  # pylint: disable=broad-except
            logger.error("Initialization of log file failed.")

    def _should_abort_recovery(self) -> bool:
        """Return True when post-resume recovery must stop immediately."""
        if not is_flag_set()[0]:
            logger.info("Stopping post-resume recovery because shutdown was requested")
            return True
        if is_suspended():
            logger.info("Stopping post-resume recovery because system is suspended")
            return True
        return False

    def _run_resume_recovery(self):
        """Rebuild volatile state after system resume (Modern Standby / S0)."""
        try:
            logger.info("Starting post-resume recovery")
            # Wait for network to come back (DHCP / Wi-Fi may need a moment).
            deadline = time.monotonic() + 60
            ip_addr = "127.0.0.1"
            while time.monotonic() < deadline:
                if self._should_abort_recovery():
                    return
                try:
                    from regserver.helpers import get_ip

                    ip_addr = get_ip(ipv6=False)
                except Exception as exception:  # pylint: disable=broad-except
                    logger.debug("get_ip failed during resume recovery: %s", exception)
                    ip_addr = "127.0.0.1"
                if ip_addr != "127.0.0.1":
                    break
                sleep(2)
            logger.info("Post-resume network check: ip=%s", ip_addr)
            if self._should_abort_recovery():
                return

            if self.lan_backend is not None:
                logger.info("Restarting Zeroconf listener after resume")
                try:
                    if hasattr(self.lan_backend, "trigger_restart"):
                        self.lan_backend.trigger_restart()
                    else:
                        self.lan_backend.restart()
                except Exception as exception:  # pylint: disable=broad-except
                    logger.warning("Could not restart Zeroconf listener: %s", exception)

            if self._should_abort_recovery():
                return

            # ResumeMsg is forwarded by the Registrar to the Cluster actor and
            # the mDNS scheduler. Those handle the rescan and the recreation of
            # the advertisers. Do not trigger additional rescans here; doing so
            # causes a storm of actor removals during the wake-up phase.

            self._stop_modbus()
            if self._should_abort_recovery():
                return
            self._start_modbus()

            logger.info("Post-resume recovery finished")
        except Exception as exception:  # pylint: disable=broad-except
            logger.warning("Post-resume recovery failed: %s", exception)
        finally:
            self._resume_recovering = False

    def recover_after_resume(self):
        """Start non-blocking post-resume recovery."""
        if not power_config.get("RESUME_RECOVERY", True):
            logger.info("Resume recovery disabled by configuration")
            return
        if self._resume_recovering and self._resume_recovery_thread and self._resume_recovery_thread.is_alive():
            logger.debug("Resume recovery already in progress")
            return
        self._resume_recovering = True
        self._resume_recovery_thread = threading.Thread(
            target=self._run_resume_recovery,
            name="resume_recovery",
            daemon=True,
        )
        self._resume_recovery_thread.start()

    def main(self):
        """Main function of the Registration Server"""
        self.start()
        logger.debug("Starting the main loop")
        wait_some_time = False
        interval = actor_config["OUTER_WATCHDOG_INTERVAL"]
        last_trial = time.monotonic()
        registrar_is_down = False
        last_loop = time.monotonic()
        resume_threshold = float(power_config.get("RESUME_DETECTION_THRESHOLD", 60))
        resume_grace = float(power_config.get("RESUME_GRACE_PERIOD", 300))
        while is_flag_set()[0]:
            now = time.monotonic()
            gap = now - last_loop
            if gap > resume_threshold:
                logger.info(
                    "Detected time jump of %.1f s (possible suspend/resume). "
                    "No prior suspend event observed in this process; starting recovery "
                    "instead of emergency shutdown.",
                    gap,
                )
                notify_resume(resume_grace, source="main_jump")
            last_loop = now

            if is_suspended():
                if not self._suspend_active:
                    self._suspend_active = True
                    logger.info(
                        "System is suspended; pausing watchdogs and volatile components"
                    )
                    self.pause_components()
                # Keep the watchdog from firing immediately after resume.
                last_trial = time.monotonic()
                sleep(1)
                continue
            self._suspend_active = False

            if consume_resume():
                if self.registrar_actor is not None and self.system is not None:
                    try:
                        self.system.tell(self.registrar_actor, ResumeMsg())
                    except Exception as exception:  # pylint: disable=broad-except
                        logger.warning(
                            "Could not forward ResumeMsg to registrar: %s", exception
                        )
                self.recover_after_resume()
                # Give actors time to settle before watchdog judgement.
                last_trial = time.monotonic()

            # During the post-resume grace period the outer watchdog must not
            # judge the actor system while network and actors are settling.
            if shutdown_suppressed():
                last_trial = time.monotonic()
                sleep(1)
                continue

            if (now - last_trial) > interval:
                registrar_is_down = not self.outer_watchdog(
                    number_of_trials=actor_config["OUTER_WATCHDOG_TRIALS"],
                )
                last_trial = time.monotonic()
            else:
                registrar_is_down = False
            if registrar_is_down:
                logger.critical(
                    "No status response from Registrar Actor. -> Emergency shutdown."
                )
                system_shutdown()
            sleep(1)
        if is_flag_set()[2]:
            self.fast_shutdown()
        else:
            self.shutdown(
                wait_some_time,
                registrar_is_down,
                with_error=is_flag_set()[1],
            )


if os.name == "posix":

    class StandaloneApplication(BaseApplication):
        """Create a Gunicorn class."""

        @override
        def __init__(self, app_factory, actor_system, registrar, options=None):
            self.options = options or {}
            self.app_factory = app_factory
            self.registrar = registrar
            self.actor_system = actor_system
            super().__init__()

        @override
        def init(self, parser, opts, args):
            """Do nothing"""

        @override
        def load_config(self):
            """Load configuration into Gunicorn format"""
            gunicorn_config = {
                key: value
                for key, value in self.options.items()
                if key in self.cfg.settings and value is not None
            }
            for key, value in gunicorn_config.items():
                self.cfg.set(key.lower(), value)

        @override
        def load(self):
            """Returns the Flask app to the Gunicorn worker."""
            return self.app_factory(self.actor_system, self.registrar)

    def start_gunicorn(app_factory, actor_system, registrar, options):
        """Start the Gunicorn webserver for the REST API

        This function will never come back and must be started in a separate
        process.

        """
        StandaloneApplication(app_factory, actor_system, registrar, options).run()


def start_waitress(actor_system, registrar):
    """Start the Waitress webserver for the REST API

    This function will never come back and must be started in a separate
    thread.

    """
    wait_before_restart = rest_frontend_config.get("WAIT_BEFORE_RESTART", 60)
    port = rest_frontend_config["API_PORT"]
    try:
        logger.info("Starting API at port %d", port)
        serve(
            create_api_app(actor_system, registrar),
            listen=f"*:{port}",
            threads=24,
            connection_limit=200,
        )
    except OSError as exception:
        logger.critical(exception)
        sleep(wait_before_restart)


def signal_handler(_sig, _frame):
    """On Ctrl+C: stop main loop

    The signal handler removes the flag file. This will cause the main
    loop to stop and call the `shutdown()` method of `Main()`."""
    system_shutdown(with_error=False)


def wait_for_termination():
    """Wait until all RegServer processes are terminated. OS independent."""
    if os.name == "posix":
        process_regex = "sarad_registrat"
    elif os.name == "nt":
        process_regex = "regserver-service.exe"
    else:
        return
    still_alive = True
    while still_alive:
        if os.name == "posix":
            try:
                my_pid = os.getpid()
                pids = []
                for line in os.popen(
                    "ps ax | grep -E -i " + process_regex + " | grep -v -E 'grep|pdm'"
                ):
                    fields = line.split()
                    pid = int(fields[0])
                    if pid != my_pid:
                        pids.append(pid)
                still_alive = bool(pids)
            except Exception:  # pylint: disable=broad-except
                still_alive = False
        elif os.name == "nt":
            try:
                my_pid = os.getpid()
                pids = []
                index = 0
                for line in (
                    os.popen("wmic process get description, processid")
                    .read()
                    .split("\n\n")
                ):
                    fields = re.split(r"\s{2,}", line)
                    if index and (fields != [""]):  # omit header and bottom lines
                        process = fields[0]
                        pid = int(fields[1])
                        if (pid != my_pid) and (process == process_regex):
                            pids.append(pid)
                    index = index + 1
                still_alive = bool(pids)
            except Exception:  # pylint: disable=broad-except
                still_alive = False
        if still_alive:
            sleep(0.5)


def main():
    """Starting the RegServer"""
    if os.name == "posix":
        set_start_method("fork")
    # Pyinstaller fix
    freeze_support()
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    if len(sys.argv) < 2:
        start_stop = "start"
    else:
        start_stop = sys.argv[1]
    if start_stop == "stop":
        system_shutdown(with_error=False, fast=False)
        wait_for_termination()
        return
    if start_stop == "kill":
        system_shutdown(with_error=False, fast=True)
        wait_for_termination()
        return
    if start_stop == "start":
        Main().main()
    else:
        print("Usage: <program> start|stop|kill")


if __name__ == "__main__":
    main()
