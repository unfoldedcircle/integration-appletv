"""
This module implements the Apple TV communication of the Remote Two integration driver.

Uses the [pyatv](https://github.com/postlund/pyatv) library with concepts borrowed from the Home Assistant
[Apple TV integration](https://github.com/postlund/home-assistant/tree/dev/homeassistant/components/apple_tv)

:copyright: (c) 2023-2024 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
from asyncio import AbstractEventLoop, Task
import base64
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Coroutine
import datetime
from enum import Enum, StrEnum
from functools import wraps
import hashlib
import itertools
import json
import logging
from pathlib import Path
import random
import re
import time
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypeVar, cast

import pyatv
from pyatv import interface
from pyatv.const import (
    DeviceState,
    FeatureName,
    FeatureState,
    InputAction,
    MediaType,
    PowerState,
    Protocol,
    RepeatState,
    ShuffleState,
)
from pyatv.interface import BaseConfig, OutputDevice, Playing
from typing_extensions import override

if TYPE_CHECKING:
    from pyatv.core.facade import FacadeAudio, FacadeRemoteControl, FacadeTouchGestures
    from pyatv.protocols.mrp.protocol import MrpProtocol
from pyatv.protocols.companion import CompanionApps
from pyatv.protocols.companion.api import CompanionAPI, MediaControlCommand, SystemStatus
from pyatv.protocols.mrp import MrpAudio, MrpRemoteControl, messages
from pyee.asyncio import AsyncIOEventEmitter
from ucapi import StatusCodes
from ucapi.media_player import Attributes as MediaAttr, MediaContentType, RepeatMode, States as MediaState

from apple_music import AppleMusic
import apple_music_queue
from config import AtvDevice, AtvProtocol
import monkey_patch
from utils import replace_bad_chars

_LOG = logging.getLogger(__name__)

BACKOFF_MAX = 30
BACKOFF_SEC = 2
PARTIAL_DISCOVERY_RETRIES = 3
"""Retry incomplete discovery before allowing a reduced-functionality connection."""
ARTWORK_WIDTH = 400
ARTWORK_HEIGHT = 400
NETWORK_RETRY_INTERVAL = 0.05
"""Seconds between connect retries while the network is unreachable, e.g. right after wake-up."""
NETWORK_RETRY_TIMEOUT = 3.0
"""Maximum seconds to retry while the network is unreachable. After that, the normal connect delay is used."""
CONNECT_TIMEOUT = 15.0
"""Maximum time in seconds to wait for pyatv.connect() to complete, comfortably above pyatv's own protocol timeouts."""
CONNECT_STALL_TIMEOUT = 0.5
"""Seconds without connect progress before a connect is started again.

After wake-up, the WiFi link of the remote can go down for a short time during the connect. Lost packets then
wait for the TCP retransmit timeout (1s or more). A normal connect takes about 0.4s.
"""
CONNECT_STALL_RESTARTS = 1
"""Maximum number of stalled connects started again in one connect loop."""
APP_LIST_REFRESH_INTERVAL = 300.0
OUTPUT_REFRESH_INTERVAL = 300.0
CONNECT_WAIT_FOR_COMMAND = 3.0
MAX_COMMAND_TIMEOUTS = 3
"""Number of command timeouts within COMMAND_TIMEOUT_WINDOW after which the connection is reconnected."""
COMMAND_TIMEOUT_WINDOW = 60.0
"""Time window in seconds for MAX_COMMAND_TIMEOUTS."""


class EVENTS(StrEnum):
    """Internal driver events."""

    CONNECTING = "CONNECTING"  # TODO emitted, but no handler
    """Device connecting event. Parameter: device identifier."""
    CONNECTED = "CONNECTED"
    """Device connected event. Parameter: device identifier."""
    DISCONNECTED = "DISCONNECTED"
    """Device disconnected event. Parameter: device identifier."""
    ERROR = "ERROR"
    """Device error event. Parameters: device identifier, error message."""
    UPDATE = "UPDATE"
    """Device update event. Parameters: device identifier, update data dict."""


_AppleTvT = TypeVar("_AppleTvT", bound="AppleTv")
_P = ParamSpec("_P")


class ConnectResult(Enum):
    """Result of one connect attempt."""

    CONNECTED = 1
    FAILED = 2
    NETWORK_UNREACHABLE = 3
    """The network is not ready yet, e.g. right after wake-up."""
    STALLED = 4
    """The connect did not finish within CONNECT_STALL_TIMEOUT."""


class ConnectStalledError(TimeoutError):
    """pyatv.connect() did not finish within the stall timeout."""


class PlaybackState(Enum):
    """Playback state for companion protocol."""

    NORMAL = 0
    FAST_FORWARD = 1
    REWIND = 2


MEDIA_STATE_MAPPING: dict[DeviceState, MediaState] = {
    DeviceState.Idle: MediaState.STANDBY,
    DeviceState.Stopped: MediaState.STANDBY,
    DeviceState.Playing: MediaState.PLAYING,
    DeviceState.Paused: MediaState.PAUSED,
    DeviceState.Loading: MediaState.BUFFERING,
    DeviceState.Seeking: MediaState.PLAYING,
}

MEDIA_TYPE_MAPPING = {
    MediaType.Video: MediaContentType.VIDEO,
    MediaType.Unknown: MediaContentType.VIDEO,
    MediaType.Music: MediaContentType.MUSIC,
    MediaType.TV: MediaContentType.TV_SHOW,
}

REPEAT_MAPPING = {RepeatState.Off: RepeatMode.OFF, RepeatState.All: RepeatMode.ALL, RepeatState.Track: RepeatMode.ONE}


def debounce(
    wait: float,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Coroutine[Any, Any, Task[Any]]]]:
    """Debounce a coroutine method with delay in seconds (per-instance).

    The decorated function must be a method, i.e. its first positional argument is ``self``. The pending task is
    stored on the instance (keyed by the wrapped function's name) rather than in the decorator's closure, so
    multiple instances (e.g. several `AppleTv` devices) each get their own independent debounce timer instead of
    cancelling each other's pending calls.
    """

    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Coroutine[Any, Any, Task[Any]]]:
        attr = f"_debounce_task_{func.__name__}"

        @wraps(func)
        async def debounced(self: Any, *args: Any, **kwargs: Any) -> Task[Any]:
            existing: Task[Any] | None = getattr(self, attr, None)
            if existing and not existing.done():
                existing.cancel()

            async def call_func() -> None:
                """Call wrapped function."""
                await asyncio.sleep(wait)
                await func(self, *args, **kwargs)

            new_task = asyncio.create_task(call_func())
            setattr(self, attr, new_task)
            return new_task

        return debounced

    return decorator


