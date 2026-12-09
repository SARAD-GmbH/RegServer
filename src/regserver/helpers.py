"""Little helper functions that can be used in other modules

Created
    2021-11-03

Authors
    Michael Strey <strey@sarad.de>
"""

import fnmatch
import os
import socket
from collections.abc import MutableMapping
from contextlib import suppress
from datetime import timedelta
from typing import Any

from thespian.actors import ActorSystem  # type: ignore

from regserver.actor_messages import (TT_TRANSLATOR, ActorType, FreeDeviceMsg,
                                      GetActorDictMsg, GetDeviceStatusesMsg,
                                      GetDeviceStatusMsg, GetHostInfoMsg,
                                      HostInfoMsg, ReservationStatusMsg,
                                      ReserveDeviceMsg, Status,
                                      TransportTechnology, UpdateActorDictMsg,
                                      UpdateDeviceStatusesMsg,
                                      UpdateDeviceStatusMsg)
from regserver.config import config
from regserver.logger import logger
from regserver.shutdown import is_flag_set, system_shutdown


def make_command_msg(cmd_data: list[bytes]) -> bytes:
    """Encode the message to be sent to the SARAD instrument.
    Arguments are the one byte long command
    and the data bytes to be sent."""
    cmd: bytes = cmd_data[0]
    data: bytes = cmd_data[1]
    payload: bytes = cmd + data
    control_byte = len(payload) - 1
    if cmd:  # Control message
        control_byte = control_byte | 0x80  # set Bit 7
    neg_control_byte = control_byte ^ 0xFF
    checksum = 0
    for byte in payload:
        checksum = checksum + byte
    checksum_bytes = (checksum).to_bytes(2, byteorder="little")
    output = (
        b"B"
        + bytes([control_byte])
        + bytes([neg_control_byte])
        + payload
        + checksum_bytes
        + b"E"
    )
    return output


def check_message(answer: bytes, multiframe: bool):
    """Returns a dictionary of:
    is_valid: True if answer is valid, False otherwise
    is_control_message: True if control message
    payload: Payload of answer
    number_of_bytes_in_payload
    raw"""
    logger.debug("Checking raw answer: %s", answer)
    is_control = False
    if answer.startswith(b"B") and answer.endswith(b"E"):
        control_byte = answer[1]
        control_byte_ok = bool((control_byte ^ 0xFF) == answer[2])
        number_of_bytes_in_payload = (control_byte & 0x7F) + 1
        is_control = bool(control_byte & 0x80)
        status_byte = answer[3]
        logger.debug("Status byte: %s", status_byte)
        payload = answer[3 : 3 + number_of_bytes_in_payload]
        calculated_checksum = 0
        for byte in payload:
            calculated_checksum = calculated_checksum + byte
        received_checksum_bytes = answer[
            3 + number_of_bytes_in_payload : 5 + number_of_bytes_in_payload
        ]
        received_checksum = int.from_bytes(
            received_checksum_bytes, byteorder="little", signed=False
        )
        checksum_ok = bool(received_checksum == calculated_checksum)
        is_valid = bool(control_byte_ok and checksum_ok)
    else:
        logger.debug("Invalid B-E frame")
        is_valid = False
    if not is_valid:
        payload = b""
        number_of_bytes_in_payload = 0
    # is_rend is True if that this is the last frame of a multiframe reply
    # (DOSEman data download)
    is_rend = bool(is_valid and is_control and (payload == b"\x04"))
    return {
        "is_valid": is_valid,
        "is_control": is_control,
        "is_last_frame": (not multiframe) or is_rend,
        "payload": payload,
        "number_of_bytes_in_payload": number_of_bytes_in_payload,
        "raw": answer,
    }


def short_id(device_id: str, check=True):
    """Get the short instr_id of a connected instrument from its device_id.
    The instr_id is a hash created from instrument family, type and serial number.
    The device_id consists of instr_id, protocol type and service type
    devided by dots.

    Args:
        device_id (str): long ID of the instrument that is used
                         as actor_id of device actor
        check (bool): optional argument. If True,
                      check whether device_id is a valid device id with
                      just 3 elements.

    Returns:
        str: the instr_id, that is the first element of the device_id
    """
    splitted = device_id.split(".")
    if check:
        if len(splitted) == 3:
            return splitted[0]
        return None
    return splitted[0]


def sarad_protocol(device_id: str) -> str:
    """Get the second part of the device_id designating the SARAD protocol.

    Args:
        device_id (str): long ID of the instrument that is used
                         as actor_id of device actor

    Returns:
        str: the id of the SARAD protocol
    """
    return device_id.split(".")[1]


