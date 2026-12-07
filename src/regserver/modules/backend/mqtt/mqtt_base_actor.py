"""Base actor for all actors accessing the MQTT broker

:Created:
    2022-02-04

:Authors:
    | Michael Strey <strey@sarad.de>

"""

import os
import socket
import ssl
import time
from datetime import datetime, timedelta
from threading import Thread
from typing import override

import paho.mqtt.client as MQTT  # type: ignore
from regserver.actor_messages import Frontend, TransportTechnology
from regserver.base_actor import BaseActor
from regserver.config import (FRMT, PING_FILE_NAME, backend_config,
                              frontend_config, mqtt_config,
                              mqtt_frontend_config)
from regserver.logger import logger
from regserver.power import is_suspended, shutdown_suppressed
from regserver.shutdown import is_flag_set, system_shutdown, write_ping_file


class MqttBaseActor(BaseActor):
    # pylint: disable=too-many-instance-attributes
    """Actor interacting with a new device"""

    @override
    def __init__(self):
        super().__init__()
        self.mqttc: MQTT.Client
        self.is_connected = False
        self.group: str = ""
        self.connect_thread = Thread(
            target=self._connect,
            daemon=True,
        )
        self.next_method = None
        self.qos = mqtt_config["QOS"]
        self.last_pingresp = datetime.now()
        self.is_id = ""
        self._tls_configured = False

    @override
    def _kill_myself(self, register=True, resurrect=False):
        try:
            if self.connect_thread.is_alive():
                self.connect_thread.join(timeout=0.5)
        except RuntimeError:
            pass
        if self.is_connected:
            logger.debug("Disconnect from MQTT broker")
            self.mqttc.disconnect()
        else:
            logger.debug("Already disconnected")
        logger.debug("Stop the MQTT thread")
        self.mqttc.loop_stop()
        logger.info("%s: Client loop stopped", self.my_id)
        super()._kill_myself(register=register, resurrect=resurrect)

    def _clean_session(self) -> bool:
        """Read datetime from ping file and compare with currrent time.

        Returns:
            True, if MQTT client shall be started as clean session"""
        if (TransportTechnology.MQTT in backend_config) or (
            Frontend.MQTT in frontend_config
        ):
            logger.info("Checking %s", PING_FILE_NAME)
            try:
                with open(PING_FILE_NAME, encoding="utf8") as pingfile:
                    finished_at = datetime.strptime(pingfile.read(), FRMT)
            except FileNotFoundError:
                logger.warning("No Ping file from last run. -> Clean session")
                return True
            now = datetime.utcnow()
            if (now - finished_at) > timedelta(seconds=60):
                logger.info("Clean session")
                return True
            logger.info("Persistent connection")
            return False
        return False

    def receiveMsg_PrepareMqttActorMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for PrepareMqttActorMsg from MQTT Listener"""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        self.is_id = msg.client_id
        self.mqttc = MQTT.Client(
            MQTT.CallbackAPIVersion.VERSION2,
            client_id=msg.client_id,
            clean_session=self._clean_session(),
        )
        self.group = msg.group
        self.mqttc.on_connect = self.on_connect
        self.mqttc.on_disconnect = self.on_disconnect
        self.mqttc.on_message = self.on_message
        self.mqttc.on_log = self.on_log

    def receiveMsg_MqttConnectMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Connect the MQTT client"""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        self.wakeupAfter(timedelta(seconds=0.5), payload="connect")
        self.connect_thread.start()
        self.wakeupAfter(timedelta(seconds=50), payload="watchdog")

    def receiveMsg_MqttSubscribeMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for MqttSubscribeMsg from MQTT Device Actor (child)"""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        for subscription in msg.sub_info:
            self.mqttc.subscribe(subscription[0], subscription[1])

    def receiveMsg_MqttUnsubscribeMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for MqttUnsubscribeMsg from MQTT Device Actor (child)"""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        for topic in msg.topics:
            self.mqttc.unsubscribe(topic)

    def receiveMsg_MqttPublishMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for MqttPublishMsg from MQTT Device Actor (child)"""
        logger.debug("%s for %s from %s", msg, self.my_id, sender)
        self.mqttc.publish(
            topic=msg.topic, payload=msg.payload, qos=msg.qos, retain=msg.retain
        )

    def receiveMsg_WakeupMessage(self, msg, sender):
        # pylint: disable=invalid-name
        """Handler for WakeupMessage"""
        logger.debug("Wakeup %s, payload = %s from %s", self.my_id, msg.payload, sender)
        if msg.payload == "connect":
            if self.next_method is None:
                self.wakeupAfter(timedelta(seconds=0.5), payload=msg.payload)
            else:
                self.next_method()
                self.next_method = None
        if msg.payload == "watchdog" and is_flag_set()[0]:
            if shutdown_suppressed():
                logger.debug(
                    "%s: MQTT watchdog inactive during suspend/resume grace period",
                    self.my_id,
                )
                self.wakeupAfter(timedelta(seconds=50), payload="watchdog")
                return
            if mqtt_frontend_config["REBOOT_AFTER"]:
                if (datetime.now() - self.last_pingresp) > (
                    timedelta(minutes=mqtt_frontend_config["REBOOT_AFTER"])
                ):
                    logger.critical(
                        "%s: No PINGRESP. MQTT client or MQTT broker stopped working."
                        + "Reboot!",
                        self.my_id,
                    )
                    if mqtt_frontend_config["RESTART_INSTEAD_OF_REBOOT"]:
                        system_shutdown()
                    else:
                        os.system("reboot")
            self.wakeupAfter(timedelta(seconds=50), payload="watchdog")

    def _connect(self):
        """Try to connect the MQTT broker

        Retry forever with RETRY_INTERVAL,
        if there is a chance that the connection can be established.
        Give up, if TLS files are not available.
        """
        retry_interval = mqtt_config["RETRY_INTERVAL"]
        while is_flag_set()[0]:
            if is_suspended():
                logger.debug(
                    "%s: MQTT connection attempts paused during suspend", self.my_id
                )
                time.sleep(retry_interval)
                continue
            mqtt_broker = mqtt_config["MQTT_BROKER"]
            port = mqtt_config["PORT"]
            try:
                logger.debug(
                    "%s attempting to connect to broker %s: %s",
                    self.my_id,
                    mqtt_broker,
                    port,
                )
                if mqtt_config["TLS_USE_TLS"] and not self._tls_configured:
                    ca_certs = os.path.expanduser(mqtt_config["TLS_CA_FILE"])
                    certfile = os.path.expanduser(mqtt_config["TLS_CERT_FILE"])
                    keyfile = os.path.expanduser(mqtt_config["TLS_KEY_FILE"])
                    logger.debug(
                        "%s setting up TLS: %s | %s | %s",
                        self.my_id,
                        ca_certs,
                        certfile,
                        keyfile,
                    )
                    context = ssl.create_default_context(
                        ssl.Purpose.SERVER_AUTH, cafile=ca_certs
                    )
                    context.minimum_version = ssl.TLSVersion.TLSv1_2
                    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
                    context.verify_mode = ssl.CERT_REQUIRED
                    context.load_cert_chain(certfile=certfile, keyfile=keyfile)

                    self.mqttc.tls_set_context(context)
                    self._tls_configured = True

                self.mqttc.connect(
                    mqtt_broker, port=int(port), keepalive=mqtt_config["KEEPALIVE"]
                )
                self.next_method = self._connected
                return
            except FileNotFoundError:
                logger.critical(
                    "%s cannot find files expected in %s, %s, %s",
                    self.my_id,
                    mqtt_config["TLS_CA_FILE"],
                    mqtt_config["TLS_CERT_FILE"],
                    mqtt_config["TLS_KEY_FILE"],
                )
                if Frontend.MQTT in frontend_config:
                    logger.critical(
                        "%s cannot live without MQTT broker. -> Emergency shutdown",
                        self.my_id,
                    )
                    system_shutdown()
                else:
                    logger.warning("%s proceeding without MQTT.", self.my_id)
                    self.next_method = self._kill_myself
                self.is_connected = False
                return
            except socket.gaierror as exception:
                logger.error(
                    "%s is offline and can handle only local instruments.",
                    self.my_id,
                )
                logger.info(
                    "Check your network connection and IP address in config_<os>.toml!"
                )
                connect_exception: OSError | socket.gaierror = exception
            except OSError as exception:  # pylint: disable=broad-except
                logger.error(
                    "%s on %s. Check port in config_<os>.toml!", exception, self.my_id
                )
                connect_exception = exception
            if is_flag_set()[0]:
                logger.error(
                    "%s will be retrying after %d seconds: %s",
                    self.my_id,
                    retry_interval,
                    connect_exception,
                )
                time.sleep(retry_interval)
            else:
                logger.info("%s giving up on connecting to MQTT broker.", self.my_id)

    def _connected(self):
        """Do everything that can only be done if the MQTT client is connected."""
        self.mqttc.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):
        # pylint: disable=[unused-argument, too-many-positional-arguments, too-many-arguments]
        """Will be carried out when the client connected to the MQTT broker."""
        if reason_code == "Success":
            self.is_connected = True
            self.last_pingresp = datetime.now()
            logger.info("%s connected to MQTT broker", self.my_id)
            mqtt_socket = client.socket()
            if mqtt_socket:
                if os.name == "posix":
                    try:
                        mqtt_socket.setsockopt(
                            socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1
                        )
                        mqtt_socket.setsockopt(
                            socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 180
                        )
                        mqtt_socket.setsockopt(
                            socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10
                        )
                        mqtt_socket.setsockopt(
                            socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3
                        )
                    except AttributeError:
                        pass
                    except OSError:
                        pass
                if isinstance(mqtt_socket, ssl.SSLSocket):
                    logger.info("Reuse TLS session: %s", mqtt_socket.session_reused)
        else:
            self.is_connected = False
            logger.critical(
                "Connection of %s to MQTT broker failed with %s",
                self.my_id,
                reason_code,
            )

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        # pylint: disable=[unused-argument, too-many-positional-arguments, too-many-arguments]
        """Will be carried out when the client disconnected from the MQTT broker."""
        logger.info("%s disconnected from MQTT broker", self.my_id)
        if reason_code == 0:
            logger.debug("Gracefully disconnected from MQTT broker.")
        else:
            logger.warning(
                "%s ungracefully disconnected from MQTT broker (%s). Trying to reconnect.",
                self.my_id,
                reason_code,
            )
            # There is no need to do anything.
            # With loop_start() in place, re-connections will be handled automatically.
        if TransportTechnology.MQTT in backend_config:
            write_ping_file(PING_FILE_NAME, FRMT)
        self.is_connected = False

    def on_message(self, _client, _userdata, message):
        """Handler for all MQTT messages that cannot be handled by special handlers."""
        logger.debug("message received: %s", message.payload)
        logger.debug("message topic: %s", message.topic)
        logger.debug("message qos: %s", message.qos)
        logger.debug("message retain flag: %s", message.retain)
        if message.payload is None:
            logger.warning("%s: The payload is none", self.my_id)
        else:
            logger.warning("%s: Unknown MQTT message", self.my_id)
            logger.warning("topic: %s", message.topic)
            logger.warning("payload: %s", message.payload)
            logger.warning("qos: %s", message.qos)
            logger.warning("retain: %s", message.retain)
            logger.info("Unsubscribe %s for %s", message.topic, self.my_id)
            self.mqttc.unsubscribe(message.topic)

    def on_log(self, _client, _userdata, level, buf):
        """Handler for MQTT logging information."""
        if level in [
            MQTT.MQTT_LOG_INFO,
            MQTT.MQTT_LOG_NOTICE,
            MQTT.MQTT_LOG_DEBUG,
        ]:
            logger.debug("%s: %s", self.my_id, buf)
        if level in [MQTT.MQTT_LOG_WARNING]:
            logger.warning("%s: %s", self.my_id, buf)
        if level in [MQTT.MQTT_LOG_ERR]:
            logger.error("%s: %s", self.my_id, buf)
        if "Received PINGRES" in buf:
            self.last_pingresp = datetime.now()
