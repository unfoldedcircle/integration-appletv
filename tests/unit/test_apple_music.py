"""Tests for browsing, searching and playing Apple Music.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import base64
from collections.abc import AsyncIterator
import datetime
import json
import plistlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from pyatv import exceptions
from pyatv.const import Protocol
from pyatv.protocols.mrp import messages, protobuf
import pytest
import pytest_asyncio
from ucapi import BrowseOptions, SearchOptions, StatusCodes, UserDataResponse
from ucapi.api_definitions import Paging, RequestUserInput, SetupComplete
from ucapi.media_player import Commands, Features, MediaClass, SearchMediaFilter

from apple_music import AppleMusic, AppleMusicError, PlayRequest, normalize_token, token_expiration
import apple_music_queue
from config import AtvDevice, Devices
from media_player import AppleTVMediaPlayer
import setup_flow
from tv import AppleTv

pytestmark = pytest.mark.asyncio

TOKEN = "jwt"  # noqa: S105
USER_TOKEN = "user"  # noqa: S105

# Track list of an album with two songs, verified with a captured message from iOS 27
CAPTURED_TRACKLIST = (
    "126008011208080110bbb4bea5061a1808011212080118cbb4bea50620cbb4bea5062800300018001a1808011212080118d1"
    "b4bea50620d1b4bea506280030001800221e686f6d65202f2067726f7570696e67202f20616c62756d5f64657461696c2000"
    "28013001390000000000001040"
)


def _song(song_id: str, catalog_id: str | None = None, name: str = "Song", **attributes: Any) -> dict[str, Any]:
    library = song_id.startswith("i.")
    params = {"id": song_id, "kind": "song"}
    if catalog_id:
        params["catalogId"] = catalog_id
    return {
        "id": song_id,
        "type": "library-songs" if library else "songs",
        "attributes": {"name": name, "artistName": "Artist", "playParams": params, **attributes},
    }


def _container(kind: str, item_id: str, name: str) -> dict[str, Any]:
    prefix = "library-" if item_id[1] == "." else ""
    return {
        "id": item_id,
        "type": prefix + kind,
        "attributes": {"name": name, "artwork": {"url": "https://example.com/{w}x{h}{c}.{f}"}},
    }


class FakeApi:
    """Minimal Apple Music API."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.albums = [_container("albums", f"l.{i}", f"Album {i}") for i in range(130)]
        self.tracks = {
            "/v1/me/library/playlists/p.1/tracks": [
                _song("i.1", "101"),
                _song("i.2"),  # uploaded by the user
                {"id": "i.9", "type": "library-music-videos", "attributes": {"name": "Video", "playParams": {}}},
                _song("i.3", "103"),
            ],
            "/v1/catalog/fr/albums/500/tracks": [_song("501", durationInMillis=61999), _song("502"), _song("503")],
        }

    async def handle(self, request: web.Request) -> web.Response:
        """Handle all requests."""
        self.requests.append((request.path, dict(request.query)))
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.Response(status=401)
        if request.path.startswith("/v1/me/") and request.headers.get("Media-User-Token") != USER_TOKEN:
            return web.Response(status=403)
        offset = int(request.query.get("offset", "0"))
        limit = int(request.query.get("limit", "25"))

        if request.path == "/v1/me/library/albums":
            return self._page(self.albums, offset, limit)
        if request.path in self.tracks:
            return self._page(self.tracks[request.path], offset, limit)
        if request.path.endswith("/search"):
            library = "library" in request.path
            kinds = request.query["types"].split(",")
            data: dict[str, list[dict[str, Any]]] = {
                "songs": [_song("501")],
                "albums": [_container("albums", "500", "Catalog album")],
                "library-albums": [_container("albums", "l.1", "Library album")],
            }
            assert all(kind.startswith("library-") == library for kind in kinds)
            return web.json_response({"results": {kind: {"data": data[kind]} for kind in kinds if kind in data}})
        single: dict[str, Any] = {
            "/v1/me/storefront": {"id": "fr"},
            "/v1/storefronts/fr": {"id": "fr"},
            "/v1/storefronts/us": {"id": "us"},
            "/v1/me/library/playlists": _container("playlists", "p.1", "Playlist"),
            "/v1/me/library/playlists/p.1": _container("playlists", "p.1", "Playlist"),
            "/v1/me/library/playlists/p.empty": _container("playlists", "p.empty", "Empty"),
            "/v1/me/library/songs/i.1": _song("i.1", "101"),
            "/v1/catalog/fr/albums/500": _container("albums", "500", "Catalog album"),
        }
        if request.path in single:
            return web.json_response({"data": [single[request.path]]})
        if request.path == "/v1/catalog/fr/charts":
            kind = request.query["types"]
            return web.json_response({"results": {kind: [{"data": [_container(kind, "500", "Top")]}]}})
        return web.Response(status=404)

    @staticmethod
    def _page(items: list[dict[str, Any]], offset: int, limit: int) -> web.Response:
        assert limit <= 100
        body: dict[str, Any] = {"data": items[offset : offset + limit], "meta": {"total": len(items)}}
        if offset + limit < len(items):
            body["next"] = "next"
        return web.json_response(body)