def transport_technology(device_id: str) -> TransportTechnology:
    """Get the last part of the device_id designating the transport technology.
    This is in ["local", "is1", "mdns", "mqtt", "zigbee"]. Return the
    TransportTechnology belonging to this string.

    Args:
        device_id (str): long ID of the instrument that is used
                         as actor_id of device actor

    Returns:
        TransportTechnology: The backend that connects to this instrument.

    """
    tech_str = device_id.split(".", 2)[-1]
    return TT_TRANSLATOR.get(tech_str, TransportTechnology.NONE)


def find(pattern, path):
    """Find a file matching a given pattern in a given path.

    Args:
        patter (str): file name pattern
        path (str): path that should be walked through to find the file

    Returns:
        list(str): List of full paths of the files found
    """
    result = []
    for root, _dirs, files in os.walk(path):
        for name in files:
            if fnmatch.fnmatch(name, pattern):
                result.append(os.path.join(root, name))
    return result


def get_key(val, my_dict):
    """Function to return key for any value in a dictionary

    Args:
        val: the value
        my_dict: dictionary to scan for val

    Returns:
        key: the first key matching the given value
    """
    for key, value in my_dict.items():
        if val == value:
            return key
    return None


def get_actor_dict(registrar_actor):
    """Get the actor_dict from the Registrar.

    Args:
        registrar_actor: The actor address of the Registrar

    Returns:
        actor_dict
    """
    with ActorSystem().private() as h_get_actor:
        try:
            result = h_get_actor.ask(
                registrar_actor, GetActorDictMsg(), timeout=timedelta(seconds=5)
            )
        except ConnectionResetError as exception:
            logger.debug(exception)
            result = None
        if result is None and is_flag_set()[0]:
            logger.critical(
                "Emergency shutdown. Ask to Registrar took more than 5 sec."
            )
            system_shutdown()
            return None
        if not isinstance(result, UpdateActorDictMsg) and is_flag_set()[0]:
            logger.critical(
                "UpdateActorDictMsg expected but % received. -> Emergency shutdown.",
                result,
            )
            system_shutdown()
            return None
        return result.actor_dict


def get_actor(registrar_actor, actor_id: str):
    """Find the actor address of an actor with a given actor_id.

    Args:
        registrar_actor: The actor address of the Registrar
        actor_id: The actor id identifies the actor

    Returns:
        Actor address
    """
    actor_dict = get_actor_dict(registrar_actor)
    if actor_dict is None:
        return None
    try:
        return actor_dict[actor_id]["address"]
    except (KeyError, TypeError):
        logger.debug("%s not in %s", actor_id, actor_dict)
        return None


def get_device_status(registrar_actor, device_id: str) -> dict:
    """Read the device status from the device actor.

    Args:
        device_id: The device id is used as well as file name as
                   as global name for the device actor

    Returns:
        A dictionary containing additional information
        for the *Identification* of the instrument and it's *Reservation* state

    """
    with ActorSystem().private() as h_get_device_status:
        try:
            result = h_get_device_status.ask(
                get_actor(registrar_actor, device_id),
                GetDeviceStatusMsg(),
                timeout=timedelta(seconds=21),
            )
        except (ConnectionResetError, ValueError) as exception:
            logger.debug(exception)
            result = None
    if result is None:
        logger.debug("Timeout at GetDeviceStatusMsg.")
        return {}
    if not isinstance(result, UpdateDeviceStatusMsg) and is_flag_set()[0]:
        logger.critical(
            "Emergency shutdown. Request to %s delivered: %s instead of UpdateDeviceStatusMsg",
            device_id,
            result,
        )
        system_shutdown()
        return {}
    logger.debug("get_device_status() returned with %s", result.device_status)
    return result.device_status


def get_device_status_from_registrar(registrar_actor, device_id: str) -> dict:
    """Read the device status from the registrar.

    Args:
        device_id: The device id is used as well as file name as
                   as global name for the device actor

    Returns:
        A dictionary containing additional information
        for the *Identification* of the instrument and it's *Reservation* state

    """
    device_statuses = get_device_statuses(registrar_actor)
    if device_statuses is None:
        return {}
    return device_statuses.get(device_id, None)


def get_instr_status_from_registrar(registrar_actor, instr_id: str) -> dict:
    """Read the instrument status from the registrar.

    Args:
        instr_id: The instrument id

    Returns:
        A dictionary containing additional information
        for the *Identification* of the instrument and it's *Reservation* state

    """
    device_statuses = get_device_statuses(registrar_actor)
    if device_statuses is None:
        return {}
    for device_id in device_statuses:
        if short_id(device_id) == instr_id:
            return device_statuses.get(device_id, None)
    return {}


