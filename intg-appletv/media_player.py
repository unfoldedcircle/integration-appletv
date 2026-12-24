"""
Media-player entity functions.

:copyright: (c) 2023 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
from enum import StrEnum
import logging
from typing import Any, cast

from pyatv.const import PowerState
from typing_extensions import override
from ucapi import IntegrationAPI, RepeatMode, StatusCodes
from ucapi.media_player import (
    Attributes,
    BrowseOptions,
    BrowseResults,
    Commands,
    DeviceClasses,
    Features,
    MediaPlayer,
    Options,
    SearchOptions,
    SearchResults,
    States,
)

from apple_music import SEARCH_LIBRARY_CLASS, SEARCH_MEDIA_CLASSES
from apple_music_token import AppleMusicError
from config import AtvDevice
from entities import AppleTVEntity
from hid import UsagePage
from hid.consumer_control_code import ConsumerControlCode
from tv import AppleTv
from utils import filter_attributes, key_update_helper

_LOG = logging.getLogger(__name__)
# Experimental features don't seem to work / supported (yet) with ATV4
ENABLE_REPEAT_FEAT = False
ENABLE_SHUFFLE_FEAT = False

_AVAILABLE_ATTRIBUTES = [
    Attributes.STATE,
    Attributes.MUTED,
    Attributes.VOLUME,
    Attributes.MEDIA_TYPE,
    Attributes.MEDIA_IMAGE_URL,
    Attributes.MEDIA_TITLE,
    Attributes.MEDIA_ALBUM,
    Attributes.MEDIA_ARTIST,
    Attributes.MEDIA_POSITION,
    Attributes.MEDIA_DURATION,
    Attributes.MEDIA_POSITION_UPDATED_AT,
    Attributes.SOURCE_LIST,
    Attributes.SOURCE,
    Attributes.SOUND_MODE_LIST,
    Attributes.SOUND_MODE,
    Attributes.SHUFFLE,
    Attributes.REPEAT,
    Attributes.MEDIA_ID,
]


class SimpleCommands(StrEnum):
    """Additional simple commands of the Apple TV not covered by media-player features."""

    TOP_MENU = "TOP_MENU"
    """Go to home screen."""
    APP_SWITCHER = "APP_SWITCHER"
    """Show running applications."""
    SCREENSAVER = "SCREENSAVER"
    """Run screensaver."""
    SKIP_FORWARD = "SKIP_FORWARD"
    """Skip forward a time interval."""
    SKIP_BACKWARD = "SKIP_BACKWARD"
    """Skip backward a time interval."""
    FAST_FORWARD_BEGIN = "FAST_FORWARD_BEGIN"
    """Fast forward using Companion protocol."""
    REWIND_BEGIN = "REWIND_BEGIN"
    """Rewind using Companion protocol."""
    SWIPE_LEFT = "SWIPE_LEFT"
    """Swipe left using Companion protocol."""
    SWIPE_RIGHT = "SWIPE_RIGHT"
    """Swipe right using Companion protocol."""
    SWIPE_UP = "SWIPE_UP"
    """Swipe up using Companion protocol."""
    SWIPE_DOWN = "SWIPE_DOWN"
    """Swipe down using Companion protocol."""
    PLAY = "PLAY"
    """Send play command. App specific! Some treat it as play_pause."""
    PAUSE = "PAUSE"
    """Send pause command. App specific! Some treat it as play_pause."""
    PLAY_PAUSE_KEY = "PLAY_PAUSE_KEY"
    """Alternative play/pause command by sending a HID key press."""


def _get_cmd_param(name: str, params: dict[str, Any] | None) -> str | bool | None:
    if params is None:
        return None
    return params.get(name)


class AppleTVMediaPlayer(MediaPlayer, AppleTVEntity):
    """Representation of an AppleTV Media Player entity."""

    def __init__(
        self,
        config_device: AtvDevice,
        device: AppleTv,
        api: IntegrationAPI,
    ):
        """Initialize the class."""
        self._device = device
        self._assumed_state: States = States.OFF
        """Fallback state if device power state is not available."""
        # entity_id = create_entity_id(config_device.name, EntityTypes.MEDIA_PLAYER)
        entity_id = config_device.identifier
        features = [
            Features.ON_OFF,
            Features.TOGGLE,
            Features.VOLUME,
            Features.VOLUME_UP_DOWN,
            Features.MUTE_TOGGLE,
            Features.PLAY_PAUSE,
            Features.STOP,
            Features.NEXT,
            Features.PREVIOUS,
            Features.MEDIA_DURATION,
            Features.MEDIA_POSITION,
            Features.MEDIA_TITLE,
            Features.MEDIA_ARTIST,
            Features.MEDIA_ALBUM,
            Features.MEDIA_IMAGE_URL,
            Features.MEDIA_TYPE,
            Features.HOME,
            Features.CHANNEL_SWITCHER,
            Features.DPAD,
            Features.SELECT_SOURCE,
            Features.CONTEXT_MENU,
            Features.MENU,
            Features.REWIND,
            Features.FAST_FORWARD,
            Features.SELECT_SOUND_MODE,
            Features.SEEK,
            Features.GUIDE,
        ]
        if ENABLE_REPEAT_FEAT:
            features.append(Features.REPEAT)
        if ENABLE_SHUFFLE_FEAT:
            features.append(Features.SHUFFLE)

        attributes = filter_attributes(device.attributes, Attributes)
        if config_device.apple_music:
            features += [
                Features.PLAY_MEDIA,
                Features.BROWSE_MEDIA,
                Features.SEARCH_MEDIA,
                Features.SEARCH_MEDIA_CLASSES,
            ]
            search_classes = list(SEARCH_MEDIA_CLASSES)
            if config_device.apple_music_user_token:
                search_classes.append(SEARCH_LIBRARY_CLASS)
            attributes[Attributes.SEARCH_MEDIA_CLASSES] = search_classes
        options: dict[str, list[Any]] = {Options.SIMPLE_COMMANDS: list(SimpleCommands)}
        cast("Any", super()).__init__(
            entity_id, config_device.name, features, attributes, device_class=DeviceClasses.TV, options=options
        )
        AppleTVEntity.__init__(self, entity_id, api)

    @property
    @override
    def atv_id(self) -> str:
        """Return the device identifier."""
        return self._device.identifier

    @override
    def state_from_media_player_state(self, state: States) -> States:
        """Map media-player state. Pass through state."""
        return state

    async def _playpause_in_screensaver(self) -> StatusCodes | None:
        """
        Mimic the original ATV remote behaviour (one can also call it a bunch of workarounds).

        Screensaver active: play/pause button exits screensaver. If a playback was paused, resume it.

        :return: None if screensaver was not active, a StatusCode otherwise
        """
        # tvOS 18.4 will raise an exception https://github.com/postlund/pyatv/issues/2648
        # Screensaver state is no longer accessible
        try:
            if self._device.media_state != States.PLAYING and await self._device.screensaver_active():
                _LOG.debug("Screensaver is running, sending menu command for play_pause to exit")
                await self._device.menu()
                if self._device.media_state == States.PAUSED:
                    # another awkwardness: the play_pause button doesn't work anymore after exiting the screensaver.
                    # One has to send a dpad select first to start playback. Afterward, play_pause works again...
                    await asyncio.sleep(1)  # delay required, otherwise the second button press is ignored
                    return await self._device.cursor_select()
                # Nothing was playing, only the screensaver was active
                return StatusCodes.OK
        except Exception as ex:  # noqa: BLE001 — broad catch retained for resilience
            _LOG.debug("Screensaver state check failed: %s", ex)
        return None

    @override
    async def command(  # noqa: PLR0915
        self,
        cmd_id: str,
        params: dict[str, Any] | None = None,
        *,
        websocket: Any = None,
    ) -> StatusCodes:
        """
        Media-player entity command handler.

        Called by the integration-API if a command is sent to a configured media-player entity.

        :param cmd_id: command
        :param params: optional command parameters
        :param websocket: optional websocket connection. Allows for directed event
                          callbacks instead of broadcasts.
        :return: status code of the command request
        """
        _LOG.info("Got %s command request: %s %s", self.id, cmd_id, params or "")

        # #117: If the device is not connected, but we get a command: try to connect. Should not happen...
        # Note: we don't check on entity state `UNAVAILABLE`:
        # - the remote _should not_ send a command if the entity is unavailable
        # - if something is out of sync: best effort mode. If ATV is not reachable: 503 is returned
        if not self._device.is_enabled:
            _LOG.warning("Received a command, but device is not active: reconnect")
            await self._device.connect()

        # Automatically wake ATV from standby if a command is received
        state = self._device.media_state
        if state == States.OFF and cmd_id not in (Commands.OFF, Commands.TOGGLE):
            _LOG.debug("Device is off, sending turn on command")
            res = await self._device.turn_on()
            if res != StatusCodes.OK:
                return res

        res = StatusCodes.BAD_REQUEST

        match cmd_id:
            case Commands.PLAY_PAUSE:
                if res := await self._playpause_in_screensaver():
                    return res
                res = await self._device.play_pause()
            case SimpleCommands.PLAY_PAUSE_KEY:
                if res := await self._playpause_in_screensaver():
                    return res
                res = await self._device.send_hid_key(UsagePage.CONSUMER, ConsumerControlCode.PLAY_PAUSE)
            case Commands.STOP:
                res = await self._device.stop()
            case Commands.NEXT:
                res = await self._device.next()
            case Commands.PREVIOUS:
                res = await self._device.previous()
            case Commands.VOLUME_UP:
                res = await self._device.volume_up()
            case Commands.VOLUME_DOWN:
                res = await self._device.volume_down()
            case Commands.VOLUME:
                if params is None:
                    return StatusCodes.BAD_REQUEST
                res = await self._device.volume_set(params.get("volume"))
            case Commands.MUTE_TOGGLE:
                res = await self._device.send_hid_key(UsagePage.CONSUMER, ConsumerControlCode.MUTE)
            case Commands.ON:
                res = await self._device.turn_on()
            case Commands.OFF:
                res = await self._device.turn_off()
            case Commands.TOGGLE:
                # #117 If power state is not available use local assumed state (random pyatv bug)
                if self._device.power_state == PowerState.Unknown:
                    _LOG.warning(
                        "Power state is not available for toggle, using assumed state: %s", self._assumed_state
                    )
                    state = self._assumed_state
                    self._assumed_state = States.OFF if self._assumed_state == States.ON else States.ON

                if state == States.OFF:
                    res = await self._device.turn_on()
                else:
                    res = await self._device.turn_off()
            case Commands.CURSOR_UP:
                res = await self._device.cursor_up()
            case Commands.CURSOR_DOWN:
                res = await self._device.cursor_down()
            case Commands.CURSOR_LEFT:
                res = await self._device.cursor_left()
            case Commands.CURSOR_RIGHT:
                res = await self._device.cursor_right()
            case Commands.CURSOR_ENTER:
                res = await self._device.cursor_select()
            case Commands.REWIND:
                res = await self._device.rewind()
            case Commands.FAST_FORWARD:
                res = await self._device.fast_forward()
            case Commands.REPEAT:
                mode = _get_cmd_param("repeat", params)
                res = await self._device.set_repeat(mode) if isinstance(mode, str) else StatusCodes.BAD_REQUEST
            case Commands.SHUFFLE:
                mode = _get_cmd_param("shuffle", params)
                res = await self._device.set_shuffle(mode) if isinstance(mode, bool) else StatusCodes.BAD_REQUEST
            case Commands.CONTEXT_MENU:
                res = await self._device.context_menu()
            case Commands.MENU:
                res = await self._device.control_center()
            case Commands.HOME:
                res = await self._device.home()
                # Request a deferred update because music can play in the background
                _ = asyncio.create_task(self._device.deferred_state_update())  # noqa: RUF006
            case Commands.BACK:
                res = await self._device.menu()
            case Commands.CHANNEL_DOWN:
                res = await self._device.channel_down()
            case Commands.CHANNEL_UP:
                res = await self._device.channel_up()
            case Commands.SELECT_SOURCE:
                if params is None:
                    return StatusCodes.BAD_REQUEST
                res = await self._device.launch_app(params["source"])
            case Commands.GUIDE:
                res = await self._device.toggle_guide()
            # --- simple commands ---
            case SimpleCommands.TOP_MENU:
                res = await self._device.top_menu()
            case SimpleCommands.APP_SWITCHER:
                res = await self._device.app_switcher()
            case SimpleCommands.SCREENSAVER:
                res = await self._device.screensaver()
            case SimpleCommands.SKIP_FORWARD:
                res = await self._device.skip_forward()
            case SimpleCommands.SKIP_BACKWARD:
                res = await self._device.skip_backward()
            case SimpleCommands.FAST_FORWARD_BEGIN:
                res = await self._device.fast_forward_companion()
            case SimpleCommands.REWIND_BEGIN:
                res = await self._device.rewind_companion()
            case Commands.SELECT_SOUND_MODE:
                mode = _get_cmd_param("mode", params)
                res = await self._device.set_output_device(mode) if isinstance(mode, str) else StatusCodes.BAD_REQUEST
            case Commands.SEEK:
                if params is None:
                    return StatusCodes.BAD_REQUEST
                res = await self._device.set_media_position(params.get("media_position", 0))
            case SimpleCommands.SWIPE_LEFT:
                res = await self._device.swipe(1000, 500, 50, 500, 200)
            case SimpleCommands.SWIPE_RIGHT:
                res = await self._device.swipe(50, 500, 1000, 500, 200)
            case SimpleCommands.SWIPE_UP:
                res = await self._device.swipe(500, 1000, 500, 50, 200)
            case SimpleCommands.SWIPE_DOWN:
                res = await self._device.swipe(500, 50, 500, 1000, 200)
            case SimpleCommands.PLAY:
                res = await self._device.play()
            case SimpleCommands.PAUSE:
                res = await self._device.pause()
            case Commands.PLAY_MEDIA:
                res = await self._play_media(_get_cmd_param("media_id", params))
            case _:
                pass

        return res

    async def _play_media(self, media_id: Any) -> StatusCodes:
        """Play an item returned by a browse or search request."""
        if not isinstance(media_id, str):
            return StatusCodes.BAD_REQUEST
        if (apple_music := self._device.apple_music) is None:
            _LOG.warning("[%s] Apple Music is not enabled in the integration setup", self._device.log_id)
            return StatusCodes.NOT_IMPLEMENTED
        try:
            request = await apple_music.get_play_request(media_id)
        except AppleMusicError as err:
            _LOG.warning("[%s] Cannot play %s: %s", self._device.log_id, media_id, err)
            return err.status_code
        return await self._device.play_music(request.track_ids, request.album_id)

    @override
    async def browse(self, options: BrowseOptions) -> BrowseResults | StatusCodes:
        """Browse the Apple Music library and catalog."""
        if (apple_music := self._device.apple_music) is None:
            _LOG.warning("[%s] Apple Music is not enabled in the integration setup", self._device.log_id)
            return StatusCodes.NOT_IMPLEMENTED
        try:
            return await apple_music.browse(options)
        except AppleMusicError as err:
            _LOG.warning("[%s] Cannot browse %s: %s", self._device.log_id, options.media_id, err)
            return err.status_code

    @override
    async def search(self, options: SearchOptions) -> SearchResults | StatusCodes:
        """Search the Apple Music library or catalog."""
        if (apple_music := self._device.apple_music) is None:
            _LOG.warning("[%s] Apple Music is not enabled in the integration setup", self._device.log_id)
            return StatusCodes.NOT_IMPLEMENTED
        try:
            return await apple_music.search(options)
        except AppleMusicError as err:
            _LOG.warning("[%s] Cannot search: %s", self._device.log_id, err)
            return err.status_code

    @override
    def filter_attributes(self, update: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        """
        Filter the given attributes from an ATV update and return only the related media-player entity values.

        **Attention:** for ``States.OFF``: all media attributes are reset.

        :param update: Dictionary containing the updated properties.
        :param force: If True, update attributes even if they haven't changed since the last update.
        :return: Dictionary containing only the changed attributes.
        """
        attributes: dict[str, Any] = {}

        for attr in _AVAILABLE_ATTRIBUTES:
            if attr in update:
                if force:
                    attributes[attr] = update[attr]
                else:
                    key_update_helper(attr, update[attr], attributes, self.attributes)

        if Attributes.STATE in attributes and attributes[Attributes.STATE] == States.OFF:
            AppleTVMediaPlayer.reset_media_data(attributes)

        return attributes

    @staticmethod
    def reset_media_data(attributes: dict[str, Any]) -> None:
        """Reset media metadata."""
        attributes[Attributes.MEDIA_POSITION] = 0
        attributes[Attributes.MEDIA_DURATION] = 0
        attributes[Attributes.MEDIA_IMAGE_URL] = ""
        attributes[Attributes.MEDIA_TITLE] = ""
        attributes[Attributes.MEDIA_ARTIST] = ""
        attributes[Attributes.MEDIA_ALBUM] = ""
        attributes[Attributes.MEDIA_TYPE] = ""
        attributes[Attributes.REPEAT] = RepeatMode.OFF
        attributes[Attributes.SHUFFLE] = False
        attributes[Attributes.SOURCE] = ""