@pytest_asyncio.fixture(name="server")
async def fixture_server() -> AsyncIterator[tuple[FakeApi, str]]:
    """Start the fake API."""
    api = FakeApi()
    app = web.Application()
    app.router.add_get("/{path:.*}", api.handle)
    server = TestServer(app)
    await server.start_server()
    yield api, str(server.make_url("")).rstrip("/")
    await server.close()


@pytest_asyncio.fixture(name="music")
async def fixture_music(server: tuple[FakeApi, str]) -> AsyncIterator[AppleMusic]:
    """Create a client with library access."""
    client = AppleMusic(TOKEN, USER_TOKEN, api_url=server[1])
    yield client
    await client.close()


async def test_root_contains_library_and_catalog(music: AppleMusic) -> None:
    """The root lists the folders without a request."""
    result = await music.browse(BrowseOptions(paging=Paging(1, 50)))
    assert result.media is not None and result.media.items is not None
    titles = [item.title for item in result.media.items]
    assert titles[:4] == ["Playlists", "Albums", "Artists", "Songs"]
    assert result.pagination.count == len(titles)


async def test_root_without_user_token_hides_library() -> None:
    """The library requires a media user token."""
    result = await AppleMusic(TOKEN).browse(BrowseOptions(paging=Paging(1, 50)))
    assert result.media is not None and result.media.items is not None
    assert all(item.media_id.startswith("music://charts/") for item in result.media.items)


async def test_browse_folder_paging_exceeds_api_limit(music: AppleMusic) -> None:
    """Pages larger than the API limit are loaded with multiple requests."""
    result = await music.browse(BrowseOptions(media_id="music://library/albums", paging=Paging(1, 120)))
    assert result.media is not None and result.media.items is not None
    assert [item.media_id for item in result.media.items] == [f"music://album/l.{i}" for i in range(120)]
    assert result.pagination.count == 130
    item = result.media.items[0]
    assert item.can_browse and item.can_play
    assert item.thumbnail == "https://example.com/480x480bb.jpg"

    result = await music.browse(BrowseOptions(media_id="music://library/albums", paging=Paging(2, 120)))
    assert result.media is not None and result.media.items is not None
    assert len(result.media.items) == 10


async def test_browse_album_uses_storefront_of_account(music: AppleMusic) -> None:
    """Tracks keep the reference to the album."""
    result = await music.browse(BrowseOptions(media_id="music://album/500"))
    assert result.media is not None and result.media.items is not None
    assert result.media.title == "Catalog album"
    assert [item.media_id for item in result.media.items] == [f"music://album/500/{i}" for i in (501, 502, 503)]
    assert result.media.items[0].duration == 61
    assert not result.media.items[0].can_browse


async def test_browse_charts_and_empty_playlist(music: AppleMusic) -> None:
    """Charts have a different response format, empty playlists are reported as not found."""
    result = await music.browse(BrowseOptions(media_id="music://charts/albums"))
    assert result.media is not None and result.media.items is not None
    assert [item.title for item in result.media.items] == ["Top"]

    result = await music.browse(BrowseOptions(media_id="music://playlist/p.empty"))
    assert result.media is not None and result.media.items == []