def get_is_id() -> str:
    """Find an ID for the Instrument Server with fallback."""
    if config["IS_ID"]:
        return config["IS_ID"]
    if config["MY_HOSTNAME"]:
        return config["MY_HOSTNAME"]
    return socket.gethostname()


def sort_device_statuses_by_hostname(
    device_statuses: dict[str, dict[str, str]],
) -> dict[str, dict[str, str]]:
    """Return a dictionary sorted by hostname."""

    def get_hostname_from_status(status: tuple[str, Any]):
        return status[1]["Identification"]["IS Id"]

    sorted_statuses = dict(
        sorted(device_statuses.items(), key=get_hostname_from_status)
    )
    local_statuses = {}
    remote_statuses = {}
    for key, value in sorted_statuses.items():
        if value["Identification"]["IS Id"] == get_is_id():
            local_statuses.update({key: value})
        else:
            remote_statuses.update({key: value})
    all_statuses = local_statuses
    all_statuses.update(remote_statuses)
    return all_statuses


def get_device_statuses(registrar_actor):
    """Return a list of all device ids together with the device status"""
    with ActorSystem().private() as h_get_device_statuses:
        try:
            result = h_get_device_statuses.ask(
                registrar_actor, GetDeviceStatusesMsg(), timeout=timedelta(seconds=5)
            )
        except ConnectionResetError as exception:
            logger.debug(exception)
            result = None
        if result is None:
            logger.debug("Timeout at GetDeviceStatusesMsg.")
            return None
        if not isinstance(result, UpdateDeviceStatusesMsg) and is_flag_set()[0]:
            logger.critical(
                "Emergency shutdown. Registrar replied %s instead of UpdateDeviceStatusesMsg",
                result,
            )
            system_shutdown()
            return None
    return sort_device_statuses_by_hostname(result.device_statuses)


def get_hosts(registrar_actor):
    """Return a list of Host objects with information about known hosts."""
    with ActorSystem().private() as h_get_hosts:
        try:
            result = h_get_hosts.ask(
                registrar_actor, GetHostInfoMsg(), timeout=timedelta(seconds=5)
            )
        except ConnectionResetError as exception:
            logger.debug(exception)
            result = None
        if result is None:
            logger.debug("Timeout at GetHostInfoMsg.")
            return []
        if not isinstance(result, HostInfoMsg) and is_flag_set()[0]:
            logger.critical(
                "Emergency shutdown. Registrar replied %s instead of HostInfoMsg",
                result,
            )
            system_shutdown()
            return []
    return result.hosts


def get_instr_id_actor_dict(registrar_actor):
    """Return a dictionary of device actor addresses with instr_id as key."""
    actor_dict = get_actor_dict(registrar_actor)
    if actor_dict is None:
        return {}
    return {
        short_id(id): dict["address"]
        for id, dict in actor_dict.items()
        if (dict["actor_type"] == ActorType.DEVICE)
    }


def get_device_id(registrar_actor, instr_id):
    """Return a device_id corresponding with the given instr_id."""
    actor_dict = get_actor_dict(registrar_actor)
    if actor_dict is None:
        return ""
    return {
        short_id(id): id
        for id, dict in actor_dict.items()
        if (dict["actor_type"] == ActorType.DEVICE)
    }[instr_id]


def diff_of_dicts(dict1, dict2):
    """Get difference of two dictionaries."""
    set1 = set(dict1.keys())
    set2 = set(dict2.keys())
    diff = set1 - set2
    diff_dict = {}
    for key in diff:
        if key in dict1:
            diff_dict[key] = dict1[key]
    return diff_dict


def delete_keys_from_dict(dictionary, keys):
    """Delete the keys present in keys from the nested dictionary."""
    for key in keys:
        with suppress(KeyError):
            del dictionary[key]
    for value in dictionary.values():
        if isinstance(value, MutableMapping):
            delete_keys_from_dict(value, keys)


def check_msg(return_message, message_object_type):
    """Check whether the returned message is of the expected type.

    Args:
        return_message: Actor message object from the last ask.
        message_object_type: The expected object type for this request.

    Returns: Either a response to be published by Flask or False.
    """
    logger.debug("Returned with %s", return_message)
    if not isinstance(return_message, message_object_type):
        logger.critical("Got %s instead of %s", return_message, message_object_type)
        logger.critical("-> Stop and shutdown system")
        status = Status.CRITICAL
        answer = {"Error code": status.value, "Error": str(status)}
        system_shutdown()
        return answer
    return False