# Adapted from Home Assistant `asyncLOG_errors` in
# https://github.com/home-assistant/core/blob/fd1f0b0efeb5231d3ee23d1cb2a10cdeff7c23f1/homeassistant/components/denonavr/media_player.py
def async_handle_atvlib_errors(
    func: Callable[Concatenate[_AppleTvT, _P], Awaitable[StatusCodes]],
) -> Callable[Concatenate[_AppleTvT, _P], Coroutine[Any, Any, StatusCodes]]:
    """
    Handle errors when calling commands in the AppleTv class.

    Decorator for the AppleTv class:

    - Check if device is connected (``self._atv`` is set) with auto-reconnect if connection is not enabled.
    - Ensures that a ``StatusCodes`` is returned.
    - Log errors occurred when calling an Apple TV library function.
    - Translate errors into UC status codes to return to the Remote.

    Taken from Home-Assistant
    """

    @wraps(func)
    async def wrapper(self: _AppleTvT, *args: _P.args, **kwargs: _P.kwargs) -> StatusCodes:
        if self._atv is None:  # pyright: ignore[reportPrivateUsage]
            _LOG.debug("[%s] Command wrapper: not connected, requesting reconnect", self.log_id)
            await self.connect()
            # Give an in-flight connection a brief moment so a command right after wake can land.
            # asyncio.wait does not cancel the connect task on timeout.
            if connect_task := self._connect_task:  # pyright: ignore[reportPrivateUsage]
                start = self._loop.time()  # pyright: ignore[reportPrivateUsage]
                await asyncio.wait((connect_task,), timeout=CONNECT_WAIT_FOR_COMMAND)
                _LOG.debug(
                    "[%s] Command waited %.2fs for connect",
                    self.log_id,
                    self._loop.time() - start,  # pyright: ignore[reportPrivateUsage]
                )
            if self._atv is None:  # pyright: ignore[reportPrivateUsage]
                return StatusCodes.SERVICE_UNAVAILABLE

        result = StatusCodes.SERVER_ERROR
        try:
            res = await func(self, *args, **kwargs)
            return res or StatusCodes.OK
        except (TimeoutError, pyatv.exceptions.OperationTimeoutError):
            result = StatusCodes.TIMEOUT
            _LOG.warning(
                "[%s] Operation timed out: %s%s",
                self.log_id,
                func.__name__,
                args,
            )
            self._command_timed_out()  # pyright: ignore[reportPrivateUsage]
        except pyatv.exceptions.ProtocolError as err:
            # Companion commands raise ProtocolError with the TimeoutError as cause
            if not isinstance(err.__cause__, TimeoutError):
                _LOG.exception("[%s] Error %s occurred in method %s%s", self.log_id, err, func.__name__, args)
                return result
            result = StatusCodes.TIMEOUT
            _LOG.warning("[%s] Operation timed out: %s%s: %s", self.log_id, func.__name__, args, err)
            self._command_timed_out()  # pyright: ignore[reportPrivateUsage]
        except (pyatv.exceptions.ConnectionFailedError, pyatv.exceptions.ConnectionLostError) as err:
            result = StatusCodes.SERVICE_UNAVAILABLE
            _LOG.warning("[%s] ATV network error (%s%s): %s", self.log_id, func.__name__, args, err)
            self._handle_disconnect()  # pyright: ignore[reportPrivateUsage]
        except pyatv.exceptions.AuthenticationError as err:
            result = StatusCodes.UNAUTHORIZED
            _LOG.warning("[%s] Authentication error (%s%s): %s", self.log_id, func.__name__, args, err)
        except (pyatv.exceptions.NoCredentialsError, pyatv.exceptions.InvalidCredentialsError) as err:
            result = StatusCodes.UNAUTHORIZED
            _LOG.warning("[%s] Credential error (%s%s): %s", self.log_id, func.__name__, args, err)

        except pyatv.exceptions.CommandError as err:
            result = StatusCodes.BAD_REQUEST
            _LOG.error(
                "[%s] Command %s%s failed: %s",
                self.log_id,
                func.__name__,
                args,
                err,
            )
        # pyatv: "Calling public interface methods after disconnecting now results in BlockedStateError being raised"
        # Even though we reconnect after a disconnect notification, this should handle remaining edge cases
        except pyatv.exceptions.BlockedStateError:
            result = StatusCodes.SERVICE_UNAVAILABLE
            _LOG.error("[%s] Command is blocked (%s%s), reconnecting...", self.log_id, func.__name__, args)
            self._handle_disconnect()  # pyright: ignore[reportPrivateUsage]
        except Exception as err:  # noqa: BLE001
            _LOG.exception("[%s] Error %s occurred in method %s%s", self.log_id, err, func.__name__, args)

        return result

    return wrapper


ARTWORK_CACHE: dict[str, bytes] = {}
PLAYING_STATE_CACHE: dict[str, int] = {}