@pytest.mark.parametrize(
    ("media_id", "expected"),
    [
        ("music://song/501", PlayRequest([501])),
        ("music://song/i.1", PlayRequest([101])),
        ("music://album/500", PlayRequest([501, 502, 503], 500)),
        ("music://album/500/502", PlayRequest([502, 503], 500)),
        ("music://playlist/p.1", PlayRequest([101, 103])),
        ("music://playlist/p.1/i.3", PlayRequest([103])),
    ],
)
async def test_play_request(music: AppleMusic, media_id: str, expected: PlayRequest) -> None:
    """Library items are resolved to catalog songs, playback continues after the selected track."""
    assert await music.get_play_request(media_id) == expected


@pytest.mark.parametrize(
    "media_id",
    [
        "",
        "music://",
        "music://artist/1",
        "music://album/../../me",
        "music://album/1?x=1",
        "music://song/",
        "http://a/b",
    ],
)
async def test_play_request_rejects_invalid_ids(music: AppleMusic, media_id: str) -> None:
    """Identifiers must not be able to change the request path."""
    with pytest.raises(AppleMusicError) as err:
        await music.get_play_request(media_id)
    assert err.value.status_code == StatusCodes.BAD_REQUEST


async def test_search_catalog_and_library(server: tuple[FakeApi, str], music: AppleMusic) -> None:
    """The catalog is searched by default, the library with the directory class or from a library folder."""
    result = await music.search(SearchOptions(query="abc"))
    assert [item.title for item in result.media] == ["Catalog album", "Song"]

    search_filter = SearchMediaFilter(media_classes=[MediaClass.DIRECTORY, MediaClass.ALBUM])
    result = await music.search(SearchOptions(query="abc", filter=search_filter))
    assert [item.title for item in result.media] == ["Library album"]
    assert server[0].requests[-1][1]["types"] == "library-albums"

    result = await music.search(SearchOptions(query="abc", media_id="music://library/albums"))
    assert [item.title for item in result.media] == ["Library album"]

    count = len(server[0].requests)
    assert (await music.search(SearchOptions(query=" a "))).media == []
    assert len(server[0].requests) == count


async def test_expired_tokens(server: tuple[FakeApi, str]) -> None:
    """Expired tokens are reported as unauthorized."""
    for client in (AppleMusic("old", api_url=server[1]), AppleMusic(TOKEN, "old", "fr", api_url=server[1])):
        with pytest.raises(AppleMusicError) as err:
            await client.verify()
        assert err.value.status_code == StatusCodes.UNAUTHORIZED
        await client.close()


async def test_token_helpers() -> None:
    """Tokens can be pasted with the authorization scheme and line breaks."""
    assert normalize_token(" Bearer abc\n.def ") == "abc.def"
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 1800000000}).encode()).decode().rstrip("=")
    assert token_expiration(f"a.{payload}.b") == datetime.datetime.fromtimestamp(1800000000, tz=datetime.UTC)
    assert token_expiration("invalid") is None


async def test_tracklist_matches_captured_message() -> None:
    """The track list must be identical to the one sent by the iOS Music app."""
    tracklist = apple_music_queue.build_tracklist(
        [1689229899, 1689229905], 1689229883, "home / grouping / album_detail"
    )
    assert tracklist.hex() == CAPTURED_TRACKLIST


def _result(status: int) -> Any:
    result = messages.command_result("id")
    protobuf.extract_inner(result).handlerReturnStatus = status  # pyright: ignore
    return result


async def test_play_tracks_sends_both_commands() -> None:
    """The Music app is prepared before the queue is set."""
    protocol = MagicMock()
    protocol.send_and_receive = AsyncMock(return_value=_result(protobuf.HandlerReturnStatus.Success))
    await apple_music_queue.play_tracks(protocol, [1, 2])

    commands = [protobuf.extract_inner(call.args[0]) for call in protocol.send_and_receive.await_args_list]
    assert [item.command for item in commands] == [58, 48]
    assert all(item.playerPath.client.bundleIdentifier == "com.apple.TVMusic" for item in commands)
    assert plistlib.loads(commands[1].options.systemAppPlaybackQueueData)["PQty"] == 7


async def test_play_tracks_reports_handler_error() -> None:
    """An error of the Music app must not be ignored."""
    protocol = MagicMock()
    protocol.send_and_receive = AsyncMock(return_value=_result(protobuf.HandlerReturnStatus.NoSuchContent))
    with pytest.raises(exceptions.CommandError, match="NoSuchContent"):
        await apple_music_queue.play_tracks(protocol, [1])


