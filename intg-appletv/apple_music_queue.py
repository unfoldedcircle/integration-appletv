"""
Start Apple Music playback on an Apple TV with the Media Remote Protocol (MRP).

Builds the ``SetPlaybackQueue`` command which the Apple Music app on iOS sends when an Apple TV is selected as playback
device. The queue is a list of catalog song identifiers. The Apple TV plays them with its own Apple Music account.

The format isn't documented. It has been determined by capturing the traffic between iOS 27 and tvOS 27.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

from collections.abc import Sequence
import logging
import plistlib
import struct
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pyatv import exceptions
from pyatv.protocols.mrp import messages, protobuf

if TYPE_CHECKING:
    from pyatv.protocols.mrp.protocol import MrpProtocol

_LOG = logging.getLogger(__name__)

MUSIC_BUNDLE_ID = "com.apple.TVMusic"
QUEUE_IDENTIFIER = "com.apple.music.playbackqueue.tracklist"
QUEUE_TYPE_CUSTOM = 7
CONTAINER_TYPE_ALBUM = 1
FEATURE_NAME = "library"
COMMAND_TIMEOUT = 15.0
"""Seconds to wait for a reply. The Music app might have to be started first, which takes a few seconds."""
_FIELD_COMMAND_ID = 32


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _int_field(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _bytes_field(field: int, value: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(value)) + value


def _double_field(field: int, value: float) -> bytes:
    return _varint(field << 3 | 1) + struct.pack("<d", value)


def build_tracklist(track_ids: Sequence[int], album_id: int | None = None, feature: str = FEATURE_NAME) -> bytes:
    """
    Build the protobuf encoded track list.

    pyatv has no definition for this message. Field 1 of the original message is left out on purpose: it contains the
    account, the device identifier and a token of the sending iPhone and isn't required.

    :param track_ids: Apple Music catalog song identifiers
    :param album_id: optional Apple Music catalog identifier of the album which contains the songs
    :param feature: name of the feature that started the playback
    """
    section = _int_field(1, 1)
    if album_id is not None:
        section += _bytes_field(2, _int_field(1, CONTAINER_TYPE_ALBUM) + _int_field(2, album_id))
    for track_id in track_ids:
        identifiers = _int_field(1, 1) + _int_field(3, track_id) + _int_field(4, track_id)
        identifiers += _int_field(5, 0) + _int_field(6, 0)
        section += _bytes_field(3, _int_field(1, 1) + _bytes_field(2, identifiers) + _int_field(3, 0))
    section += _bytes_field(4, feature.encode())
    return _bytes_field(2, section) + _int_field(4, 0) + _int_field(5, 1) + _int_field(6, 1) + _double_field(7, 4.0)


def build_queue(track_ids: Sequence[int], album_id: int | None = None) -> bytes:
    """Build the playback queue data of the SetPlaybackQueue command."""
    return plistlib.dumps(
        {
            "PQty": QUEUE_TYPE_CUSTOM,
            "PQci": QUEUE_IDENTIFIER,
            "PQcd": build_tracklist(track_ids, album_id),
            "PQfn": FEATURE_NAME,
            "PQri": 0,
            "PQip": True,  # start playback immediately
        },
        fmt=plistlib.FMT_BINARY,
    )


async def _send_command(protocol: "MrpProtocol", command: Any, **options: Any) -> None:
    message = messages.command(command, sendOptions=1, **options)
    inner: Any = protobuf.extract_inner(message)
    inner.playerPath.client.bundleIdentifier = MUSIC_BUNDLE_ID
    # The command identifier isn't defined in pyatv, add it as an unknown field
    inner.options.MergeFromString(_bytes_field(_FIELD_COMMAND_ID, str(uuid4()).upper().encode()))

    response: Any = protobuf.extract_inner(await protocol.send_and_receive(message, timeout=COMMAND_TIMEOUT))
    # pyatv only checks sendError: the Music app reports its own errors in handlerReturnStatus
    if (
        response.sendError != protobuf.SendError.NoError
        or response.handlerReturnStatus != protobuf.HandlerReturnStatus.Success
    ):
        name = protobuf.CommandInfo_pb2.Command.Name(command)
        send_error = protobuf.SendError.Enum.Name(response.sendError)
        status = protobuf.HandlerReturnStatus.Enum.Name(response.handlerReturnStatus)
        msg = f"{name} failed: SendError={send_error}, HandlerReturnStatus={status}"
        raise exceptions.CommandError(msg)


async def play_tracks(protocol: "MrpProtocol", track_ids: Sequence[int], album_id: int | None = None) -> None:
    """
    Replace the playback queue of the Music app and start playback.

    :param protocol: connected MRP protocol instance
    :param track_ids: Apple Music catalog song identifiers
    :param album_id: optional Apple Music catalog identifier of the album which contains the songs
    :raises pyatv.exceptions.CommandError: if the Apple TV rejects the queue
    """
    _LOG.debug("Sending playback queue with %d tracks", len(track_ids))
    # Starts the Music app if it isn't running
    await _send_command(protocol, protobuf.CommandInfo_pb2.PrepareForSetQueue)
    await _send_command(
        protocol,
        protobuf.CommandInfo_pb2.SetPlaybackQueue,
        systemAppPlaybackQueueData=build_queue(track_ids, album_id),
    )
