"""mDNS Advertiser -- actor to advertise instruments via mDNS (Zeroconf)

The mDNS Scheduler creates one Advertiser for every connected instrument.
The associated Redirector will be created by the Device Actor on Reservation.

:Created:
    2022-05-06

:Authors:
    | Michael Strey <strey@sarad.de>

"""

import socket
import time
from typing import override

from regserver.actor_messages import ActorType, OnlineStatusMsg
from regserver.base_actor import BaseActor
from regserver.config import lan_frontend_config, rest_frontend_config
from regserver.helpers import get_hostname, get_ip, short_id
from regserver.logger import logger
from regserver.power import shutdown_suppressed
from regserver.shutdown import is_flag_set, system_shutdown
from zeroconf import ServiceInfo, Zeroconf
from zeroconf._exceptions import (EventLoopBlocked, NonUniqueNameException,
                                  ServiceNameAlreadyRegistered)


class MdnsAdvertiserActor(BaseActor):
    # pylint: disable=too-many-instance-attributes
    """Actor to advertise a listening server socket via mDNS"""

    @override
    def __init__(self):
        super().__init__()
        self.actor_type = ActorType.ADVERTISER
        self.device_actor = None
        self.tcp_port = rest_frontend_config["API_PORT"]
        self.service = None
        self.service_name = ""
        self.instr_name = ""
        self.device_id = ""
        self.occupied = False
        self.virgin = True
        self.zeroconf = None
        retry_interval = 3
        self.my_ip = get_ip(ipv6=False)
        while is_flag_set()[0] and self.my_ip == "127.0.0.1":
            logger.warning("Waiting for network interface to come up...")
            time.sleep(retry_interval)
            self.my_ip = get_ip(ipv6=False)

    def receiveMsg_SetupMdnsAdvertiserActorMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for the initialisation message from MdnsScheduler"""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        try:
            self.zeroconf = Zeroconf(
                ip_version=lan_frontend_config["IP_VERSION"],
                interfaces=[self.my_ip, "127.0.0.1"],
            )
        except OSError:
            logger.error("No network -- %s", self.my_id)
            self.send(self.registrar, OnlineStatusMsg(online=False))
        self.device_actor = msg.device_actor
        self._subscribe_to_device_status_msg(self.device_actor)

    def receiveMsg_UpdateDeviceStatusMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for UpdateDeviceStatusMsg from Device Actor."""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        instr_id = short_id(msg.device_id)
        sarad_protocol = msg.device_id.split(".")[1]
        if msg.device_status.get("Identification", False):
            self.instr_name = msg.device_status["Identification"].get("Name", "")
        else:
            logger.error(
                "Something went wrong with the initialization of %s", msg.device_id
            )
            return
        self.service_name = f"{instr_id}.{sarad_protocol}"
        self.device_id = msg.device_id
        if msg.device_status.get("Reservation") is None:
            self.occupied = False
        else:
            self.occupied = msg.device_status["Reservation"].get("Active", False)
            if not self.virgin and self.zeroconf is not None:
                self.__update_service()
        if self.virgin and self.zeroconf is not None:
            try:
                self.__start_advertising()
            except NonUniqueNameException:
                logger.warning(
                    "%s is already availabel from another host in this LAN.",
                    msg.device_id,
                )
                self._kill_myself()

    @override
    def _kill_myself(self, register=True, resurrect=False):
        if self.service is not None:
            try:
                self.zeroconf.unregister_service(self.service)
                self.zeroconf.close()
            except Exception as exception:  # pylint: disable=broad-except
                logger.error(
                    "%s raised when trying to unregister Zeroconf service", exception
                )
        self._unsubscribe_from_device_status_msg(self.device_actor)
        super()._kill_myself(register=register, resurrect=resurrect)

    def __start_advertising(self):
        logger.debug("Start advertising %s", self.service_name)
        properties = {
            "VENDOR": "SARAD GmbH",
            "MODEL_ENC": self.instr_name,
            "SERIAL_SHORT": self.service_name,
            "DEVICE_ID": self.device_id,
            "OCCUPIED": self.occupied,
        }
        service_type = lan_frontend_config["TYPE"]
        self.service = ServiceInfo(
            service_type,
            f"{self.service_name}.{service_type}",
            port=self.tcp_port,
            weight=0,
            priority=0,
            properties=properties,
            server=get_hostname(self.my_ip),
            addresses=[socket.inet_aton(self.my_ip)],
        )
        self.register_service()

    def register_service(self):
        """Function for register_thread"""
        logger.debug("Register %s", self.device_id)
        try:
            self.zeroconf.register_service(self.service)
        except (EventLoopBlocked, AssertionError) as exception:
            logger.critical(
                "Exception in register_service of %s: %s", self.my_id, exception
            )
            if not shutdown_suppressed():
                system_shutdown()
            else:
                logger.warning(
                    "Deferring shutdown for %s during suspend/resume grace period",
                    self.my_id,
                )
        except NonUniqueNameException:
            logger.error(
                "%s %s in register_service",
                "NonUniqueNameException",
                self.service.name,
            )
            return
        except ServiceNameAlreadyRegistered:
            logger.error(
                "%s %s in register_service",
                "ServiceNameAlreadyRegistered",
                self.service.name,
            )
            return
        self.virgin = False
        self.__update_service()

    def __update_service(self):
        logger.debug(
            "Update service for %s: occupied = %s", self.device_id, self.occupied
        )
        if not self.virgin:
            properties = {
                "VENDOR": "SARAD GmbH",
                "MODEL_ENC": self.instr_name,
                "SERIAL_SHORT": self.service_name,
                "DEVICE_ID": self.device_id,
                "OCCUPIED": self.occupied,
            }
            service_type = lan_frontend_config["TYPE"]
            self.service = ServiceInfo(
                service_type,
                f"{self.service_name}.{service_type}",
                port=self.tcp_port,
                weight=0,
                priority=0,
                properties=properties,
                server=get_hostname(self.my_ip),
                addresses=[socket.inet_aton(self.my_ip)],
            )
            self.update_service()

    def update_service(self):
        """Function for update_thread"""
        logger.debug("Update %s", self.device_id)
        try:
            self.zeroconf.update_service(self.service)
        except (EventLoopBlocked, AssertionError) as exception:
            logger.critical(
                "Exception in update_service: %s, %s", exception, self.service
            )
        except NonUniqueNameException:
            logger.error(
                "NonUniqueNameException in update_service of %s. Service: %s",
                self.my_id,
                self.service,
            )

    def receiveMsg_ResumeMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Re-register mDNS service after system resume (IP/interface may change)."""
        logger.info("%s for %s from %s", msg, self.my_id, sender)
        try:
            old_zeroconf = self.zeroconf
            self.virgin = True
            self.my_ip = get_ip(ipv6=False)
            self.zeroconf = Zeroconf(
                ip_version=lan_frontend_config["IP_VERSION"],
                interfaces=[self.my_ip, "127.0.0.1"],
            )
            if old_zeroconf is not None:
                try:
                    old_zeroconf.close()
                except Exception:  # pylint: disable=broad-except
                    pass
            if self.service_name:
                self.__start_advertising()
        except Exception as exception:  # pylint: disable=broad-except
            logger.warning(
                "Could not refresh mDNS advertiser after resume: %s", exception
            )