def _device(token: str | None = None, user_token: str | None = None) -> AtvDevice:
    return AtvDevice("test", "Test", [], apple_music_token=token, apple_music_user_token=user_token)


async def test_features_depend_on_configuration() -> None:
    """Media browsing is only announced if Apple Music is configured."""
    loop = asyncio.get_running_loop()
    device = _device()
    assert Features.BROWSE_MEDIA not in AppleTVMediaPlayer(device, AppleTv(device, loop), MagicMock()).features
    device = _device(TOKEN)
    entity = AppleTVMediaPlayer(device, AppleTv(device, loop), MagicMock())
    assert {Features.BROWSE_MEDIA, Features.SEARCH_MEDIA, Features.PLAY_MEDIA} <= set(entity.features)
    assert MediaClass.DIRECTORY not in entity.attributes["search_media_classes"]


async def test_play_media_command() -> None:
    """The play command is sent with the MRP protocol of the connected device."""
    device = _device(TOKEN)
    apple_tv = AppleTv(device, asyncio.get_running_loop())
    mrp = SimpleNamespace(protocol=object())
    apple_tv._atv = MagicMock()  # noqa: SLF001
    apple_tv._atv.remote_control.get.side_effect = {Protocol.MRP: mrp}.get  # noqa: SLF001
    apple_tv._is_enabled = True  # noqa: SLF001
    entity = AppleTVMediaPlayer(device, apple_tv, MagicMock())
    with patch("tv.apple_music_queue.play_tracks", new_callable=AsyncMock) as play:
        result = await entity.command(Commands.PLAY_MEDIA, {"media_id": "music://song/42", "media_type": "track"})
    assert result == StatusCodes.OK
    play.assert_awaited_once_with(mrp.protocol, [42], None)


async def test_config_tokens_are_stored_but_not_logged(tmp_path: Any) -> None:
    """Tokens are persisted, but not part of the string representation used in log messages."""
    devices = Devices(str(tmp_path), None, None)
    device = _device("secret-jwt", "secret-user")
    devices.add_or_update(device)
    assert "secret" not in repr(device)
    stored = Devices(str(tmp_path), None, None).get("test")
    assert stored is not None
    assert (stored.apple_music_token, stored.apple_music_user_token) == ("secret-jwt", "secret-user")


async def test_setup_verifies_tokens(
    server: tuple[FakeApi, str], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rejected tokens show the form again, accepted ones are stored. A blank field keeps the current token."""
    devices = Devices(str(tmp_path), None, None)
    devices.add_or_update(_device())
    monkeypatch.setattr("config.devices", devices)
    monkeypatch.setattr("setup_flow.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(
        "setup_flow.AppleMusic",
        lambda *args: AppleMusic(*args, api_url=server[1]),  # pyright: ignore
    )
    setup_flow._setup_step = setup_flow.SetupSteps.CONFIGURATION_MODE  # noqa: SLF001

    result = await setup_flow.driver_setup_handler(UserDataResponse({"choice": "test", "action": "apple_music"}))
    assert isinstance(result, RequestUserInput)

    result = await setup_flow.driver_setup_handler(UserDataResponse({"token": "wrong", "access_token": ""}))
    assert isinstance(result, RequestUserInput)
    assert result.settings[0]["id"] == "error"
    assert "wrong" not in json.dumps(result.settings)

    result = await setup_flow.driver_setup_handler(
        UserDataResponse({"token": f"Bearer {TOKEN}", "access_token": USER_TOKEN, "storefront": "FR"})
    )
    assert isinstance(result, SetupComplete)
    device = devices.get("test")
    assert device is not None
    assert (device.apple_music_token, device.apple_music_user_token) == (TOKEN, USER_TOKEN)
    assert device.apple_music_storefront == "fr"

    monkeypatch.setattr(setup_flow, "_setup_step", setup_flow.SetupSteps.APPLE_MUSIC)
    monkeypatch.setattr(setup_flow, "_reconfigured_device", device)
    result = await setup_flow.driver_setup_handler(UserDataResponse({"token": "", "access_token": ""}))
    assert isinstance(result, SetupComplete)
    device = devices.get("test")
    assert device is not None and device.apple_music_token == TOKEN
