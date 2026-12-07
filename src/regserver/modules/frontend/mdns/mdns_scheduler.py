"""mDNS Scheduler Actor for LAN frontend

This actor will be created as singleton by the Registrar Actor if the LAN
frontend is active. It manages the creation and removal of
MdnsAdvertiserActors.

Created
    2022-05-05

Author
    Michael Strey <strey@sarad.de>

"""

from typing import override

from regserver.actor_messages import (ActorType, KillMsg, ResumeMsg,
                                      SetupMdnsAdvertiserActorMsg)
from regserver.base_actor import BaseActor
from regserver.config import lan_frontend_config
from regserver.helpers import diff_of_dicts, transport_technology
from regserver.logger import logger
from regserver.modules.frontend.mdns.mdns_advertiser import MdnsAdvertiserActor


class MdnsSchedulerActor(BaseActor):
    """Actor interacting with a new device"""

    @staticmethod
    def _advertiser(device_id):
        return f"advertiser-{device_id}"

    @staticmethod
    def _active_device_actors(actor_dict):
        """Extract only active device actors from actor_dict"""
        active_device_actor_dict = {}
        for actor_id, description in actor_dict.items():
            if description["actor_type"] == ActorType.DEVICE:
                active_device_actor_dict[actor_id] = description
        return active_device_actor_dict

    @override
    def __init__(self):
        super().__init__()
        self.actor_type = ActorType.ADVERTISER

    @override
    def receiveMsg_SetupMsg(self, msg, sender):
        super().receiveMsg_SetupMsg(msg, sender)
        self._subscribe_to_actor_dict_msg()

    @override
    def receiveMsg_UpdateActorDictMsg(self, msg, sender):
        old_actor_dict = self._active_device_actors(self.actor_dict)
        super().receiveMsg_UpdateActorDictMsg(msg, sender)
        new_actor_dict = self._active_device_actors(self.actor_dict)
        new_device_actors = diff_of_dicts(new_actor_dict, old_actor_dict)
        logger.debug("New device actors %s", new_device_actors)
        gone_device_actors = diff_of_dicts(old_actor_dict, new_actor_dict)
        logger.debug("Gone device actors %s", gone_device_actors)
        for actor_id in new_device_actors:
            if transport_technology(actor_id) in lan_frontend_config["GATEWAY"]:
                self._create_instrument(actor_id)
        for actor_id in gone_device_actors:
            if transport_technology(actor_id) in lan_frontend_config["GATEWAY"]:
                self._remove_instrument(actor_id)

    def _create_instrument(self, device_id):
        """Create advertiser actor if it does not exist already"""
        logger.debug("Create MdnsAdvertiserActor of %s", device_id)
        my_advertiser = self._create_actor(
            MdnsAdvertiserActor, self._advertiser(device_id), None
        )
        self.send(
            my_advertiser,
            SetupMdnsAdvertiserActorMsg(
                device_actor=self.actor_dict[device_id]["address"]
            ),
        )

    def _remove_instrument(self, device_id):
        """Remove the advertiser actor for instr_id."""
        logger.info("Remove advertiser of %s", device_id)
        try:
            self.send(
                self.child_actors[self._advertiser(device_id)]["actor_address"],
                KillMsg(),
            )
        except KeyError:
            logger.warning("%s doesn't exist.", self._advertiser(device_id))

    def receiveMsg_ResumeMsg(self, msg, sender):
        # pylint: disable=invalid-name
        """Recreate all mDNS advertisers after system resume.

        Network interfaces/IPs may have changed during Modern Standby.
        """
        logger.info("%s for %s from %s", msg, self.my_id, sender)
        active_devices = list(self._active_device_actors(self.actor_dict).keys())
        # Kill existing advertisers first; they will be recreated from actor_dict.
        for actor_id in list(self.child_actors.keys()):
            if actor_id.startswith("advertiser-"):
                try:
                    self.send(self.child_actors[actor_id]["actor_address"], KillMsg())
                except Exception as exception:  # pylint: disable=broad-except
                    logger.warning(
                        "Could not kill %s during resume: %s", actor_id, exception
                    )
        for device_id in active_devices:
            if transport_technology(device_id) in lan_frontend_config["GATEWAY"]:
                self._create_instrument(device_id)