def send_reserve_message(
    instr_id, registrar_actor, who, create_redirector
) -> ReservationStatusMsg:
    """Send a reserve message to the Device Actor associated with instr_id
    and give back the status.

    Args:
        instr_id: instr_id of the device that shall be reserved
        registrar_actor: Actor address of the Registrar Actor
        who (dict): Requesting hostname, user and app
        create_redirector (bool): True, if a redirector Actor shall be created

    Returns: Success status
    """
    device_actor = get_instr_id_actor_dict(registrar_actor)[instr_id]
    if device_actor is None:
        return ReservationStatusMsg(
            instr_id=instr_id,
            status=Status.NOT_FOUND,
            device_status={},
        )
    with ActorSystem().private() as reserve_sys:
        try:
            reserve_return = reserve_sys.ask(
                device_actor,
                ReserveDeviceMsg(
                    who["host"], who["user"], who["app"], create_redirector
                ),
                timeout=timedelta(seconds=21),
            )
        except ConnectionResetError as exception:
            logger.error(exception)
            reserve_return = None
    if reserve_return is None:
        logger.error("No response from Device Actor %s", instr_id)
        return ReservationStatusMsg(
            instr_id=instr_id,
            status=Status.NOT_FOUND,
            device_status={},
        )
    reply_is_corrupted = check_msg(reserve_return, ReservationStatusMsg)
    if reply_is_corrupted:
        return ReservationStatusMsg(
            instr_id=instr_id,
            status=reply_is_corrupted,
            device_status={},
        )
    if reserve_return.status in [
        Status.RESERVE_PENDING,
        Status.FREE_PENDING,
    ]:
        return ReservationStatusMsg(
            instr_id=instr_id,
            status=Status.NOT_FOUND,
            device_status={},
        )
    return reserve_return


def send_free_message(device_id, registrar_actor) -> ReservationStatusMsg:
    """Send a free message to the Device Actor associated with the device_id
    and give back the status.

    Args:
        device_id: device_id of the device that shall be reserved
        registrar_actor: Actor address of the Registrar Actor

    Returns: ReservationStatusMsg
    """
    logger.debug("Before FREE operation")
    device_state = get_device_status(registrar_actor, device_id)
    if (device_state == {}) or (
        device_actor := get_actor(registrar_actor, device_id)
    ) is None:
        return ReservationStatusMsg(
            instr_id=instr_id, status=Status.NOT_FOUND, device_status={}
        )
    logger.debug("Ask %s to FREE...", device_id)
    with ActorSystem().private() as free_dev:
        try:
            free_return = free_dev.ask(
                device_actor,
                FreeDeviceMsg(),
                timeout=timedelta(seconds=21),
            )
        except ConnectionResetError as exception:
            logger.error(exception)
            free_return = None
    if free_return is None:
        instr_id = short_id(device_id)
        device_actor = get_actor(registrar_actor, device_id)
        if device_actor is None:
            return ReservationStatusMsg(
                instr_id=instr_id, status=Status.NOT_FOUND, device_status={}
            )
        return ReservationStatusMsg(
            instr_id=instr_id, status=Status.CRITICAL, device_status={}
        )
    reply_is_corrupted = check_msg(free_return, ReservationStatusMsg)
    if reply_is_corrupted:
        return ReservationStatusMsg(
            instr_id=instr_id, status=Status.CRITICAL, device_status={}
        )
    return free_return


def get_ip(ipv6=False):
    """Find the external IP address of the computer running the RegServer.
    TODO: The IPv6 part of this function is not yet functional!
    https://pypi.org/project/netifaces/ might help

    Returns:
        string: IP address
    """
    if ipv6:
        my_socket = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        my_socket.settimeout(0)
        try:
            # doesn't even have to be reachable
            my_socket.connect(("fe80::b630:531e:1381:33a3", 1))
            ipv6_address = my_socket.getsockname()[0]
        except Exception:  # pylint: disable=broad-except
            ipv6_address = "::1"
        finally:
            my_socket.close()
        return ipv6_address
    my_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    my_socket.settimeout(0)
    try:
        # doesn't even have to be reachable
        my_socket.connect(("10.255.255.255", 1))
        ipv4_address = my_socket.getsockname()[0]
    except Exception:  # pylint: disable=broad-except
        ipv4_address = "127.0.0.1"
    finally:
        my_socket.close()
    return ipv4_address


def get_hostname(ip_address):
    """Find the host name for the given IP address"""
    try:
        return socket.gethostbyaddr(ip_address)[0]
    except Exception:  # pylint: disable=broad-except
        return "unknown host"