class AppleTv(interface.AudioListener, interface.DeviceListener):
    """Representing an Apple TV Device."""

    def __init__(  # noqa: PLR0915
        self,
        device: AtvDevice,
        loop: AbstractEventLoop | None = None,
        pairing_atv: pyatv.interface.BaseConfig | None = None,
        cache_dir: str | Path | None = None,
    ) -> None:
        """Create instance. App list and output devices are cached in ``cache_dir`` if set."""
        self._loop: AbstractEventLoop = loop or asyncio.get_running_loop()
        self.events = AsyncIOEventEmitter(self._loop)
        self._is_enabled: bool = False
        """Determine if the ATV connection should be kept alive."""
        self._auth_failed: bool = False
        """Set when connecting fails with an authentication error; stops reconnect attempts until re-paired."""
        self._atv: pyatv.interface.AppleTV | None = None
        if not device.credentials:
            device.credentials = []
        self._device: AtvDevice = device
        self._apple_music: AppleMusic | None = self._create_apple_music(device)
        self._connect_task: Task[Any] | None = None
        self._connection_attempts: int = 0
        self._command_timeouts: deque[float] = deque(maxlen=MAX_COMMAND_TIMEOUTS)
        """Times of the latest command timeouts."""
        self._pairing_atv: pyatv.interface.BaseConfig | None = pairing_atv
        self._pairing_process: pyatv.interface.PairingHandler | None = None
        self._polling: Task[Any] | None = None
        self._poll_interval: int = 10
        self._device_state: DeviceState | None = None
        self._app_list: dict[str, str] = {}
        self._app_list_supported: bool = True
        self._app_list_fetched_at: float = 0.0
        """Unix time of the last app list fetch. Not loop time, because loop time stops during sleep."""
        self._next_app_list_refresh: float = 0.0
        self._next_output_refresh: float = 0.0
        self._output_devices_fetched_at: float = 0.0
        """Unix time of the last output devices scan."""
        self._available_output_devices: dict[str, str] = {}
        self._output_devices: OrderedDict[str, frozenset[str]] = OrderedDict[str, frozenset[str]]()
        self._output_devices[self._device.name] = frozenset()
        self._playback_state = PlaybackState.NORMAL
        self._output_devices_volume: dict[str, float] = {}
        self._volume_level: float = 0.0
        self._apple_tv_conf: pyatv.interface.BaseConfig | None = None
        self._media_content_type = MediaContentType.VIDEO
        self._media_image_url: str | None = None
        self._media_title: str | None = None
        self._media_album: str | None = None
        self._media_artist: str | None = None
        self._media_position: int | None = None
        self._media_duration: int | None = None
        self._media_position_updated_at: datetime.datetime | None = None
        self._repeat = RepeatMode.OFF
        self._shuffle: bool | None = False
        self._source: str | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._cache_file: Path | None = (
            Path(cache_dir) / f"cache_{device.identifier.replace(':', '')}.json" if cache_dir else None
        )
        """App list and output devices from the last session. Used until new lists are loaded from the Apple TV."""
        self._load_cache()

    def _handle_background_task_done(self, task: asyncio.Task[Any]) -> None:
        """Remove completed background tasks and log any unhandled exception."""
        self._background_tasks.discard(task)
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logging.getLogger(__name__).error(
                "Background task failed for %s",
                self.log_id,
                exc_info=exc,
            )

    def _spawn_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Schedule a fire-and-forget coroutine and keep a strong reference until done."""
        task = self._loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._handle_background_task_done)
        return task

    @staticmethod
    def _create_apple_music(device: AtvDevice) -> AppleMusic | None:
        if not device.apple_music_token:
            return None
        return AppleMusic(device.apple_music_token, device.apple_music_user_token, device.apple_music_storefront)

    @property
    def apple_music(self) -> AppleMusic | None:
        """Return the Apple Music client, or None if Apple Music is not configured."""
        return self._apple_music

    async def close_apple_music(self) -> None:
        """Close the Apple Music client. It can still be used afterwards and opens a new session if required."""
        if self._apple_music:
            await self._apple_music.close()

    @property
    def device_config(self) -> AtvDevice:
        """Return the device configuration."""
        return self._device

    @property
    def identifier(self) -> str:
        """Return the device identifier."""
        if not self._device.identifier:
            msg = "Instance not initialized, no identifier available"
            raise ValueError(msg)
        return self._device.identifier

    @property
    def log_id(self) -> str:
        """Return a log identifier."""
        return self._device.name or self._device.identifier

    @property
    def name(self) -> str:
        """Return the device name."""
        return self._device.name

    @property
    def address(self) -> str | None:
        """Return the optional device address."""
        return self._device.address

    @property
    def is_enabled(self) -> bool:
        """Return whether the device is enabled."""
        return self._is_enabled

    @property
    def media_state(self) -> MediaState:
        """Return the media-player state."""
        # DeviceState does not contain an OFF state: check power state first
        if self.power_state == PowerState.Off:
            return MediaState.OFF

        # Starting up, set to unavailable
        if self._device_state is None:
            return MediaState.UNAVAILABLE

        return MEDIA_STATE_MAPPING.get(self._device_state, MediaState.UNKNOWN)

    @property
    def media_content_type(self) -> MediaContentType:
        """Return the media content type."""
        return self._media_content_type

    @property
    def media_position_updated_at(self) -> str | None:
        """Return timestamp of urrent media position."""
        if self._media_position_updated_at:
            return self._media_position_updated_at.isoformat()
        return None

    @property
    def output_devices_combinations(self) -> list[str]:
        """Return the list of possible selection (combinations) of output devices."""
        return list(self._output_devices.keys())

    @property
    def output_devices(self) -> str:
        """Return current output device entry name."""
        if self._atv is None or self._atv.audio is None:  # pyright: ignore[reportUnnecessaryComparison]
            return ""
        device_info = self._atv.device_info
        current_id = (
            device_info.output_device_id if device_info is not None else None  # pyright: ignore[reportUnnecessaryComparison]
        )
        active = frozenset(d.identifier for d in self._atv.audio.output_devices if d.identifier != current_id)
        for name, ids in self._output_devices.items():
            if ids == active:
                return name
        return ""

    @property
    def app_name(self) -> str:
        """Return the current app name."""
        app_name = ""
        if self._atv is None:
            return app_name
        try:
            app = self._atv.metadata.app
            if app and app.name:
                app_name = app.name
        except Exception:  # noqa: BLE001
            # Most common exception is pyatv.exceptions.NotSupportedError, but there might be others
            _LOG.exception("[%s] Error getting app name", self.log_id)
        return app_name or ""

    @property
    def app_names(self) -> list[str]:
        """Return app names."""
        return list(self._app_list.keys())

    @property
    def attributes(self) -> dict[str, Any]:
        """Return device attributes."""
        return {
            MediaAttr.STATE: self.media_state,
            # MediaAttr.MUTED: self.is_volume_muted,
            MediaAttr.VOLUME: self._volume_level,
            MediaAttr.MEDIA_TYPE: self.media_content_type,
            MediaAttr.MEDIA_IMAGE_URL: self._media_image_url or "",
            MediaAttr.MEDIA_TITLE: self._media_title or "",
            MediaAttr.MEDIA_ALBUM: self._media_album or "",
            MediaAttr.MEDIA_ARTIST: self._media_artist or "",
            MediaAttr.MEDIA_POSITION: self._media_position or 0,
            MediaAttr.MEDIA_DURATION: self._media_duration or 0,
            MediaAttr.MEDIA_POSITION_UPDATED_AT: (self.media_position_updated_at or ""),
            MediaAttr.SOURCE_LIST: self.app_names,
            MediaAttr.SOURCE: self.app_name,
            MediaAttr.SOUND_MODE_LIST: self.output_devices_combinations,
            MediaAttr.SOUND_MODE: self.output_devices,
            MediaAttr.SHUFFLE: self._shuffle,
            MediaAttr.REPEAT: self._repeat,
            # TODO when UC library updated
            # MediaAttr.MEDIA_ID : self._media_id,
        }

    def _backoff(self) -> float:
        if self._connection_attempts * BACKOFF_SEC >= BACKOFF_MAX:
            return BACKOFF_MAX

        return self._connection_attempts * BACKOFF_SEC

    def playstatus_update(self, _updater: Any, playstatus: pyatv.interface.Playing) -> None:
        """Play status push update callback handler (push_updater.listener)."""
        if _LOG.isEnabledFor(logging.DEBUG):
            _LOG.debug("[%s] Push update: %s", self.log_id, re.sub(r"\n\s*", ", ", str(playstatus)))
        self._spawn_task(self._process_playing_update(playstatus))

    def playstatus_error(self, _updater: Any, exception: Exception) -> None:
        """Play status push update error callback handler (push_updater.listener)."""
        _LOG.warning("[%s] A %s error occurred: %s", self.log_id, exception.__class__, exception)
        data = pyatv.interface.Playing()
        self._spawn_task(self._process_playing_update(data))

    @override
    def connection_lost(self, exception: Exception | None) -> None:
        """
        Device was unexpectedly disconnected.

        This is a callback function from pyatv.interface.DeviceListener.
        """
        _LOG.warning("[%s] Lost connection: %s", self.log_id, exception)
        self._handle_disconnect(force=True)

    @override
    def connection_closed(self) -> None:
        """Device connection was closed.

        This is a callback function from pyatv.interface.DeviceListener.
        """
        _LOG.debug("[%s] Connection closed!", self.log_id)
        self._handle_disconnect(force=True)

    def _handle_disconnect(self, *, force: bool = False) -> None:
        """Handle that the device disconnected and restart the connection loop."""
        if not force and self._atv is None:
            return

        self._spawn_task(self._stop_polling())

        # detach atv to prevent recursion with sync `connection_closed` callback in atv.close()
        atv = self._atv
        self._atv = None
        if atv:
            atv.close()

        # make sure the DISCONNECTED listener is sync to avoid any race conditions!
        self.events.emit(EVENTS.DISCONNECTED, self._device.identifier)
        self._start_connect_loop()

    def _command_timed_out(self) -> None:
        """Reconnect if too many commands timed out within a short time.

        The connection can look alive while the remote control channel does not respond.
        Successful commands do not reset the count, because they can use another protocol.
        """
        timeouts = self._command_timeouts
        now = self._loop.time()
        timeouts.append(now)
        if len(timeouts) < MAX_COMMAND_TIMEOUTS or now - timeouts[0] > COMMAND_TIMEOUT_WINDOW:
            return
        _LOG.warning(
            "[%s] %d command timeouts within %ds, reconnecting",
            self.log_id,
            MAX_COMMAND_TIMEOUTS,
            COMMAND_TIMEOUT_WINDOW,
        )
        self._command_timeouts.clear()
        self._handle_disconnect()

    def _volume_notify(self) -> None:
        """Calculate the average volume level of all connected devices."""
        volume_level: float = self._volume_level

        # If global volume is enabled, calculate the average volume
        if self.device_config.global_volume:
            volume_level += sum(list(self._output_devices_volume.values()))
            count = len(self._output_devices_volume)
            # Exclude main volume from calculation  if not 0 otherwise it means it cannot be set
            if self._volume_level > 0.0:
                count += 1
            count = max(1, count)
            volume_level /= count

        update: dict[MediaAttr, Any] = {MediaAttr.VOLUME: volume_level}
        self.events.emit(EVENTS.UPDATE, self._device.identifier, update)

    @override
    def volume_update(self, old_level: float, new_level: float) -> None:
        """Volume level change callback."""
        _LOG.debug("[%s] Volume level update: %s -> %s", self.log_id, old_level, new_level)
        self._volume_level = new_level
        self._volume_notify()

    @override
    def volume_device_update(
        self,
        output_device: OutputDevice,
        old_level: float,
        new_level: float,
    ) -> None:
        """Output device volume was updated."""
        # Skip if volume does not concern an external device
        _LOG.debug("[%s] Volume level for device %s", self.log_id, output_device.identifier)
        if (
            self._atv
            and self._atv.device_info is not None  # pyright: ignore[reportUnnecessaryComparison]
            and output_device.identifier == self._atv.device_info.output_device_id
        ):
            return
        volume = round(new_level, 1)
        _LOG.debug("[%s] Volume level for device %s : %.2f", self.log_id, output_device.identifier, volume)
        self._output_devices_volume[output_device.identifier] = volume
        if self.device_config.global_volume:
            self._volume_notify()

    @override
    def outputdevices_update(
        self,
        old_devices: list[OutputDevice],
        new_devices: list[OutputDevice],
    ) -> None:
        """Output device change callback handler, for example airplay speaker."""
        _LOG.debug("[%s] Changed output devices to %s", self.log_id, self.output_devices)
        # Nudge the poll worker to refresh the available output devices list promptly instead of
        # waiting for the full OUTPUT_REFRESH_INTERVAL backoff.
        self._next_output_refresh = 0.0
        self.events.emit(EVENTS.UPDATE, self._device.identifier, {MediaAttr.SOUND_MODE: self.output_devices})

    async def _find_atv(self) -> pyatv.interface.BaseConfig | None:
        """Find a specific Apple TV on the network by identifier."""
        hosts = [self._device.address] if self._device.address else None
        identifier = self._device.mac_address or self._device.identifier
        if not identifier:
            _LOG.error("[%s] Cannot find device: no identifier/mac", self.log_id)
            return None
        _LOG.debug("Find AppleTV for identifier %s and hosts %s", identifier, hosts)
        atvs = await pyatv.scan(self._loop, identifier=identifier, hosts=hosts)
        match = next((atv for atv in atvs if identifier in atv.all_identifiers), None)
        if match is None:
            _LOG.debug("[%s] No scan result matched identifier %s", self.log_id, identifier)
        else:
            _LOG.debug("[%s] Found matching AppleTV for identifier %s", self.log_id, identifier)
        return match

    def add_credentials(self, credentials: dict[AtvProtocol, str]) -> None:
        """Append one credential record per (protocol, credential) pair."""
        for protocol, credential in credentials.items():
            self._device.credentials.append({"protocol": protocol.value, "credentials": credential})

    async def start_pairing(self, protocol: Protocol, name: str) -> int | None:
        """Start the pairing process with the Apple TV."""
        if not self._pairing_atv:
            _LOG.error("[%s] Pairing requires initialized ATV device!", self.log_id)
            return None

        _LOG.debug("[%s] Pairing started", self.log_id)
        self._pairing_process = await pyatv.pair(self._pairing_atv, protocol, self._loop, name=name)
        await self._pairing_process.begin()

        if self._pairing_process.device_provides_pin:
            _LOG.debug("[%s] Device provides PIN", self.log_id)
            return 0

        _LOG.debug("[%s] We provide PIN", self.log_id)
        pin = random.randint(1000, 9999)  # noqa: S311  # not security-sensitive, used as ATV pairing prompt
        self._pairing_process.pin(pin)
        return pin

    async def enter_pin(self, pin: int | str) -> None:
        """Pin code used for pairing."""
        if not self._pairing_process:
            _LOG.error("[%s] Pairing process not initialized", self.log_id)
            return

        _LOG.debug("[%s] Entering PIN", self.log_id)
        self._pairing_process.pin(pin)

    async def finish_pairing(self) -> pyatv.interface.BaseService | None:
        """Finish the pairing process."""
        if not self._pairing_process:
            _LOG.error("[%s] Pairing process not initialized", self.log_id)
            return None

        _LOG.debug("[%s] Pairing finished", self.log_id)
        res = None

        await self._pairing_process.finish()

        if self._pairing_process.has_paired:
            _LOG.debug("[%s] Paired with device!", self.log_id)
            res = self._pairing_process.service
        else:
            _LOG.warning("[%s] Did not pair with device", self.log_id)
            self.events.emit(EVENTS.ERROR, self._device.identifier, "Could not pair with device")

        await self._pairing_process.close()
        self._pairing_process = None
        return res

    async def connect(self) -> None:
        """Ensure the device is being supervised/connected (idempotent)."""
        self._is_enabled = True
        self._auth_failed = False  # a reconfigure/re-pair should retry after an auth failure
        self._start_connect_loop()

    def _start_connect_loop(self) -> None:
        if not self._connect_task and self._atv is None and self._is_enabled:
            self.events.emit(EVENTS.CONNECTING, self._device.identifier)
            self._connect_task = asyncio.create_task(self._connect_loop())
        else:
            _LOG.debug(
                "[%s] Not starting connect loop (ATV: %s, enabled: %s)",
                self.log_id,
                self._atv is None,
                self._is_enabled,
            )

    async def _connect_loop(self) -> None:
        _LOG.debug("[%s] Starting connect loop", self.log_id)
        start = self._loop.time()
        tries, network_retries = await self._try_connect()

        _LOG.debug("[%s] Connect loop ended", self.log_id)
        self._connect_task = None

        # Safety check for future refactoring and to satisfy linter
        if not self._atv:
            _LOG.error("[%s] Connection loop ended without successful connection", self.log_id)
            return

        # Set up listeners and start push updates.
        # pyatv blocks the facade immediately after close(), so any access here can raise
        # BlockedStateError if the connection was lost between _connect_once() returning and
        # this point.  We set self._atv.listener = self FIRST so that from this point forward
        # connection_lost/connection_closed callbacks will fire even if we crash mid-setup.
        try:
            self._atv.listener = self
            self._atv.push_updater.listener = self
            self._atv.push_updater.start()
            self._atv.audio.listener = self

            # Reset the backoff counter
            self._connection_attempts = 0
            self._command_timeouts.clear()

            await self._start_polling()

            self._refresh_after_connect(self._atv)

            self.events.emit(EVENTS.CONNECTED, self._device.identifier)
            # Always send the current output device: it may have changed during sleep, and an output devices
            # scan only sends an update if the list of devices changed.
            self.events.emit(EVENTS.UPDATE, self._device.identifier, {MediaAttr.SOUND_MODE: self.output_devices})
            _LOG.debug(
                "[%s] Connected in %.2fs (%d tries, %d network retries)",
                self.log_id,
                self._loop.time() - start,
                tries,
                network_retries,
            )
        except pyatv.exceptions.BlockedStateError as err:
            # The pyatv facade was already closed/blocked before we could finish setup.
            # This happens when the remote side drops the connection in the narrow window
            # after pyatv.connect() returns but before our listener is fully wired up.
            # Trigger a clean disconnect so the reconnect loop restarts.
            _LOG.warning(
                "[%s] Connection was lost during post-connect setup (%s): %s",
                self.log_id,
                err.args[0] if err.args else "blocked",
                err,
            )
            self._handle_disconnect()
        except Exception as err:  # noqa: BLE001
            _LOG.exception("[%s] Error during post-connect setup, reconnecting: %s", self.log_id, err)
            self._handle_disconnect(force=True)

    async def _try_connect(self) -> tuple[int, int]:
        """Connect until connected, disabled or authentication failed. Return the tries and network retries."""
        tries = 0
        network_retries = 0
        network_retry_end: float | None = None
        # Restarts after a stall are limited, so a slow network still connects
        stall_restarts = CONNECT_STALL_RESTARTS
        while self._is_enabled and self._atv is None and not self._auth_failed:
            tries += 1
            result = await self._connect_once(CONNECT_STALL_TIMEOUT if stall_restarts > 0 else None)
            if result is ConnectResult.CONNECTED:
                break
            if result is ConnectResult.STALLED:
                stall_restarts -= 1
                continue
            if result is ConnectResult.NETWORK_UNREACHABLE:
                now = self._loop.time()
                if network_retry_end is None:
                    network_retry_end = now + NETWORK_RETRY_TIMEOUT
                if now < network_retry_end:
                    network_retries += 1
                    await asyncio.sleep(NETWORK_RETRY_INTERVAL)
                    continue
                _LOG.warning("[%s] Could not connect, network not ready", self.log_id)
            self._connection_attempts += 1
            backoff = self._backoff()
            _LOG.debug("[%s] Trying to connect again in %ds", self.log_id, backoff)
            await asyncio.sleep(backoff)
        return tries, network_retries

    def _refresh_after_connect(self, atv: pyatv.interface.AppleTV) -> None:
        """Start the app list and output devices refresh after connect if the lists are stale."""
        # Fresh connection: allow one prompt fetch of the app list and output devices if they are
        # older than the refresh interval (resume from sleep does not need new lists), then
        # let the poll worker's time-based backoff take over (see _poll_worker). Reset the
        # latch/timers *before* the eager spawns below, and push the timers into the future
        # right after so the poll worker's first pass (~2s later) doesn't re-fetch what these
        # spawned tasks already fetched (or are about to).
        self._app_list_supported = True
        self._next_app_list_refresh = 0.0
        self._next_output_refresh = 0.0

        app_list_stale = time.time() - self._app_list_fetched_at >= APP_LIST_REFRESH_INTERVAL
        if app_list_stale and atv.features.in_state(FeatureState.Available, FeatureName.AppList):
            self._spawn_task(self._update_app_list())

        output_devices_stale = time.time() - self._output_devices_fetched_at >= OUTPUT_REFRESH_INTERVAL
        if output_devices_stale:
            self._spawn_task(self._update_output_devices())

        now = self._loop.time()
        self._next_app_list_refresh = now + APP_LIST_REFRESH_INTERVAL
        self._next_output_refresh = now + OUTPUT_REFRESH_INTERVAL

    async def _connect_once(self, stall_timeout: float | None = None) -> ConnectResult:
        try:
            # Reuse the latest AppleTV instance (Mac and IP) if defined to avoid a scan
            if self._apple_tv_conf is None:
                self._apple_tv_conf = await self._find_atv()
            if self._apple_tv_conf:
                await self._connect(self._apple_tv_conf, stall_timeout)
        except ConnectStalledError as err:
            _LOG.debug("[%s] %s, trying again", self.log_id, err)
            return ConnectResult.STALLED
        except pyatv.exceptions.AuthenticationError:
            _LOG.warning("[%s] Could not connect: authentication error", self.log_id)
            self._auth_failed = True
            self.events.emit(EVENTS.ERROR, self._device.identifier, "authentication_failed")
            return ConnectResult.FAILED
        except Exception as err:  # noqa: BLE001
            # asyncio.CancelledError is not caught: a cancelled connect loop must end, not retry (see disconnect)
            self._atv = None
            # OSError(101, 'Network is unreachable') or 10065 for Windows, raised directly or as cause
            cause = err if isinstance(err, OSError) else err.__cause__
            if isinstance(cause, OSError) and cause.errno in (101, 10065):
                _LOG.debug("[%s] Network may not be ready yet: %s", self.log_id, err)
                return ConnectResult.NETWORK_UNREACHABLE
            _LOG.warning("[%s] Could not connect: %s", self.log_id, err)
            # Reset AppleTV configuration in case this is the wrong conf (changed Mac or IP)
            self._apple_tv_conf = None
            return ConnectResult.FAILED
        return ConnectResult.CONNECTED if self._atv is not None else ConnectResult.FAILED

    async def _connect(self, conf: pyatv.interface.BaseConfig, stall_timeout: float | None = None) -> None:
        # We try to connect with all the protocols.
        # If something is not ready yet, we try again afterward
        missing_protocols = []
        available_protocols = 0

        for credential in self._device.credentials:
            if credential["protocol"] == AtvProtocol.COMPANION:
                protocol = Protocol.Companion
            elif credential["protocol"] == AtvProtocol.AIRPLAY:
                protocol = Protocol.AirPlay
            else:
                _LOG.error("[%s] Invalid protocol: %s", self.log_id, credential["protocol"])
                continue

            if conf.get_service(protocol) is not None:
                available_protocols += 1
                _LOG.debug("[%s] Setting credentials for %s", self.log_id, protocol)
                conf.set_credentials(protocol, credential["credentials"])
            else:
                missing_protocols.append(protocol.name)

        if missing_protocols:
            missing_protocols_str = ", ".join(missing_protocols)
            if not available_protocols or self._connection_attempts < PARTIAL_DISCOVERY_RETRIES:
                _LOG.warning(
                    "[%s] Protocols %s not found for %s (attempt %d); retrying discovery",
                    self.log_id,
                    missing_protocols_str,
                    conf.name,
                    self._connection_attempts + 1,
                )
                # The next scan may discover Companion; avoid caching partial results.
                self._apple_tv_conf = None
                return
            _LOG.warning(
                "[%s] Protocols %s still missing for %s after %d retries; connecting with limited functionality",
                self.log_id,
                missing_protocols_str,
                conf.name,
                self._connection_attempts,
            )

        _LOG.debug("[%s] Connecting to device", conf.name)
        # In case the device has been renamed
        if self._device.name != conf.name:
            self._device.name = conf.name

        self._atv = await self._pyatv_connect(conf, stall_timeout)

    async def _pyatv_connect(
        self, conf: pyatv.interface.BaseConfig, stall_timeout: float | None
    ) -> pyatv.interface.AppleTV:
        """Run pyatv.connect(). Raise ConnectStalledError if there is no progress within stall_timeout."""
        start = self._loop.time()
        last_progress = start

        def on_progress() -> None:
            nonlocal last_progress
            last_progress = self._loop.time()

        # Separate task: if connect finishes at the same time as the timeout, the instance can still be closed.
        # The task copies the context, so the protocols report their progress to on_progress.
        token = monkey_patch.connect_progress.set(on_progress)
        try:
            connect_task = self._loop.create_task(pyatv.connect(conf, self._loop))
        finally:
            monkey_patch.connect_progress.reset(token)
        end = start + CONNECT_TIMEOUT
        try:
            while not connect_task.done():
                wait_until = min(end, last_progress + stall_timeout) if stall_timeout else end
                timeout = wait_until - self._loop.time()
                if timeout <= 0:
                    break
                await asyncio.wait((connect_task,), timeout=timeout)
        except asyncio.CancelledError:
            self._discard_connect_task(connect_task)
            raise
        if not connect_task.done():
            self._discard_connect_task(connect_task)
            if stall_timeout and self._loop.time() < end:
                msg = f"connect stalled, no progress for {stall_timeout}s"
                raise ConnectStalledError(msg)
            msg = f"connect timed out after {CONNECT_TIMEOUT}s"
            raise TimeoutError(msg)
        return connect_task.result()

    @staticmethod
    def _discard_connect_task(task: asyncio.Task[pyatv.interface.AppleTV]) -> None:
        """Cancel a pending connect task, or close the instance it returned."""
        if not task.done():
            # pyatv closes partially connected protocols on cancel (see monkey_patch.patched_facade_connect)
            task.cancel()
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        elif not task.cancelled() and task.exception() is None:
            task.result().close()

    async def disconnect(self) -> None:
        """Disconnect from ATV."""
        _LOG.debug("[%s] Disconnecting from device", self.log_id)
        self._is_enabled = False
        await self._stop_polling()

        try:
            if self._atv:
                self._atv.close()
            if self._connect_task:
                self._connect_task.cancel()
        except Exception as err:  # noqa: BLE001
            _LOG.exception("[%s] An error occurred while disconnecting: %s", self.log_id, err)
        finally:
            self._atv = None
            self._connect_task = None

    def update_config(self, device: AtvDevice) -> None:
        """
        Swap in a reconfigured device (e.g. new address / mac_address / credentials).

        This drops the cached, resolved Apple TV configuration so the next connection
        attempt re-resolves the device with `_find_atv()` using the updated address and
        mac_address, instead of silently continuing to use the stale one.

        Does not itself disconnect or reconnect: callers that want the new configuration
        to take effect immediately should `disconnect()` before and `connect()` after.
        """
        if not device.credentials:
            device.credentials = []
        self._device = device
        self._apple_tv_conf = None
        if self._apple_music:
            self._spawn_task(self._apple_music.close())
        self._apple_music = self._create_apple_music(device)

    async def _start_polling(self) -> None:
        if self._atv is None:
            _LOG.warning("[%s] Polling not started, AppleTv object is None", self.log_id)
            self.events.emit(EVENTS.ERROR, self._device.identifier, "Polling not started, AppleTv object is None")
            return

        _LOG.debug("[%s] Starting polling task", self.log_id)
        self._polling = self._loop.create_task(self._poll_worker())

    async def _stop_polling(self) -> None:
        if self._polling:
            self._polling.cancel()
            self._polling = None
            _LOG.debug("[%s] Polling stopped", self.log_id)
        else:
            _LOG.debug("[%s] Polling was already stopped", self.log_id)

    async def _analyze_updated_data(self, update: dict[MediaAttr, Any], data: Playing) -> None:
        """Analyze and report updated data."""
        await self._process_artwork(update, data)

        raw_title = data.title or ""
        # TODO this should be a generic function and not just for the title.
        #      There's already `_replace_bad_chars` in driver.py which could be made a generic utility function.
        if raw_title.startswith("(null):"):  # workaround for Plex DVR
            raw_title = raw_title.removeprefix("(null):").strip()
        if raw_title != self._media_title:
            self._media_title = raw_title
            update[MediaAttr.MEDIA_TITLE] = raw_title

        raw_artist = data.artist or ""
        if raw_artist != self._media_artist:
            self._media_artist = raw_artist
            update[MediaAttr.MEDIA_ARTIST] = raw_artist

        raw_album = data.album or ""
        if raw_album != self._media_album:
            self._media_album = raw_album
            update[MediaAttr.MEDIA_ALBUM] = raw_album

        if data.position is not None and data.position != self._media_position:
            self._media_position = data.position
            update[MediaAttr.MEDIA_POSITION] = self._media_position or 0
            self._media_position_updated_at = datetime.datetime.now(datetime.UTC)
            update[MediaAttr.MEDIA_POSITION_UPDATED_AT] = self.media_position_updated_at
        if data.total_time is not None and data.total_time != self._media_duration:
            self._media_duration = data.total_time
            update[MediaAttr.MEDIA_DURATION] = self._media_duration or 0

        if (
            data.media_type is not None  # pyright: ignore[reportUnnecessaryComparison]
            and (media_type := MEDIA_TYPE_MAPPING.get(data.media_type, MediaContentType.VIDEO))
            != self._media_content_type
        ):
            self._media_content_type = media_type
            update[MediaAttr.MEDIA_TYPE] = self._media_content_type

        if data.repeat is not None and (repeat := REPEAT_MAPPING.get(data.repeat, RepeatMode.OFF)) != self._repeat:
            self._repeat = repeat
            update[MediaAttr.REPEAT] = self._repeat

        if data.shuffle is not None and (data.shuffle != ShuffleState.Off) != self._shuffle:
            self._shuffle = data.shuffle != ShuffleState.Off
            update[MediaAttr.SHUFFLE] = self._shuffle

    async def _process_playing_update(self, data: pyatv.interface.Playing) -> None:
        # store current state: used in `media_state` property
        self._device_state = data.device_state

        update: dict[MediaAttr, Any] = {MediaAttr.STATE: self.media_state}

        reset_playback_info = self._device_state not in [
            DeviceState.Playing,
            DeviceState.Paused,
            DeviceState.Loading,
            DeviceState.Seeking,
        ]
        # image operations are expensive, so we only do it when the hash changed
        if reset_playback_info:
            self.reset_media_data(update)
            # Send None for data so that artwork is cleared
            await self._process_artwork(update, None)
        else:
            await self._analyze_updated_data(update, data)

        if (
            self._atv
            and self._atv.metadata.app
            and self._is_feature_available(FeatureName.App)
            and (raw_source := self._atv.metadata.app.name)
        ):
            # TODO: Not sure if safe
            source = replace_bad_chars(raw_source)
            if source != self._source:
                self._source = source
                update[MediaAttr.SOURCE] = self._source

        self.events.emit(EVENTS.UPDATE, self._device.identifier, update)

    async def _update_app_list(self) -> None:
        if not self._atv:
            _LOG.warning("[%s] App list not updated, ATV not initialized", self.log_id)
            return
        _LOG.debug("[%s] Updating app list", self.log_id)
        try:
            app_list = sorted(await self._atv.apps.app_list(), key=lambda item: (item.name or "").lower())
            if not app_list:
                _LOG.info("[%s] No apps found, trying again later", self.log_id)
                return
            self._app_list_fetched_at = time.time()
            new_app_list = {app.name: app.identifier for app in app_list if app.name}
            if new_app_list == self._app_list:
                return
            # Replace atomically: launch commands may arrive while fetching the app list.
            self._app_list = new_app_list
            self._store_cache()
            update: dict[MediaAttr, Any] = {MediaAttr.SOURCE_LIST: list(self._app_list.keys())}
        except pyatv.exceptions.NotSupportedError:
            _LOG.warning("[%s] App list is not supported", self.log_id)
            self._app_list_supported = False
            self._app_list.clear()
            update = {MediaAttr.SOURCE_LIST: []}
        except pyatv.exceptions.ProtocolError:
            _LOG.warning("[%s] App list: protocol error", self.log_id)
            return
        except pyatv.exceptions.BlockedStateError:
            # Connection was closed while we were fetching the app list; ignore silently.
            _LOG.debug("[%s] Connection closed during app list update, skipping", self.log_id)
            return

        self.events.emit(EVENTS.UPDATE, self._device.identifier, update)

    def _load_cache(self) -> None:
        if self._cache_file is None:
            return
        try:
            with self._cache_file.open(encoding="utf-8") as f:
                data = json.load(f)
            # AttributeError if the file has an invalid format
            apps = {str(k): str(v) for k, v in data.get("apps", {}).items()}
            output_devices = {str(k): str(v) for k, v in data.get("output_devices", {}).items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, AttributeError) as err:
            _LOG.warning("[%s] Cannot read cache: %s", self.log_id, err)
            return
        self._app_list = apps
        self._available_output_devices = output_devices
        self._rebuild_output_devices()
        _LOG.debug("[%s] Loaded cache: %d apps, %d output devices", self.log_id, len(apps), len(output_devices))

    def remove_cache(self) -> None:
        """Delete the cache file and stop writing it."""
        cache_file, self._cache_file = self._cache_file, None
        if cache_file is None:
            return
        try:
            cache_file.unlink(missing_ok=True)
        except OSError as err:
            _LOG.warning("[%s] Cannot delete cache: %s", self.log_id, err)

    def _store_cache(self) -> None:
        if self._cache_file is None:
            return
        tmp_file = self._cache_file.with_suffix(".tmp")
        data = {"apps": self._app_list, "output_devices": self._available_output_devices}
        try:
            with tmp_file.open("w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            tmp_file.replace(self._cache_file)
        except OSError as err:
            _LOG.warning("[%s] Cannot write cache: %s", self.log_id, err)

    async def _update_output_devices(self) -> None:
        _LOG.debug("[%s] Updating available output devices list", self.log_id)
        try:
            atvs = await pyatv.scan(self._loop)
            if self._atv is None:
                return
            id_to_name = self._build_id_to_name_map(atvs)
            current_id = self._atv.device_info.output_device_id if self._atv.device_info else None
            # sort the devices, or we'd risk providing different results each time the method runs
            # depending on the order devices are discovered
            device_ids: list[str] = sorted(
                (d for d in id_to_name if d != current_id),
                key=lambda d: id_to_name[d].casefold(),
            )
            available_output_devices = {d: id_to_name[d] for d in device_ids}
            self._output_devices_fetched_at = time.time()
        except pyatv.exceptions.NotSupportedError:
            _LOG.warning("[%s] Output devices listing is not supported", self.log_id)
            return
        except pyatv.exceptions.ProtocolError:
            _LOG.warning("[%s] Output devices: protocol error", self.log_id)
            return
        except pyatv.exceptions.BlockedStateError:
            # Connection was closed while we were fetching output devices; ignore silently.
            _LOG.debug("[%s] Connection closed during output device update, skipping", self.log_id)
            return
        # Always rebuild: the Apple TV name in the first entry can change without a change of the devices.
        old_output_devices = self._output_devices
        self._available_output_devices = available_output_devices
        self._rebuild_output_devices()
        if self._output_devices == old_output_devices:
            return
        self._store_cache()
        update: dict[str, Any] = {}
        update[MediaAttr.SOUND_MODE_LIST] = self.output_devices_combinations
        update[MediaAttr.SOUND_MODE] = self.output_devices

        _LOG.debug("[%s] Updated sound mode list: %s", self.log_id, json.dumps(update))
        self.events.emit(EVENTS.UPDATE, self._device.identifier, update)

    def _rebuild_output_devices(self) -> None:
        # Build combinations of output devices. The first device in the list is the current Apple TV.
        # When selecting this entry, it will disable all output devices
        self._output_devices = OrderedDict()
        self._output_devices[self._device.name] = frozenset()
        self._build_output_devices_list(self._available_output_devices, list(self._available_output_devices))

    # used to not let the output devices list grow uncontrolled
    _MAX_OUTPUT_DEVICE_ENTRIES = 64

    def _build_output_devices_list(self, id_to_name: dict[str, str], device_ids: list[str]) -> None:
        """Build output device list, capped at _MAX_OUTPUT_DEVICE_ENTRIES."""
        max_devices_per_group = min(len(device_ids), 4)
        for group_size in range(1, max_devices_per_group + 1):
            for combination in itertools.combinations(device_ids, group_size):
                if len(self._output_devices) >= self._MAX_OUTPUT_DEVICE_ENTRIES:
                    return
                names = [id_to_name[d] for d in combination if d in id_to_name]
                entry_name = ", ".join(sorted(names, key=str.casefold))
                self._output_devices[entry_name] = frozenset(combination)

    @staticmethod
    def _build_id_to_name_map(atvs: list[BaseConfig]) -> dict[str, str]:
        """Build a mapping of output_device_id -> name for the given scan results."""
        id_to_name: dict[str, str] = {}
        for atv in atvs:
            device_info = cast("Any", atv.device_info)
            if device_info is None:
                continue
            output_id = device_info.output_device_id
            if output_id is None:
                continue
            id_to_name[output_id] = atv.name
        return id_to_name

    async def _poll_worker(self) -> None:
        await asyncio.sleep(2)
        _LOG.debug("[%s] Polling started with interval %ds", self.log_id, self._poll_interval)
        while self._atv is not None:
            update: dict[MediaAttr, Any] = {}

            app_name = self.app_name
            if app_name:
                # TODO: Not sure if safe
                update[MediaAttr.SOURCE] = replace_bad_chars(app_name)

            try:
                if data := await self._atv.metadata.playing():
                    await self._analyze_updated_data(update, data)
                    self._device_state = data.device_state
                else:
                    # No playback data available, clear the artwork
                    await self._process_artwork(update, None)
            except pyatv.exceptions.BlockedStateError as ex:
                # The pyatv facade was closed under us; trigger a clean reconnect and exit.
                _LOG.warning("[%s] Polling: connection blocked, triggering reconnect: %s", self.log_id, ex)
                self._handle_disconnect()
                return
            except (pyatv.exceptions.ConnectionFailedError, pyatv.exceptions.ConnectionLostError) as ex:
                # Connection was lost during a poll; let _handle_disconnect restart the loop.
                _LOG.warning("[%s] Polling: connection lost, triggering reconnect: %s", self.log_id, ex)
                self._handle_disconnect()
                return
            except pyatv.exceptions.NotSupportedError:
                pass
            except Exception as ex:  # noqa: BLE001
                _LOG.error("[%s] Polling error: %s", self.log_id, ex)

            update[MediaAttr.STATE] = self.media_state
            self.events.emit(EVENTS.UPDATE, self._device.identifier, update)

            now = self._loop.time()
            if self._app_list_supported and now >= self._next_app_list_refresh:
                self._next_app_list_refresh = now + APP_LIST_REFRESH_INTERVAL
                await self._update_app_list()
            if now >= self._next_output_refresh:
                self._next_output_refresh = now + OUTPUT_REFRESH_INTERVAL
                await self._update_output_devices()

            await asyncio.sleep(self._poll_interval)
        _LOG.debug("[%s] Polling task stopped", self.log_id)

    @property
    def power_state(self) -> PowerState:
        """
        Get the current power state of the device.

        :return: The power state or PowerState.Unknown if not available.
        """
        # Take special care accessing power state: it might not be available depending on protocol,
        # or if the device is not connected
        if self._atv and self._is_feature_available(FeatureName.PowerState):
            return self._atv.power.power_state
        return PowerState.Unknown

    async def _process_artwork(self, update: dict[Any, Any], data: pyatv.interface.Playing | None) -> None:
        if not self._atv:
            return
        current_media_image_url = self._media_image_url
        if self._device_state not in [DeviceState.Idle, DeviceState.Stopped]:
            try:
                if data:
                    playback_hash = hash((data.title, data.artist, data.album))
                    # Hash has changed, invalidate/update cache
                    if PLAYING_STATE_CACHE.get(self._device.identifier) != playback_hash:
                        ARTWORK_CACHE.pop(self._device.identifier, None)
                        PLAYING_STATE_CACHE[self._device.identifier] = playback_hash
                else:
                    # No way of knowing if playback changed, clear cache so that the artwork is sent again
                    ARTWORK_CACHE.pop(self._device.identifier, None)
                    PLAYING_STATE_CACHE.pop(self._device.identifier, None)
                    # Send empty artwork so that it's not stuck in the UI
                    self._media_image_url = ""
                    if self._media_image_url != current_media_image_url:
                        update[MediaAttr.MEDIA_IMAGE_URL] = self._media_image_url
                    return

                artwork = await self._atv.metadata.artwork(width=ARTWORK_WIDTH, height=ARTWORK_HEIGHT)
                if artwork:
                    artwork_hash = hashlib.md5(artwork.bytes, usedforsecurity=False).digest()
                    # Check hash of the artwork to avoid processing it again if it's unchanged
                    if ARTWORK_CACHE.get(self._device.identifier) == artwork_hash:
                        return
                    artwork_encoded = "data:image/png;base64," + base64.b64encode(artwork.bytes).decode("utf-8")
                    self._media_image_url = artwork_encoded
                    if self._media_image_url != current_media_image_url:
                        update[MediaAttr.MEDIA_IMAGE_URL] = self._media_image_url
                    ARTWORK_CACHE[self._device.identifier] = artwork_hash
            except Exception as err:  # noqa: BLE001
                _LOG.warning("[%s] Error while updating the artwork: %s", self.log_id, err)
        else:
            # Not playing - clear caches so that artwork is sent again when playback starts
            ARTWORK_CACHE.pop(self._device.identifier, None)
            PLAYING_STATE_CACHE.pop(self._device.identifier, None)
            # Send empty artwork so that it's not stuck in the UI
            self._media_image_url = ""
            if self._media_image_url != current_media_image_url:
                update[MediaAttr.MEDIA_IMAGE_URL] = self._media_image_url

    def _is_feature_available(self, feature: FeatureName) -> bool:
        if self._atv:
            try:
                return self._atv.features.in_state(FeatureState.Available, feature)
            except pyatv.exceptions.BlockedStateError:
                return False
        return False

    async def _system_status(self) -> SystemStatus:
        try:
            # TODO check if there's a nicer way to get to the CompanionAPI
            # Screensaver state is only accessible in SystemStatus
            # This call will raise an exception for tvOS >= 18.4 until it is resolved (or feature removed)
            # See https://github.com/postlund/pyatv/issues/2648
            if self._atv:
                main_instance = getattr(self._atv.apps, "main_instance", None)
                if isinstance(main_instance, CompanionApps):
                    api = getattr(main_instance, "api", None)
                    if isinstance(api, CompanionAPI):
                        return await api.fetch_attention_state()
        except Exception as ex:  # noqa: BLE001
            _LOG.debug("[%s] Failed to fetch system status: %s", self.log_id, ex)
        return SystemStatus.Unknown

    async def screensaver_active(self) -> bool:
        """Check if screensaver is active."""
        return await self._system_status() == SystemStatus.Screensaver

    @async_handle_atvlib_errors
    async def turn_on(self) -> StatusCodes:
        """Turn device on."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.power.turn_on()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def turn_off(self) -> StatusCodes:
        """Turn device off."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.power.turn_off()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def play_pause(self) -> StatusCodes:
        """Toggle between play and pause."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        await self._atv.remote_control.play_pause()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def play(self) -> StatusCodes:
        """Start playback."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        await self._atv.remote_control.play()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def pause(self) -> StatusCodes:
        """Pause playback."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        await self._atv.remote_control.pause()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def stop(self) -> StatusCodes:
        """Stop playback."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        await self._atv.remote_control.stop()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def fast_forward(self) -> StatusCodes:
        """Long press key right for fast-forward."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        await self._atv.remote_control.right(InputAction.Hold)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def rewind(self) -> StatusCodes:
        """Long press key left for rewind."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        await self._atv.remote_control.left(InputAction.Hold)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def fast_forward_companion(self) -> StatusCodes:
        """Fast-forward using companion protocol."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        companion = cast("FacadeRemoteControl", self._atv.remote_control).get(Protocol.Companion)
        if companion:
            if self._playback_state == PlaybackState.REWIND:
                await self.stop_fast_forward_rewind()
            await companion.api.mediacontrol_command(command=MediaControlCommand.FastForwardBegin)
            self._playback_state = PlaybackState.FAST_FORWARD
        else:
            await self._atv.remote_control.right(InputAction.Hold)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def rewind_companion(self) -> StatusCodes:
        """Rewind using companion protocol."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        companion = cast("FacadeRemoteControl", self._atv.remote_control).get(Protocol.Companion)
        if companion:
            if self._playback_state == PlaybackState.FAST_FORWARD:
                await self.stop_fast_forward_rewind()
            await companion.api.mediacontrol_command(command=MediaControlCommand.RewindBegin)
            self._playback_state = PlaybackState.REWIND
        else:
            await self._atv.remote_control.left(InputAction.Hold)
        return StatusCodes.OK

    async def fast_forward_companion_end(self) -> None:
        """Fast-forward using companion protocol."""
        if self._atv is None:
            return
        companion = cast("FacadeRemoteControl", self._atv.remote_control).get(Protocol.Companion)
        if companion:
            await companion.api.mediacontrol_command(command=MediaControlCommand.FastForwardEnd)
            self._playback_state = PlaybackState.NORMAL

    async def rewind_companion_end(self) -> None:
        """Rewind using companion protocol."""
        if self._atv is None:
            return
        companion = cast("FacadeRemoteControl", self._atv.remote_control).get(Protocol.Companion)
        if companion:
            await companion.api.mediacontrol_command(command=MediaControlCommand.RewindEnd)
            self._playback_state = PlaybackState.NORMAL

    async def stop_fast_forward_rewind(self) -> bool:
        """Stop fast forward or rewind if running."""
        if self._playback_state == PlaybackState.NORMAL:
            return False
        if self._playback_state == PlaybackState.FAST_FORWARD:
            await self.fast_forward_companion_end()
        else:
            await self.rewind_companion_end()
        return True

    @async_handle_atvlib_errors
    async def next(self) -> StatusCodes:
        """Press key next."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        if self._is_feature_available(FeatureName.Next):  # to prevent timeout errors
            await self._atv.remote_control.next()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def previous(self) -> StatusCodes:
        """Press key previous."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        if self._is_feature_available(FeatureName.Previous):
            await self._atv.remote_control.previous()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def skip_forward(self) -> StatusCodes:
        """Skip forward a time interval.

        Skip interval is typically 15-30s, but is decided by the app.
        """
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        if self._is_feature_available(FeatureName.SkipForward):
            await self._atv.remote_control.skip_forward()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def skip_backward(self) -> StatusCodes:
        """Skip backwards a time interval.

        Skip interval is typically 15-30s, but is decided by the app.
        """
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self.stop_fast_forward_rewind()
        if self._is_feature_available(FeatureName.SkipBackward):
            await self._atv.remote_control.skip_backward()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def set_repeat(self, mode: str) -> StatusCodes:
        """Change repeat state."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if self._is_feature_available(FeatureName.Repeat):
            match mode:
                case "OFF":
                    repeat = RepeatState.Off
                case "ALL":
                    repeat = RepeatState.All
                case "ONE":
                    repeat = RepeatState.Track
                case _:
                    return StatusCodes.BAD_REQUEST
            await self._atv.remote_control.set_repeat(repeat)
            return StatusCodes.OK
        return StatusCodes.BAD_REQUEST

    @async_handle_atvlib_errors
    async def set_shuffle(self, mode: bool) -> StatusCodes:  # noqa: FBT001 — single-arg setter
        """Change shuffle mode to on or off."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if self._is_feature_available(FeatureName.Shuffle):
            await self._atv.remote_control.set_shuffle(ShuffleState.Albums if mode else ShuffleState.Off)
            return StatusCodes.OK
        return StatusCodes.SERVICE_UNAVAILABLE

    @async_handle_atvlib_errors
    async def volume_up(self) -> StatusCodes:
        """Press key volume up."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        try:
            await self._atv.audio.volume_up()
        except TimeoutError:
            return self._volume_timed_out("volume_up")
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def volume_down(self) -> StatusCodes:
        """Press key volume down."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        try:
            await self._atv.audio.volume_down()
        except TimeoutError:
            return self._volume_timed_out("volume_down")
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def volume_set(self, volume_level: float | None) -> StatusCodes:
        """Set volume level to all connected devices."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if volume_level is None:
            return StatusCodes.BAD_REQUEST
        audio_facade: FacadeAudio = cast("FacadeAudio", self._atv.audio)
        audio: MrpAudio | None = audio_facade.get(Protocol.MRP) if audio_facade else None
        if audio:
            tasks: list[Coroutine[Any, Any, Any]] = [audio.set_volume(volume_level)]
            # If global volume is set, apply volume to all connected devices
            if self._device.global_volume:
                output_devices = audio.output_devices
                output_devices_ids = [device.identifier for device in output_devices]
                current_output_id = (
                    self._atv.device_info.output_device_id
                    if self._atv.device_info is not None  # pyright: ignore[reportUnnecessaryComparison]
                    else None
                )
                for device_id in output_devices_ids:
                    if device_id == current_output_id:
                        continue
                    tasks.append(audio.protocol.send(messages.set_volume(device_id, volume_level / 100.0)))
            try:
                async with asyncio.timeout(5):
                    await asyncio.gather(*tasks)
            except TimeoutError:
                return self._volume_timed_out("volume_set")
            return StatusCodes.OK
        return StatusCodes.SERVICE_UNAVAILABLE

    def _volume_timed_out(self, command: str) -> StatusCodes:
        """Handle a timeout of a volume command.

        pyatv waits for a volume change event, which does not come on every working connection,
        e.g. when the volume is at its limit. Do not count it as a command timeout.
        """
        _LOG.warning("[%s] Operation timed out: %s()", self.log_id, command)
        return StatusCodes.TIMEOUT

    @async_handle_atvlib_errors
    async def cursor_up(self) -> StatusCodes:
        """Press key up."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.up()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def cursor_down(self) -> StatusCodes:
        """Press key down."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.down()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def cursor_left(self) -> StatusCodes:
        """Press key left."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.left()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def cursor_right(self) -> StatusCodes:
        """Press key right."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.right()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def cursor_select(self) -> StatusCodes:
        """Press key select."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.select()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def context_menu(self) -> StatusCodes:
        """Press and hold select key for one second to bring up context menu in most apps."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.select(InputAction.Hold)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def home(self) -> StatusCodes:
        """Press key home."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.home()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def control_center(self) -> StatusCodes:
        """Show control center: press and hold home key for one second."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.control_center()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def menu(self) -> StatusCodes:
        """Press key menu."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.menu()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def top_menu(self) -> StatusCodes:
        """Go to top menu: press and hold menu key for one second."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.menu(InputAction.Hold)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def channel_up(self) -> StatusCodes:
        """Select next channel."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if self._is_feature_available(FeatureName.ChannelUp):
            await self._atv.remote_control.channel_up()
            return StatusCodes.OK
        return StatusCodes.SERVICE_UNAVAILABLE

    @async_handle_atvlib_errors
    async def channel_down(self) -> StatusCodes:
        """Select previous channel."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if self._is_feature_available(FeatureName.ChannelDown):
            await self._atv.remote_control.channel_down()
            return StatusCodes.OK
        return StatusCodes.SERVICE_UNAVAILABLE

    @async_handle_atvlib_errors
    async def screensaver(self) -> StatusCodes:
        """Start screensaver."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        try:
            if self._is_feature_available(FeatureName.Screensaver):
                await self._atv.remote_control.screensaver()
        except pyatv.exceptions.ProtocolError:
            # workaround: command succeeds and screensaver is started, but always returns
            # ProtocolError: Command _hidC failed
            pass
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def launch_app(self, app_name: str) -> StatusCodes:
        """Launch an app based on bundle ID or URL."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if not self._is_feature_available(FeatureName.LaunchApp):
            _LOG.warning("[%s] Launch app is not supported by the active connection", self.log_id)
            return StatusCodes.SERVICE_UNAVAILABLE

        bundle_id_or_url = self._app_list.get(app_name, app_name)
        try:
            await self._atv.apps.launch_app(bundle_id_or_url)
            return StatusCodes.OK
        except pyatv.exceptions.NotSupportedError:
            _LOG.warning("[%s] Launch app is not supported", self.log_id)
        except pyatv.exceptions.ProtocolError:
            _LOG.warning("[%s] Launch app: protocol error", self.log_id)
        return StatusCodes.SERVICE_UNAVAILABLE

    @async_handle_atvlib_errors
    async def play_music(self, track_ids: list[int], album_id: int | None = None) -> StatusCodes:
        """Play songs from the Apple Music catalog in the Music app."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        mrp = cast("FacadeRemoteControl", self._atv.remote_control).get(Protocol.MRP)
        if mrp is None:
            _LOG.warning("[%s] Playing music is not supported by the active connection", self.log_id)
            return StatusCodes.SERVICE_UNAVAILABLE
        await apple_music_queue.play_tracks(mrp.protocol, track_ids, album_id)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def app_switcher(self) -> StatusCodes:
        """Press the TV/Control Center button two times to open the App Switcher."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.home(InputAction.DoubleTap)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def toggle_guide(self) -> StatusCodes:
        """Toggle the EPG."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.guide()
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def set_output_device(self, device_name: str) -> StatusCodes:
        """Set output device selection."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        device_entry = self._output_devices.get(device_name, None)
        if device_entry is None:
            _LOG.warning(
                "[%s] Output device not found in the list %s (list : %s)",
                self.log_id,
                device_name,
                self.output_devices_combinations,
            )
            return StatusCodes.BAD_REQUEST
        output_devices = self._atv.audio.output_devices
        if len(device_entry) == 0 and len(output_devices) == 0:
            return StatusCodes.OK
        device_ids = [device.identifier for device in output_devices]

        _LOG.debug("[%s] Removing output devices: %s", self.log_id, device_ids)
        # pyatv mistypes the signature as `*devices: List[str]`; runtime expects each id unpacked.
        await self._atv.audio.remove_output_devices(*device_ids)  # pyright: ignore[reportArgumentType]
        if len(device_entry) == 0:
            return StatusCodes.OK

        # Add current AppleTV device to the list unless it is already there
        new_output_devices = list(device_entry)
        device_info = self._atv.device_info
        current_device_id = (
            device_info.output_device_id if device_info is not None else None  # pyright: ignore[reportUnnecessaryComparison]
        )
        if current_device_id is not None and current_device_id not in new_output_devices:
            new_output_devices.append(current_device_id)

        _LOG.debug("[%s] Setting output devices: %s", self.log_id, new_output_devices)
        # pyatv mistypes the signature as `*devices: List[str]`; runtime expects each id unpacked.
        await self._atv.audio.set_output_devices(*new_output_devices)  # pyright: ignore[reportArgumentType]
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def set_media_position(self, media_position: int) -> StatusCodes:
        """Set media position."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        await self._atv.remote_control.set_position(media_position)
        return StatusCodes.OK

    @async_handle_atvlib_errors
    async def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int) -> StatusCodes:
        """Generate a swipe gesture."""
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        touch_facade: FacadeTouchGestures = cast("FacadeTouchGestures", self._atv.touch)
        if touch_facade.get(Protocol.Companion):
            await touch_facade.swipe(start_x, start_y, end_x, end_y, duration_ms)
            return StatusCodes.OK
        msg = "Touch gestures not supported"
        raise pyatv.exceptions.CommandError(msg)

    @async_handle_atvlib_errors
    async def send_hid_key(self, use_page: int, usage: int) -> StatusCodes:
        """Send a short HID key press.

        :param use_page: HID usage page (1 Generic Desktop, 7 Keyboard, 12 Consumer)
        :param usage: HID key usage
        """
        assert self._atv is not None  # noqa: S101 — guaranteed by @async_handle_atvlib_errors
        if self._atv:
            main_instance = getattr(self._atv.remote_control, "main_instance", None)
            if isinstance(main_instance, MrpRemoteControl):
                protocol: MrpProtocol = main_instance.protocol
                send_hid_event = cast("Any", messages.send_hid_event)
                await protocol.send(send_hid_event(use_page, usage, True))  # noqa: FBT003
                await protocol.send(send_hid_event(use_page, usage, False))  # noqa: FBT003
                return StatusCodes.OK
        _LOG.warning("[%s] send HID key not supported (%d, %d)", self.log_id, use_page, usage)
        return StatusCodes.SERVICE_UNAVAILABLE

    def reset_media_data(self, attributes: dict[MediaAttr, Any]) -> None:
        """Reset media metadata."""
        attributes[MediaAttr.MEDIA_POSITION] = 0
        attributes[MediaAttr.MEDIA_DURATION] = 0
        attributes[MediaAttr.MEDIA_IMAGE_URL] = ""
        attributes[MediaAttr.MEDIA_TITLE] = ""
        attributes[MediaAttr.MEDIA_ARTIST] = ""
        attributes[MediaAttr.MEDIA_ALBUM] = ""
        attributes[MediaAttr.MEDIA_TYPE] = ""
        attributes[MediaAttr.REPEAT] = RepeatMode.OFF
        attributes[MediaAttr.SHUFFLE] = False
        attributes[MediaAttr.SOURCE] = ""
        self._media_position = None
        self._media_duration = None
        self._media_image_url = None
        self._media_title = None
        self._media_artist = None
        self._media_album = None
        self._media_content_type = MediaContentType.VIDEO
        self._repeat = RepeatMode.OFF
        self._shuffle = None
        self._source = None

    @debounce(1)
    async def deferred_state_update(self) -> None:
        """Defer state update."""
        attribute_state = self.media_state
        if attribute_state and attribute_state not in [
            MediaState.PLAYING,
            MediaState.PAUSED,
            MediaState.BUFFERING,
        ]:
            # if nothing is playing: clear the playing information
            attributes: dict[MediaAttr, Any] = {}
            self.reset_media_data(attributes)
            self.events.emit(EVENTS.UPDATE, self.device_config.identifier, attributes)
