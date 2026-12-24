"""
Configuration handling of the integration driver.

:copyright: (c) 2023-2024 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
from asyncio import Lock
from collections.abc import Callable, Iterator
import contextlib
import dataclasses
from dataclasses import dataclass, field
from enum import StrEnum
import json
import logging
from pathlib import Path
import shutil
from typing import Any

import pyatv
from typing_extensions import override
from ucapi import EntityTypes

import discover

_LOG = logging.getLogger(__name__)

_CFG_FILENAME = "config.json"


class AtvProtocol(StrEnum):
    """Apple TV protocols."""

    AIRPLAY = "airplay"
    COMPANION = "companion"


@dataclass
class AtvDevice:
    """Apple TV device configuration."""

    identifier: str
    """Unique identifier of the device."""
    name: str
    """Friendly name of the device."""
    credentials: list[dict[str, str]]
    """Credentials for different protocols."""
    address: str | None = None
    """Optional IP address of device. Disables IP discovery by identifier."""
    mac_address: str | None = None
    """Actual identifier of the device, which can change over time."""
    global_volume: bool | None = True
    """Change volume on all connected devices."""
    apple_music: bool = False
    """Enable browsing, searching and playing Apple Music."""
    apple_music_token: str | None = field(default=None, repr=False)
    """Optional Apple Music developer token (JWT). Loaded automatically if not set."""
    apple_music_user_token: str | None = field(default=None, repr=False)
    """Optional Apple Music media user token to access the library."""
    apple_music_storefront: str | None = None
    """Optional country code of the Apple Music catalog."""


class _EnhancedJSONEncoder(json.JSONEncoder):
    """Python dataclass json encoder."""

    @override
    def default(self, o: Any) -> Any:
        if dataclasses.is_dataclass(o) and not isinstance(o, type):
            return dataclasses.asdict(o)
        return super().default(o)


def create_entity_id(entity_id: str, entity_type: EntityTypes) -> str:
    """Create a unique entity identifier for the given entity and entity type."""
    return entity_id if entity_type == EntityTypes.MEDIA_PLAYER else f"{entity_type.value}.{entity_id}"


def base_entity_id_from_entity_id(entity_id: str) -> str:
    """Return the base entity id of an entity_id (strip type prefix if present)."""
    return entity_id.split(".", 1)[1] if "." in entity_id else entity_id


class Devices:
    """Integration driver configuration class. Manages all configured Apple TV devices."""

    def __init__(
        self,
        data_path: str,
        add_handler: Callable[[AtvDevice], None] | None,
        remove_handler: Callable[[AtvDevice | None], None] | None,
        update_handler: Callable[[AtvDevice], None] | None = None,
    ) -> None:
        """
        Create a configuration instance for the given configuration path.

        :param data_path: configuration path for the configuration file and client device certificates.
        """
        self._data_path: str = data_path
        self._cfg_file_path: Path = Path(data_path) / _CFG_FILENAME
        self._config: list[AtvDevice] = []
        self._add_handler = add_handler
        self._remove_handler = remove_handler
        self._update_handler = update_handler
        self.load()
        self._config_lock = Lock()

    @property
    def data_path(self) -> str:
        """Return the configuration path."""
        return self._data_path

    def all(self) -> Iterator[AtvDevice]:
        """Get an iterator for all device configurations."""
        return iter(self._config)

    def contains(self, atv_id: str) -> bool:
        """Check if there's a device with the given device identifier."""
        return any(item.identifier == atv_id for item in self._config)

    def add_or_update(self, atv: AtvDevice) -> None:
        """
        Add a new configured Apple TV device and persist configuration.

        The device is updated if it already exists in the configuration.
        """
        # duplicate check
        if not self.update(atv):
            self._config.append(atv)
            self.store()
            if self._add_handler is not None:
                self._add_handler(atv)

    def get(self, atv_id: str) -> AtvDevice | None:
        """Get device configuration for given identifier."""
        for item in self._config:
            if item.identifier == atv_id:
                # return a copy
                return dataclasses.replace(item)
        return None

    def update(self, atv: AtvDevice) -> bool:
        """Update a configured Apple TV device and persist configuration."""
        for i, item in enumerate(self._config):
            if item.identifier == atv.identifier:
                atv.global_volume = atv.global_volume if atv.global_volume is not None else True
                # Replace wholesale so mac_address / credentials (and everything else) are updated too,
                # not just address / name / global_volume.
                self._config[i] = atv
                stored = self.store()
                if self._update_handler is not None:
                    self._update_handler(atv)
                return stored
        return False

    def remove(self, atv_id: str) -> bool:
        """Remove the given device configuration."""
        atv = self.get(atv_id)
        if atv is None:
            return False
        try:
            self._config.remove(atv)
            if self._remove_handler is not None:
                self._remove_handler(atv)
            return True
        except ValueError:
            pass
        return False

    def clear(self) -> None:
        """Remove the configuration file."""
        self._config = []

        if self._cfg_file_path.exists():
            self._cfg_file_path.unlink()

        if self._remove_handler is not None:
            self._remove_handler(None)

    def store(self) -> bool:
        """
        Store the configuration file.

        :return: True if the configuration could be saved.
        """
        try:
            with self._cfg_file_path.open("w+", encoding="utf-8") as f:
                json.dump(self._config, f, ensure_ascii=False, cls=_EnhancedJSONEncoder)
            return True
        except OSError as err:
            _LOG.error("Cannot write the config file: %s", err)

        return False

    def load(self) -> bool:
        """
        Load the config into the config global variable.

        :return: True if the configuration could be loaded.
        """
        invalid = 0
        try:
            with self._cfg_file_path.open(encoding="utf-8") as f:
                data = json.load(f)
            for item in data:
                if not item.get("identifier"):
                    invalid += 1
                    continue
                # not using AtvDevice(**item) to be able to migrate old configuration files with missing attributes
                atv = AtvDevice(
                    item.get("identifier"),
                    item.get("name", ""),
                    item.get("credentials"),
                    item.get("address"),
                    item.get("mac_address"),
                    item.get("global_volume", True),
                    # configurations of the first version were enabled by the token
                    item.get("apple_music", bool(item.get("apple_music_token"))),
                    item.get("apple_music_token"),
                    item.get("apple_music_user_token"),
                    item.get("apple_music_storefront"),
                )
                self._config.append(atv)
            if invalid:
                # Most likely the file of another integration: don't lose it with the next change
                backup = self._cfg_file_path.with_suffix(".json.bak")
                if not backup.exists():
                    shutil.copyfile(self._cfg_file_path, backup)
                _LOG.error(
                    "Ignoring %d entries without identifier in %s: not a configuration of this integration? Backup: %s",
                    invalid,
                    self._cfg_file_path,
                    backup,
                )
            return True
        except OSError as err:
            _LOG.error("Cannot open the config file: %s", err)
        except (AttributeError, ValueError, TypeError) as err:
            _LOG.error("Empty or invalid config file: %s", err)

        return False

    def migration_required(self) -> bool:
        """Check if configuration migration is required."""
        return any(not item.name or not item.mac_address for item in self._config)

    async def migrate(self) -> bool:
        """Migrate configuration if required."""
        result = True
        for item in self._config:
            if not item.mac_address:
                _LOG.info(
                    "Migrating configuration: storing device identifier %s as mac address in order to update it later",
                    item.identifier,
                )
                item.mac_address = item.identifier
                if not self.store():
                    result = False
            if not item.name:
                _LOG.info("Migrating configuration: scanning for device %s to update device name", item.identifier)
                search_hosts = [item.address] if item.address else None
                discovered_atvs = await discover.apple_tvs(
                    asyncio.get_event_loop(), identifier=item.identifier, hosts=search_hosts
                )
                if discovered_atvs:
                    item.name = discovered_atvs[0].name
                    _LOG.info("Updating device configuration %s with name: %s", item.identifier, item.name)
                    if not self.store():
                        result = False
                else:
                    result = False
                    _LOG.warning(
                        "Could not migrate device configuration %s: device not found on network", item.identifier
                    )
        return result

    @staticmethod
    def get_discovered_device(
        configured_device: AtvDevice, discovered_atvs: list[pyatv.interface.BaseConfig]
    ) -> pyatv.interface.BaseConfig | None:
        """Return the discovered AppleTV corresponding to the configured device."""
        found_atv: pyatv.interface.BaseConfig | None = None
        with contextlib.suppress(StopIteration):
            found_atv = next(atv for atv in discovered_atvs if atv.identifier == configured_device.mac_address)
        # Fallback to device name if not found
        if found_atv is None:
            try:
                # Second check : 2 devices shouldn't have the same name otherwise skip
                found_atvs = [atv for atv in discovered_atvs if atv.name == configured_device.name]
                if len(found_atvs) > 1:
                    _LOG.debug("Multiple devices have the same name : %s", configured_device.name)
                    return None
                found_atv = found_atvs[0] if found_atvs else None
            except StopIteration:
                pass
        return found_atv

    async def handle_devices_change(self) -> bool:
        """Check after changed devices (mac and ip address)."""
        if self._config_lock.locked():
            _LOG.debug("Check device change already in progress")
            return False

        # Only one instance of devices change
        async with self._config_lock:
            identifiers = {device.mac_address for device in self._config if device.mac_address}
            # Scan should be quick if the devices are connected when submitting their identifiers
            discovered_atvs = await discover.apple_tvs(asyncio.get_event_loop(), identifier=identifiers)
            result = False
            find_all = False
            for item in self._config:
                found_atv = self.get_discovered_device(item, discovered_atvs)

                # If the configured device has not been found, discover all devices (longer) and check after them
                if found_atv is None and not find_all:
                    discovered_atvs = await discover.apple_tvs(asyncio.get_event_loop())
                    find_all = True
                    found_atv = self.get_discovered_device(item, discovered_atvs)

                if found_atv is None:
                    _LOG.debug(
                        "Check device change : %s (mac=%s, ip=%s) could not be found on network.",
                        item.name,
                        item.mac_address,
                        item.address,
                    )
                    continue
                found_addr = str(found_atv.address)
                if (
                    found_atv.identifier == item.mac_address
                    and found_atv.name == item.name
                    and (item.address is None or item.address == found_addr)
                ):
                    continue

                # Name, or mac address or IP address (only for manual configuration) changed
                _LOG.debug(
                    "Check device change: %s (mac=%s, ip=%s) changed, now identified as %s (mac=%s, ip=%s)",
                    item.name,
                    item.mac_address,
                    item.address,
                    found_atv.name,
                    found_atv.identifier,
                    found_addr,
                )
                item.name = found_atv.name
                item.mac_address = found_atv.identifier
                if item.address and item.address != found_addr:
                    item.address = found_addr
                result = True

            if result:
                _LOG.debug("Configuration updated")
                self.store()
            return result


devices: "Devices | None" = None
"""
Module-level Devices instance. Initialized at startup by driver.main() via
`config.devices = Devices(...)`. Callers should prefer `get_devices()` to fail fast on
uninitialized access rather than reading the bare module attribute.
"""


def get_devices() -> "Devices":
    """Return the initialized Devices instance, raising if startup has not run yet."""
    if devices is None:
        msg = "Configuration not initialized; driver.main() must run before config access"
        raise RuntimeError(msg)
    return devices
